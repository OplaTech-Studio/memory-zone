"""Knowledge-base documents: parse an uploaded file, split it into ingestable episodes.

A "document" here is not a new kind of memory. It is ordinary episodes with a different
source: one uploaded file becomes N chunks, each ingested exactly like a message except that
it is typed ``EpisodeType.text`` and attributed to the document rather than to a person.

Everything in this module is pure — bytes in, strings out. No database, no graph, no network,
so ``app/test_kb.py`` exercises it without Postgres, Neo4j or an LLM.

Two decisions live here that are easy to get wrong later:

*The original file is never stored.* What is kept (in ``kb_documents``) is the extracted text,
because that is the only thing a re-chunk or a re-ingest needs, and it is what makes better
chunking later possible without asking the team to re-upload. Keeping the PDF or docx binary
as well would buy "download exactly what I uploaded" at the price of object storage, its
credentials, its lifecycle and its backups — for content this service has already read. Add
S3 the day someone needs the original artefact back, not before.

*Every parser emits Markdown.* PDF and docx have their own notions of structure; converting
both to headings-and-paragraphs at the edge means ``chunk()`` only ever knows one format.
"""

import hashlib
import io
import logging
import re
import unicodedata

from xml.etree import ElementTree

from app.config import settings

logger = logging.getLogger(__name__)

# Each document is one saga named "doc__<doc_id>". Sagas already group episodes in the graph
# ((:Saga)-[:HAS_EPISODE]->(:Episodic)), which is what lets a re-upload find and remove the
# previous version — so document identity needs no new node type and no new column.
DOC_SAGA_PREFIX = "doc__"

SUPPORTED_EXTENSIONS = (".md", ".markdown", ".txt", ".pdf", ".docx", ".pptx", ".xlsx")

# The pre-2007 binary Office formats. Refused by name rather than falling into the generic
# "unsupported" message, because the generic one does not say the thing worth saying: the
# content is fine, the container is old, and "Save As" fixes it in ten seconds.
_LEGACY_OFFICE = {
    ".doc": ".docx",
    ".ppt": ".pptx",
    ".xls": ".xlsx",
}

# Roughly 450 tokens: small enough that several chunks fit inside a /memory/context budget
# (whole items are dropped, never truncated — an oversized chunk simply never gets shown),
# large enough that a section usually survives in one piece.
DEFAULT_CHUNK_CHARS = 1800


# How the ledger names the removal of a document's version before: not one of its chunks.
SWEEP_PREFIX = "sweep__"


def sweep_saga(doc_id: str) -> str:
    return f"{SWEEP_PREFIX}{doc_id}"


def saga_for(doc_id: str) -> str:
    return f"{DOC_SAGA_PREFIX}{doc_id}"


def is_doc_saga(saga: str | None) -> bool:
    return bool(saga) and saga.startswith(DOC_SAGA_PREFIX)


def doc_id_of(saga: str | None) -> str | None:
    return saga[len(DOC_SAGA_PREFIX):] if is_doc_saga(saga) else None


def _path(name: str) -> str:
    path = name.replace("\\", "/").strip("/")
    head, _, tail = path.rpartition("/")
    if "." in tail:
        tail = tail.rsplit(".", 1)[0]
    return f"{head}/{tail}" if head else tail


def without_accents(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.replace("đ", "d").replace("Đ", "D"))
    return "".join(c for c in text if not unicodedata.combining(c))


def slugify_ascii(name: str) -> str:
    """What slugify made of a name before it knew other letters than those of English."""
    return re.sub(r"[^A-Za-z0-9_-]+", "-", _path(name)).strip("-")


def slugify(name: str) -> str:
    """Relative path -> a doc id made of the characters a Graphiti group id would accept.

    The *whole* path is kept, not just the basename, and that is the difference between a
    folder upload working and silently losing files. A folder of docs sends "api/README.md"
    and "db/README.md"; on the basename alone both slugify to "README", and the second upload
    is then indistinguishable from re-uploading the first — which means replace. Two different
    documents go in, one comes out, no error anywhere and the listing looks correct.

    The extension is stripped from the last segment only: a directory may contain a dot
    ("v1.2/setup.md"), and splitting the whole path on the last dot would cut it there.

    Letters keep their base ("Đơn" is "Don"), and a name in another script gets a digest.
    """
    path = unicodedata.normalize("NFC", _path(name))
    slug = slugify_ascii(without_accents(path) + ".")
    if path and not re.search(r"[A-Za-z0-9]", slug):
        return "doc-" + hashlib.sha256(path.encode()).hexdigest()[:12]
    return slug


def extension_of(filename: str) -> str:
    return "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


def parse_document(filename: str, data: bytes) -> str:
    """Extract Markdown-ish text from an uploaded file, or raise ValueError saying why not."""
    return unicodedata.normalize("NFC", _parse(filename, data))  # as questions are typed


# Control characters that no text has, unlike a tab, the end of a line and the colours of a terminal.
_CONTROLS = bytes(set(range(32)) - set(b"\t\n\r\f\x1b"))


def _garbled(text: str) -> bool:
    return text.count("\ufffd") > len(text) / 10


def _decode(data: bytes) -> str:
    """The text of a plain file, or ValueError when it is in an encoding that cannot be told.

    A mark at the start says that it is not UTF-8: Notepad's "Unicode" is UTF-16. Without the mark a
    control character in every other byte says the same, which is the first half of the letters of
    most scripts. Chinese and Japanese have none there, but a zero beside each end of a line."""
    if data[:4] in (b"\xff\xfe\0\0", b"\0\0\xfe\xff"):
        return data.decode("utf-32", errors="replace")
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    # replace, not strict: one bad byte in a 200-page document is not a reason to refuse
    # the other 199, and the replacement character is visible to whoever reads the chunk.
    text = data.decode("utf-8-sig", errors="replace")
    some = data[:4096]
    first, second = (len(half) - len(half.translate(None, _CONTROLS)) for half in (some[::2], some[1::2]))
    few, many = sorted((first, second))
    if (many > len(some) / 8 and few < many / 2) or (_garbled(text) and 0 in some):
        # In the wrong order of the two bytes the letters are strewn over all of Unicode, also where
        # there are none. When that does not tell, the order is that of the control characters.
        text = min(
            (data.decode(order, errors="replace")
             for order in (("utf-16-le", "utf-16-be") if second > first else ("utf-16-be", "utf-16-le"))),
            key=lambda t: sum(c == "\ufffd" or unicodedata.category(c) == "Cn" for c in t[:2048]),
        )
    if _garbled(text):
        raise ValueError(
            "This text is not in UTF-8, and too much of it would be lost. Save it as UTF-8, then upload that."
        )
    return text


def _parse(filename: str, data: bytes) -> str:
    ext = extension_of(filename)
    if ext in (".md", ".markdown", ".txt"):
        return _decode(data)
    parser = {".pdf": _parse_pdf, ".docx": _parse_docx, ".pptx": _parse_pptx, ".xlsx": _parse_xlsx}.get(ext)
    if parser:
        try:
            return parser(data)
        except ValueError:
            raise
        except Exception as e:  # each library has many of its own for a broken file, also halfway through
            logger.warning("A %s file could not be parsed: %s", ext, type(e).__name__)
            raise ValueError(
                f"This {ext} file could not be read, because it is damaged or incomplete. Open it in the "
                "program it was made with, save it anew, then upload that."
            ) from e
    if ext in _LEGACY_OFFICE:
        raise ValueError(
            f"{ext} is the pre-2007 binary Office format, which this service cannot read. "
            f"Open it and save as {_LEGACY_OFFICE[ext]}, then upload that."
        )
    raise ValueError(
        f"Unsupported file type {ext or filename!r}. "
        f"Supported: {', '.join(SUPPORTED_EXTENSIONS)}"
    )


def _parse_pdf(data: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as e:  # pragma: no cover - deployment problem, not a code path
        raise ValueError("PDF support needs the 'pypdf' package installed") from e

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("This PDF is protected with a password. Save it without one first.")
    pages = [(page.extract_text() or "").strip() for page in reader.pages]
    text = "\n\n".join(p for p in pages if p)
    if not text.strip():
        # The failure that must not be silent. A scanned PDF is a stack of images: extraction
        # returns "" for every page, and ingesting that would create a document row, a saga
        # and zero facts while answering 200 — the team would believe their handbook is in
        # memory and get nothing back from it forever.
        raise ValueError(
            f"No text could be extracted from this PDF ({len(reader.pages)} page(s)). "
            "It is most likely a scan, which needs OCR first — this service does not do OCR."
        )
    return text


# Every text run in a DrawingML part lives under this namespace, slide text included.
_DRAWINGML = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_SLIDE_PART = re.compile(r"^ppt/slides/slide(\d+)\.xml$")


def _open_ooxml(data: bytes, max_uncompressed: int):
    """Open an OOXML package, refusing one that would expand unreasonably.

    A .pptx or .xlsx is a zip, and a zip declares its uncompressed size in the directory —
    which is checked here, before a single member is read. Without this a few kilobytes of
    upload can expand to gigabytes in the parser and take the process with it, and the upload
    size limit cannot see it because the limit measures the compressed bytes.
    """
    import zipfile

    if data.startswith(b"\xd0\xcf\x11\xe0"):  # what Office puts around a file with a password
        raise ValueError(
            "This file is protected with a password, or it is an older Office format (.doc, .xls, .ppt) "
            "under a new name. Save it without a password as .docx, .xlsx or .pptx, then upload that."
        )
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise ValueError(
            "This file is not a readable Office document — it is not a valid zip container. "
            "It may be corrupt, or renamed from another format."
        ) from e
    total = sum(info.file_size for info in archive.infolist())
    if total > max_uncompressed:
        archive.close()
        raise ValueError(
            f"This file expands to {total} bytes, over the {max_uncompressed} byte limit for "
            "an Office document. It is either far larger than a document should be, or a "
            "malformed archive."
        )
    return archive


def _parse_pptx(data: bytes) -> str:
    """Slide text from a .pptx, using only the standard library.

    **The junk removal here is a matter of what is never opened, not of cleaning afterwards.**
    A .pptx holds far more text than its slides, and all of it is plausible enough to survive
    any filter applied after extraction:

      - ``ppt/slideMasters/`` and ``ppt/slideLayouts/`` carry the template's own words,
        including placeholder prompts like "Click to add title", repeated on every layout
      - ``ppt/notesSlides/`` holds speaker notes, which are usually scratch
      - ``docProps/core.xml`` and ``docProps/app.xml`` hold the author, the last person to
        save, the revision number and the company
      - ``ppt/theme/`` holds font and colour names

    Extracting all of that and then trying to recognise it as noise is guesswork. Reading only
    ``ppt/slides/slideN.xml`` is not: those parts contain exactly the text a person typed onto
    a slide, and nothing else.

    python-pptx would do the same job, and is not used: it pulls in Pillow, lxml and XlsxWriter
    to read a zip of XML, and Pillow is an image decoder this service would never call but
    would ship in the production image. The format is stable and this is forty lines.

    Table cells arrive flattened into the reading order of the slide rather than as a table.
    ponytail: flatten, add table structure if a real deck turns out to need it.
    """
    archive = _open_ooxml(data, settings.kb_zip_max_uncompressed_bytes)
    try:
        # Sorted numerically. Sorting the names as strings puts slide10 before slide2, which
        # silently reorders a deck — and a reordered deck reads as a coherent document, so
        # nothing downstream would report it.
        slides = sorted(
            ((int(m.group(1)), name) for name in archive.namelist() if (m := _SLIDE_PART.match(name))),
        )
        out: list[str] = []
        for number, name in slides:
            # One that is broken refuses the file: a deck without it would look complete.
            root = ElementTree.fromstring(archive.read(name))
            lines = []
            for paragraph in root.iter(f"{_DRAWINGML}p"):
                # One <a:p> is one paragraph; the runs inside it are split by formatting, so a
                # single sentence is commonly several <a:t>. Joining them per paragraph is what
                # keeps "rotate the key every 90 days" from arriving as four fragments.
                text = "".join(t.text or "" for t in paragraph.iter(f"{_DRAWINGML}t")).strip()
                if text:
                    lines.append(text)
            if lines:
                # A heading per slide, so chunk() gives every chunk a breadcrumb naming which
                # slide it came from — without it a bullet has no context at all once the deck
                # is split up.
                # Level one, not two. chunk() keeps a heading *stack* and truncates it to the
                # heading's level, so a "##" with no "#" above it nests each slide inside the
                # previous one — slide 2 came out as "[deck > Slide 1 > Slide 2]". Slides are
                # siblings, and the breadcrumb is what tells a reader where a bullet came from.
                out.append(f"# Slide {number}\n\n" + "\n\n".join(lines))
    finally:
        archive.close()

    if not out:
        raise ValueError(
            f"No text could be extracted from this presentation ({len(slides)} slide(s)). "
            "The slides are most likely images rather than text boxes, which needs OCR first "
            "— this service does not do OCR."
        )
    return "\n\n".join(out)


def _cell_text(value) -> str:
    """One spreadsheet cell as table-safe text."""
    if value is None:
        return ""
    # A literal pipe would end the markdown cell early and shift every column after it.
    return str(value).replace("|", "\\|").replace("\n", " ").strip()


def _parse_xlsx(data: bytes) -> str:
    """Sheet contents from an .xlsx as markdown tables.

    Four things are deliberately not read, and each one would otherwise arrive as text that
    looks like content:

      - **hidden sheets**, which are usually a previous version or scratch working
      - **formulas** — ``data_only=True`` returns the cached *value*, because "=VLOOKUP(...)"
        states nothing about the world
      - **empty rows and columns**, which a spreadsheet has in quantity below and right of the
        real data
      - **document properties** (author, company, revision), which openpyxl never puts in the
        cell stream

    The size cap is the interesting decision. A spreadsheet is frequently a data table rather
    than a document, and extracting five thousand rows of it produces confident nonsense at one
    LLM pass per chunk. Rather than refusing — the threshold would be a guess about somebody
    else's file — the first KB_XLSX_MAX_ROWS rows are kept and the truncation is written *into
    the text*, where the model reading it can see that the table is partial. Silence there
    would be the worst of both: an answer drawn from a fraction of the data, stated wholly.
    """
    try:
        from openpyxl import load_workbook
    except ImportError as e:  # pragma: no cover - deployment problem, not a code path
        raise ValueError("XLSX support needs the 'openpyxl' package installed") from e

    # Opened once to enforce the expansion limit before openpyxl reads anything.
    _open_ooxml(data, settings.kb_zip_max_uncompressed_bytes).close()

    cap = settings.kb_xlsx_max_rows
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)

    out: list[str] = []
    try:
        for sheet in workbook.worksheets:
            if sheet.sheet_state != "visible":
                continue
            rows: list[list[str]] = []
            seen = 0
            for raw in sheet.iter_rows(values_only=True):
                cells = [_cell_text(v) for v in raw]
                if not any(cells):
                    continue
                seen += 1  # those over the limit too, so the note below can state the real size
                if len(rows) < cap:
                    rows.append(cells)
            if not rows:
                continue
            # Trim columns that are empty in every kept row — a sheet is usually far wider
            # than its data, and empty columns become empty markdown cells the model reads as
            # missing values rather than as absent columns.
            width = max((i + 1 for r in rows for i, c in enumerate(r) if c), default=0)
            rows = [(r + [""] * width)[:width] for r in rows]

            header, *body = rows
            table = [
                "| " + " | ".join(header) + " |",
                "| " + " | ".join("---" for _ in header) + " |",
                *("| " + " | ".join(r) + " |" for r in body),
            ]
            # Level one for the same reason as slides: sheets are siblings.
            section = [f"# {sheet.title}", "", *table]
            if seen > len(rows):
                section += [
                    "",
                    f"_[truncated: this sheet has {seen} rows, the first {len(rows)} are "
                    "shown. Anything below them is not in memory.]_",
                ]
            out.append("\n".join(section))
    finally:
        workbook.close()

    if not out:
        raise ValueError(
            "No text could be extracted from this spreadsheet. Every sheet is empty, hidden, "
            "or holds only formulas with no cached values — try opening and saving it once so "
            "the values are stored."
        )
    return "\n\n".join(out)


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _said(paragraph) -> str:
    """The text of a paragraph, also what is in a field to fill in, but not what is in a text box
    that hangs on it."""
    # Text that was moved, with changes tracked, stands at its old place too.
    elsewhere = {e for x in paragraph.iter(f"{_W}txbxContent", f"{_W}moveFrom") for e in x.iter()}
    marks = {
        f"{_W}tab": "\t", f"{_W}ptab": "\t", f"{_W}br": "\n", f"{_W}cr": "\n",
        f"{_W}noBreakHyphen": "-",
    }
    return "".join(
        (e.text or "") if e.tag == f"{_W}t" else marks.get(e.tag, "")
        for e in paragraph.iter() if e not in elsewhere
    ).strip()


def _lines(element) -> list[str]:
    """What the paragraphs below an element of a .docx say. Word writes a text box twice, the
    second time for programs that cannot draw it."""
    return [
        said for p in element.iterdescendants(f"{_W}p")
        if not any(a.tag.endswith("}Fallback") for a in p.iterancestors()) and (said := _said(p))
    ]


def _blocks(parent):
    """Paragraphs and tables in their order, also those in a content control such as a cover page.
    The table of contents that Word makes says nothing that the headings do not."""
    for child in parent.iterchildren():
        if any(g.get(f"{_W}val") == "Table of Contents" for g in child.iterfind(
            f"{_W}sdtPr/{_W}docPartObj/{_W}docPartGallery"
        )):
            continue
        inner = child.find(f"{_W}sdtContent") if child.tag == f"{_W}sdt" else None
        if inner is None:
            yield child
        else:
            yield from _blocks(inner)


_PAGE_FIELD = re.compile(r"\s*(PAGE|NUMPAGES|SECTIONPAGES)\b")
# What is left of "Page 3 of 12" without the numbers.
_PAGE_WORDS = {"page", "p", "trang", "seite", "of", "trên", "von"}


def _headers_and_footers(document) -> list[str]:
    """What stands above and below the pages, each different line once: most sections have those of
    the section before, or a copy of them. Page numbers are left out, which make two of one line."""
    said: list[str] = []
    for section in document.sections:
        shown = [section.header, section.footer]
        if section.different_first_page_header_footer:
            shown += [section.first_page_header, section.first_page_footer]
        if document.settings.odd_and_even_pages_header_footer:
            shown += [section.even_page_header, section.even_page_footer]
        for part in shown:
            if part.is_linked_to_previous:  # nothing of its own, and python-docx would make it one
                continue
            element = part._element
            field = ""  # what is filled in where we are
            for e in element.iter(f"{_W}fldChar", f"{_W}instrText", f"{_W}t"):
                if e.tag == f"{_W}fldChar":
                    field = "" if e.get(f"{_W}fldCharType") in ("begin", "end") else field
                elif e.tag == f"{_W}instrText":
                    field += e.text or ""
                elif _PAGE_FIELD.match(field) or any(
                    _PAGE_FIELD.match(f.get(f"{_W}instr") or "") for f in e.iterancestors(f"{_W}fldSimple")
                ):
                    e.text = ""
            said += _lines(element)
    return [line for line in dict.fromkeys(said)
            if not _PAGE_WORDS.issuperset(re.findall(r"[^\W_]+", line.lower()))]


def _parse_docx(data: bytes) -> str:
    try:
        import docx
        from docx.table import Table
        from docx.text.paragraph import Paragraph
    except ImportError as e:  # pragma: no cover - deployment problem, not a code path
        raise ValueError("DOCX support needs the 'python-docx' package installed") from e

    # As for the others: the limit on what it expands to comes before the parser.
    _open_ooxml(data, settings.kb_zip_max_uncompressed_bytes).close()
    document = docx.Document(io.BytesIO(data))
    out: list[str] = []
    # Walking the body rather than document.paragraphs + document.tables: the convenience
    # lists are separate, so every table would land at the end of the document, detached from
    # the paragraph that introduces it. Order is most of what makes a table readable.
    for child in _blocks(document.element.body):
        if child.tag.endswith("}p"):
            para = Paragraph(child, document)
            text, boxes = _said(child), _lines(child)
            if not text:
                out.extend(boxes)
                continue
            style = (para.style.name or "") if para.style is not None else ""
            match = re.match(r"Heading (\d)", style)
            out.append(f"{'#' * min(int(match.group(1)), 6)} {text}" if match else text)
            out.extend(boxes)
        elif child.tag.endswith("}tbl"):
            table = Table(child, document)
            for row in table.rows:
                # With a table in a cell; a line break or a tab still parts two words.
                cells = [" ".join(" ".join(_lines(c._tc)).split()) for c in row.cells]
                if any(cells):
                    out.append(" | ".join(cells))
    if not out:
        raise ValueError("This .docx contains no text.")
    try:
        around = _headers_and_footers(document)
    except Exception:  # some programs name a header that they leave out of the file
        logger.warning("The headers of a .docx cannot be read", exc_info=True)
        around = []
    # In front, where they are about the document and not about its last heading.
    return "\n\n".join([*around, *out])


_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")


def chunk(text: str, title: str, max_chars: int = DEFAULT_CHUNK_CHARS) -> list[str]:
    """Split a document into self-contained chunks, each carrying its heading path.

    The heading path is not decoration. ``ingest_and_auto_process`` passes
    ``previous_episode_uuids=[]``, so every chunk is extracted on its own with no sight of its
    neighbours — a chunk reading "it must be rotated every 90 days" names nothing an extractor
    or a later reader could attach it to. The breadcrumb is what makes each chunk answer
    "which document, which section" by itself, both during extraction and when it is printed
    verbatim into a /memory/context block.

    Splits on blank lines and headings; a paragraph is never cut mid-sentence unless it alone
    exceeds the budget, in which case it is hard-split rather than dropped (PDF extraction can
    yield a whole page as one paragraph).
    """
    heads: list[str] = []
    buf: list[str] = []
    out: list[str] = []
    bare: list[str] = []  # headings with nothing below them, which are all there is in an outline
    level = 0  # of the last heading, while nothing stands below it

    def flush() -> None:
        body = "\n\n".join(buf).strip()
        buf.clear()
        if body:
            crumb = " > ".join([title, *heads])
            out.append(f"[{crumb}]\n\n{body}")

    for block in re.split(r"\n\s*\n", text):
        block = block.strip()
        if not block:
            continue
        lines = block.splitlines()
        match = _HEADING.match(lines[0])
        if match:
            flush()
            depth = len(match.group(1))
            if level and depth <= level:
                bare.append(" > ".join(heads))
            level = depth
            heads[:] = heads[:depth - 1] + [match.group(2).strip()]
            rest = "\n".join(lines[1:]).strip()
            if not rest:
                continue
            block = rest
        level = 0
        for piece in _split_oversized(block, max_chars):
            if buf and sum(len(b) + 2 for b in buf) + len(piece) > max_chars:
                flush()
            buf.append(piece)
    flush()
    if level:
        bare.append(" > ".join(heads))
    heads.clear()
    for piece in _split_oversized("\n".join(bare), max_chars):
        buf.append(piece)
        flush()
    return out


def _split_oversized(block: str, max_chars: int) -> list[str]:
    """Hard-split a single paragraph that is bigger than the whole budget, else pass it on.

    At the end of a line, or else of a word, in the second half of the budget. In a text without
    them never inside a letter: an accent of its own, or a joined emoji, stays with its base, and
    the two halves of a flag stay together."""
    pieces = []
    max_chars = max(max_chars, 2)  # half of it has to be a step
    while len(block) > max_chars:
        half = max_chars // 2
        end = (block.rfind("\n", half, max_chars) + 1) or (block.rfind(" ", half, max_chars) + 1)
        if not end:
            end = max_chars
            while end > half and (
                unicodedata.combining(block[end]) or block[end] in _JOINS or block[end - 1] == "\u200d"
                or (block[end] in _FLAGS and block[end - 1] in _FLAGS)
            ):
                end -= 1
        pieces.append(block[:end])
        block = block[end:]
    return [*pieces, block]


_JOINS = "\u200d\u20e3\ufe0e\ufe0f" + "".join(map(chr, range(0x1F3FB, 0x1F400)))
_FLAGS = "".join(map(chr, range(0x1F1E6, 0x1F200)))
