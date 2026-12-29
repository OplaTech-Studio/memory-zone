"""Deterministic Tree-sitter AST & Code Graph extractor (zero LLM tokens).

Extracts declarations (symbol name, kind, receiver, 1-line signature, exact line spans),
file-level imports, per-chunk outgoing function/method calls, and syntax-aligned chunks.
"""

from __future__ import annotations

import logging
import posixpath
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

import tree_sitter as ts
import tree_sitter_bash
import tree_sitter_go
import tree_sitter_javascript
import tree_sitter_python
import tree_sitter_rust
import tree_sitter_typescript

logger = logging.getLogger(__name__)

MAX_SIGNATURE_CHARS = 160
MAX_CHUNK_LINES = 70
MAX_CHUNK_BYTES = 64 * 1024  # also what POST /code/sync takes: a hit returns a chunk whole
CHUNK_OVERLAP_LINES = 5
MAX_CALLS_PER_CHUNK = 40
MAX_IMPORTS_PER_FILE = 80
MAX_BINDINGS_PER_FILE = 200

_EXT_TO_LANG: dict[str, str] = {
    ".go": "go",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".py": "python",
    ".pyi": "python",
    ".rs": "rust",
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "bash",
    ".sql": "sql",
    ".md": "markdown",
    ".mdx": "markdown",
}

# Common language builtins / noisy primitives excluded from :CALLS graph edges.
_NOISY_CALL_NAMES: frozenset[str] = frozenset({
    # Go
    "len", "cap", "make", "new", "append", "copy", "delete", "close", "panic", "recover",
    "complex", "real", "imag", "clear", "min", "max", "print", "println", "string", "bytes",
    "int", "int64", "int32", "uint", "uint64", "float64", "bool", "byte", "rune", "error",
    # Python
    "str", "float", "list", "dict", "set", "frozenset", "tuple", "range", "enumerate", "zip",
    "isinstance", "issubclass", "getattr", "setattr", "hasattr", "delattr", "super", "type",
    "iter", "next", "open", "repr", "sorted", "reversed", "any", "all", "sum", "abs", "round",
    # JS / TS
    "require", "log", "warn", "error", "info", "debug", "push", "pop", "shift", "unshift",
    "map", "filter", "reduce", "forEach", "find", "some", "every", "includes", "indexOf",
    "slice", "splice", "concat", "join", "split", "trim", "replace", "replaceAll", "match",
    "test", "toString", "valueOf", "stringify", "parse", "keys", "values", "entries", "assign",
    "freeze", "resolve", "reject", "then", "catch", "finally", "setTimeout", "clearTimeout",
    "setInterval", "clearInterval", "Boolean", "Number", "String", "Array", "Object", "Promise",
    "Map", "Set", "Error",
    # Rust
    "unwrap", "unwrap_or", "unwrap_or_else", "unwrap_or_default", "expect", "clone", "into",
    "from", "default", "ok", "err", "is_some", "is_none", "is_ok", "is_err", "as_ref", "as_mut",
    "to_string", "to_owned", "as_str", "iter_mut", "into_iter", "collect", "format", "vec",
    # Bash
    "echo", "printf", "cd", "pwd", "test", "true", "false", "exit", "return", "export", "local",
    "set", "unset", "shift", "read", "cat", "grep", "sed", "awk", "rm", "mkdir", "cp", "mv",
})

_SQL_DDL_RE = re.compile(
    r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?(?:UNIQUE\s+)?"
    r"(?:MATERIALIZED\s+)?(TABLE|VIEW|INDEX|FUNCTION|PROCEDURE|TRIGGER|TYPE)\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z0-9_.\"`]+)",
    re.IGNORECASE,
)


@dataclass(slots=True)
class SymbolOutline:
    name: str
    kind: str
    start_line: int
    end_line: int
    receiver: str = ""
    signature: str = ""
    top_level: bool = True
    implements: list[str] = field(default_factory=list)
    interface_methods: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ParsedChunk:
    chunk_index: int
    symbol_name: str
    symbol_kind: str
    start_line: int
    end_line: int
    content: str
    receiver: str = ""
    signature: str = ""
    calls: list[str] = field(default_factory=list)
    implements: list[str] = field(default_factory=list)
    interface_methods: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ParsedCodeFile:
    rel_path: str
    language: str
    line_count: int
    imports: list[str] = field(default_factory=list)
    import_bindings: list[str] = field(default_factory=list)
    symbols: list[SymbolOutline] = field(default_factory=list)
    chunks: list[ParsedChunk] = field(default_factory=list)


def detect_language(rel_path: str) -> str:
    lower = rel_path.lower().rsplit("/", 1)[-1]
    dot = lower.rfind(".")
    if dot < 0:
        return "text"
    return _EXT_TO_LANG.get(lower[dot:], "text")


@lru_cache(maxsize=16)
def _ts_language(lang: str) -> ts.Language | None:
    loaders = {
        "go": tree_sitter_go.language,
        "python": tree_sitter_python.language,
        "typescript": tree_sitter_typescript.language_typescript,
        "tsx": tree_sitter_typescript.language_tsx,
        "javascript": tree_sitter_javascript.language,
        "rust": tree_sitter_rust.language,
        "bash": tree_sitter_bash.language,
    }
    fn = loaders.get(lang)
    return ts.Language(fn()) if fn is not None else None


def _clean_signature(raw: str) -> str:
    collapsed = " ".join(raw.split())
    for suffix in ("{", ":"):
        if collapsed.endswith(suffix):
            collapsed = collapsed[:-1].rstrip()
    if len(collapsed) <= MAX_SIGNATURE_CHARS:
        return collapsed
    return collapsed[:MAX_SIGNATURE_CHARS].rstrip() + "..."


def _node_lines(node: ts.Node) -> tuple[int, int]:
    start = node.start_point.row + 1
    end = node.end_point.row + 1
    if node.end_point.column == 0 and end > start:
        end -= 1
    return start, end


def _node_text(node: ts.Node | None, src: bytes) -> str:
    if node is None:
        return ""
    return src[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _header_before_body(outer: ts.Node, decl: ts.Node, body_field: str, src: bytes) -> str:
    start_b = outer.start_byte
    end_b = decl.end_byte
    if body_field:
        body = decl.child_by_field_name(body_field)
        if body is not None and body.start_byte > start_b:
            end_b = body.start_byte
    if start_b >= len(src) or end_b <= start_b:
        return ""
    raw = src[start_b : min(end_b, len(src))].decode("utf-8", "replace")
    if not body_field and "\n" in raw:
        raw = raw.split("\n", 1)[0]
    return _clean_signature(raw)


def _strip_quotes(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"', "`"):
        return s[1:-1].strip()
    return s


_IGNORE_BASE_TYPES: frozenset[str] = frozenset({
    "object", "ABC", "Protocol", "Generic", "Exception", "BaseException", "RuntimeError",
    "ValueError", "TypeError", "KeyError", "BaseModel", "BaseSettings", "Enum", "IntEnum",
    "StrEnum", "TypedDict", "NamedTuple", " Base",
})


def _clean_type_ident(raw: str) -> str:
    """Normalize a type expression (`pkg.Store<T>` -> `Store`) to its bare symbol identifier."""
    base = raw.split("<", 1)[0].split("[", 1)[0].split("(", 1)[0].strip()
    if "::" in base:
        base = base.rsplit("::", 1)[-1]
    if "." in base:
        base = base.rsplit(".", 1)[-1]
    base = base.strip().lstrip("*&")
    if base.isidentifier() and base not in _IGNORE_BASE_TYPES:
        return base
    return ""


def _extract_go_interface_methods(iface_node: ts.Node, src: bytes) -> list[str]:
    methods: list[str] = []
    seen: set[str] = set()
    for elem in iface_node.named_children:
        if elem.type in ("method_elem", "method_spec"):
            m_name = elem.child_by_field_name("name")
            if m_name is None:
                for sub in elem.named_children:
                    if sub.type == "field_identifier":
                        m_name = sub
                        break
            if m_name is not None:
                ident = _node_text(m_name, src).strip()
                if ident and ident not in seen:
                    seen.add(ident)
                    methods.append(ident)
    return methods


def _go_receiver_type(r_node: ts.Node | None, src: bytes) -> str:
    """Bare type name of a Go receiver: ``(c *Cache[K, V])`` -> ``Cache``."""
    if r_node is None:
        return ""
    for param in r_node.named_children:
        t = param.child_by_field_name("type")
        while t is not None and t.type in ("pointer_type", "generic_type", "parenthesized_type"):
            t = t.child_by_field_name("type") or (t.named_children[0] if t.named_children else None)
        if t is not None:
            return _node_text(t, src)
    return ""


# ── Language-specific symbol extractors ───────────────────────────────────────────────────


def _extract_go_symbols(root: ts.Node, src: bytes) -> list[SymbolOutline]:
    out: list[SymbolOutline] = []
    for child in root.named_children:
        s_line, e_line = _node_lines(child)
        kind = child.type
        if kind == "function_declaration":
            name_node = child.child_by_field_name("name")
            if name_node is not None:
                out.append(SymbolOutline(
                    name=_node_text(name_node, src),
                    kind="func",
                    signature=_header_before_body(child, child, "body", src),
                    start_line=s_line,
                    end_line=e_line,
                ))
        elif kind == "method_declaration":
            name_node = child.child_by_field_name("name")
            if name_node is None:
                continue
            out.append(SymbolOutline(
                name=_node_text(name_node, src),
                kind="method",
                receiver=_go_receiver_type(child.child_by_field_name("receiver"), src),
                signature=_header_before_body(child, child, "body", src),
                start_line=s_line,
                end_line=e_line,
            ))
        elif kind == "type_declaration":
            specs = [c for c in child.named_children if c.type in ("type_spec", "type_alias")]
            for spec in specs:
                name_node = spec.child_by_field_name("name")
                if name_node is None:
                    continue
                name = _node_text(name_node, src)
                sym_kind = "type"
                sig = f"type {name}"
                iface_methods: list[str] = []
                t_node = spec.child_by_field_name("type")
                if t_node is not None:
                    if t_node.type == "struct_type":
                        sym_kind = "struct"
                        sig = f"type {name} struct"
                    elif t_node.type == "interface_type":
                        sym_kind = "interface"
                        sig = f"type {name} interface"
                        iface_methods = _extract_go_interface_methods(t_node, src)
                    else:
                        sig = _clean_signature("type " + _node_text(spec, src))
                sp_s, sp_e = (s_line, e_line) if len(specs) == 1 else _node_lines(spec)
                out.append(SymbolOutline(
                    name=name,
                    kind=sym_kind,
                    signature=sig,
                    start_line=sp_s,
                    end_line=sp_e,
                    interface_methods=iface_methods,
                ))
    return out


def _extract_jsts_symbols(root: ts.Node, src: bytes) -> list[SymbolOutline]:
    out: list[SymbolOutline] = []
    for outer in root.named_children:
        decl = outer
        if outer.type == "export_statement":
            inner = outer.child_by_field_name("declaration")
            if inner is not None:
                decl = inner
        s_line, e_line = _node_lines(outer)
        dtype = decl.type
        if dtype in ("function_declaration", "generator_function_declaration", "function_signature"):
            name_node = decl.child_by_field_name("name")
            if name_node is not None:
                out.append(SymbolOutline(
                    name=_node_text(name_node, src),
                    kind="func",
                    signature=_header_before_body(outer, decl, "body", src),
                    start_line=s_line,
                    end_line=e_line,
                ))
        elif dtype in ("interface_declaration", "enum_declaration"):
            name_node = decl.child_by_field_name("name")
            if name_node is not None:
                out.append(SymbolOutline(
                    name=_node_text(name_node, src),
                    kind="interface" if dtype == "interface_declaration" else "enum",
                    signature=_header_before_body(outer, decl, "body", src),
                    start_line=s_line,
                    end_line=e_line,
                ))
        elif dtype == "type_alias_declaration":
            name_node = decl.child_by_field_name("name")
            if name_node is not None:
                out.append(SymbolOutline(
                    name=_node_text(name_node, src),
                    kind="type",
                    signature=_clean_signature(_node_text(outer, src)),
                    start_line=s_line,
                    end_line=e_line,
                ))
        elif dtype in ("class_declaration", "abstract_class_declaration"):
            name_node = decl.child_by_field_name("name")
            if name_node is None:
                continue
            cls_name = _node_text(name_node, src)
            impls: list[str] = []
            for h_child in decl.named_children:
                if h_child.type == "class_heritage":
                    for clause in h_child.named_children:
                        if clause.type in ("implements_clause", "extends_clause"):
                            for t_item in clause.named_children:
                                ident = _clean_type_ident(_node_text(t_item, src))
                                if ident and ident != cls_name and ident not in impls:
                                    impls.append(ident)
            out.append(SymbolOutline(
                name=cls_name,
                kind="class",
                signature=_header_before_body(outer, decl, "body", src),
                start_line=s_line,
                end_line=e_line,
                implements=impls,
            ))
            body = decl.child_by_field_name("body")
            if body is not None:
                for mem in body.named_children:
                    if mem.type in ("method_definition", "abstract_method_signature"):
                        m_name = mem.child_by_field_name("name")
                        if m_name is not None:
                            ms, me = _node_lines(mem)
                            out.append(SymbolOutline(
                                name=_node_text(m_name, src),
                                kind="method",
                                receiver=cls_name,
                                signature=_header_before_body(mem, mem, "body", src),
                                start_line=ms,
                                end_line=me,
                                top_level=False,
                            ))
        elif dtype in ("lexical_declaration", "variable_declaration"):
            for vd in decl.named_children:
                if vd.type != "variable_declarator":
                    continue
                name_node = vd.child_by_field_name("name")
                if name_node is None or name_node.type != "identifier":
                    continue
                val = vd.child_by_field_name("value")
                sym_kind = "const"
                sig = _clean_signature(_node_text(outer, src))
                if val is not None and val.type in ("arrow_function", "function_expression"):
                    sym_kind = "func"
                    sig = _header_before_body(outer, val, "body", src)
                out.append(SymbolOutline(
                    name=_node_text(name_node, src),
                    kind=sym_kind,
                    signature=sig,
                    start_line=s_line,
                    end_line=e_line,
                ))
    return out


def _extract_python_symbols(
    container: ts.Node, src: bytes, parent_class: str = "", top_level: bool = True
) -> list[SymbolOutline]:
    out: list[SymbolOutline] = []
    for outer in container.named_children:
        decl = outer
        if outer.type == "decorated_definition":
            inner = outer.child_by_field_name("definition")
            if inner is not None:
                decl = inner
        s_line, e_line = _node_lines(outer)
        if decl.type == "function_definition":
            name_node = decl.child_by_field_name("name")
            if name_node is not None:
                out.append(SymbolOutline(
                    name=_node_text(name_node, src),
                    kind="method" if parent_class else "func",
                    receiver=parent_class,
                    signature=_header_before_body(decl, decl, "body", src),
                    start_line=s_line,
                    end_line=e_line,
                    top_level=top_level,
                ))
        elif decl.type == "class_definition":
            name_node = decl.child_by_field_name("name")
            if name_node is None:
                continue
            cls_name = _node_text(name_node, src)
            py_impls: list[str] = []
            supers = decl.child_by_field_name("superclasses")
            if supers is not None:
                for arg in supers.named_children:
                    if arg.type in ("identifier", "attribute", "subscript"):
                        ident = _clean_type_ident(_node_text(arg, src))
                        if ident and ident != cls_name and ident not in py_impls:
                            py_impls.append(ident)
            out.append(SymbolOutline(
                name=cls_name,
                kind="class",
                signature=_header_before_body(decl, decl, "body", src),
                start_line=s_line,
                end_line=e_line,
                top_level=top_level,
                implements=py_impls,
            ))
            if top_level:
                body = decl.child_by_field_name("body")
                if body is not None:
                    out.extend(_extract_python_symbols(body, src, cls_name, False))
    return out


def _extract_rust_symbols(
    container: ts.Node, src: bytes, impl_target: str = "", top_level: bool = True
) -> list[SymbolOutline]:
    out: list[SymbolOutline] = []
    trait_impls_by_target: dict[str, list[str]] = {}
    for child in container.named_children:
        s_line, e_line = _node_lines(child)
        ctype = child.type
        if ctype in ("function_item", "function_signature_item"):
            name_node = child.child_by_field_name("name")
            if name_node is not None:
                out.append(SymbolOutline(
                    name=_node_text(name_node, src),
                    kind="method" if impl_target else "func",
                    receiver=impl_target,
                    signature=_header_before_body(child, child, "body", src),
                    start_line=s_line,
                    end_line=e_line,
                    top_level=top_level,
                ))
        elif ctype in ("struct_item", "enum_item", "trait_item", "type_item"):
            name_node = child.child_by_field_name("name")
            if name_node is not None:
                kind_map = {
                    "struct_item": "struct",
                    "enum_item": "enum",
                    "trait_item": "interface",
                    "type_item": "type",
                }
                out.append(SymbolOutline(
                    name=_node_text(name_node, src),
                    kind=kind_map[ctype],
                    signature=_header_before_body(child, child, "body", src),
                    start_line=s_line,
                    end_line=e_line,
                    top_level=top_level,
                ))
        elif ctype == "impl_item" and top_level:
            trait_node = child.child_by_field_name("trait")
            type_node = child.child_by_field_name("type")
            body = child.child_by_field_name("body")
            target = _clean_type_ident(_node_text(type_node, src)) if type_node else "impl"
            if trait_node is not None and target and target != "impl":
                t_name = _clean_type_ident(_node_text(trait_node, src))
                if t_name and t_name != target:
                    trait_impls_by_target.setdefault(target, []).append(t_name)
            if body is not None:
                out.extend(_extract_rust_symbols(body, src, target or "impl", False))

    if top_level and trait_impls_by_target:
        known_structs = {s.name: s for s in out if s.kind in ("struct", "enum", "type")}
        for target, traits in trait_impls_by_target.items():
            dedup = list(dict.fromkeys(traits))
            if target in known_structs:
                known_structs[target].implements = list(
                    dict.fromkeys([*known_structs[target].implements, *dedup])
                )
    return out


def _extract_bash_symbols(root: ts.Node, src: bytes) -> list[SymbolOutline]:
    out: list[SymbolOutline] = []
    for child in root.named_children:
        if child.type == "function_definition":
            name_node = child.child_by_field_name("name")
            if name_node is not None:
                s_line, e_line = _node_lines(child)
                name = _node_text(name_node, src)
                out.append(SymbolOutline(
                    name=name,
                    kind="func",
                    signature=f"{name}()",
                    start_line=s_line,
                    end_line=e_line,
                ))
    return out


def _extract_markdown_symbols(lines: list[str]) -> list[SymbolOutline]:
    out: list[SymbolOutline] = []
    for idx, line in enumerate(lines):
        trimmed = line.strip()
        if not trimmed.startswith("#"):
            continue
        hashes = len(trimmed) - len(trimmed.lstrip("#"))
        if hashes > 3 or hashes >= len(trimmed) or trimmed[hashes] != " ":
            continue
        title = trimmed[hashes:].strip()
        if title:
            out.append(SymbolOutline(
                name=title,
                kind="heading",
                signature=_clean_signature(trimmed),
                start_line=idx + 1,
                end_line=idx + 1,
                top_level=hashes <= 2,
            ))
    for i, sym in enumerate(out):
        sym.end_line = max(sym.start_line, out[i + 1].start_line - 1 if i + 1 < len(out) else len(lines))
    return out


def _extract_sql_symbols(lines: list[str]) -> list[SymbolOutline]:
    out: list[SymbolOutline] = []
    text = "\n".join(lines)
    offset = 0
    for stmt in text.split(";"):
        start_line = text.count("\n", 0, offset) + 1
        offset += len(stmt) + 1
        end_line = min(len(lines), text.count("\n", 0, min(len(text), offset)) + 1)
        m = _SQL_DDL_RE.search(stmt)
        if not m:
            continue
        raw_kind = m.group(1).lower()
        kind = "func" if raw_kind in ("function", "procedure") else raw_kind
        name = m.group(2).strip('"`')
        first = stmt.strip().split("\n", 1)[0]
        out.append(SymbolOutline(
            name=name,
            kind=kind,
            signature=_clean_signature(first),
            start_line=start_line,
            end_line=max(start_line, end_line),
        ))
    return out


# ── Import & outgoing-call extraction from AST ───────────────────────────────────────────


def go_default_package_name(import_path: str) -> str:
    """Name a Go import binds without an alias: the last path element, skipping a major version
    suffix (``.../v2``) and dropping ``go-``/``.vN`` decorations (``gopkg.in/yaml.v3`` -> ``yaml``).
    ponytail: a heuristic; the real name is the target's ``package`` clause."""
    parts = [p for p in import_path.strip("/").split("/") if p]
    if len(parts) > 1 and re.fullmatch(r"v\d+", parts[-1]):
        parts.pop()
    last = (parts[-1] if parts else "").removeprefix("go-")
    return re.sub(r"\.v\d+$", "", last).replace("-", "_").replace(".", "_")


def _strip_quotes_node(node: ts.Node | None, src: bytes) -> str:
    return _strip_quotes(_node_text(node, src)) if node is not None else ""


def _extract_imports(lang: str, root: ts.Node, src: bytes) -> tuple[list[str], list[str]]:
    """Import specifiers of a file, and the local names they bind.

    A binding is ``"local spec"`` (a module or package bound as a namespace) or
    ``"local spec name"`` (one exported symbol ``name`` of ``spec`` bound as ``local``)."""
    imports: list[str] = []
    seen: set[str] = set()
    bindings: list[str] = []

    def add(val: str) -> None:
        clean = val.strip()
        if clean and clean not in seen and len(imports) < MAX_IMPORTS_PER_FILE:
            seen.add(clean)
            imports.append(clean)

    def bind(local: str, spec: str, name: str = "") -> None:
        if local and spec and " " not in local + spec + name \
                and len(bindings) < MAX_BINDINGS_PER_FILE:
            bindings.append(f"{local} {spec} {name}" if name else f"{local} {spec}")

    stack = [root]
    while stack:
        node = stack.pop()
        ntype = node.type
        if lang == "go" and ntype == "import_spec":
            p_node = node.child_by_field_name("path")
            if p_node is not None:
                path = _strip_quotes(_node_text(p_node, src))
                add(path)
                n_node = node.child_by_field_name("name")
                local = _node_text(n_node, src) if n_node is not None else go_default_package_name(path)
                if local not in ("_", "."):
                    bind(local, path)
            continue
        if lang in ("typescript", "tsx", "javascript"):
            if ntype in ("import_statement", "export_statement"):
                s_node = node.child_by_field_name("source")
                if s_node is not None:
                    spec = _strip_quotes(_node_text(s_node, src))
                    add(spec)
                    clause = next((c for c in node.named_children if c.type == "import_clause"), None)
                    for item in clause.named_children if clause is not None else []:
                        if item.type == "identifier":  # default import
                            bind(_node_text(item, src), spec, _node_text(item, src))
                        elif item.type == "namespace_import" and item.named_children:
                            bind(_node_text(item.named_children[0], src), spec)
                        elif item.type == "named_imports":
                            for spc in item.named_children:
                                name = _node_text(spc.child_by_field_name("name"), src)
                                alias = _node_text(spc.child_by_field_name("alias"), src)
                                bind(alias or name, spec, name)
            elif ntype == "variable_declarator":
                val = node.child_by_field_name("value")
                if val is not None and val.type == "call_expression" \
                        and _node_text(val.child_by_field_name("function"), src) == "require":
                    args = val.child_by_field_name("arguments")
                    spec = next((_strip_quotes_node(a, src) for a in (args.named_children if args else [])
                                 if a.type == "string"), "")
                    target = node.child_by_field_name("name")
                    if target is not None and target.type == "identifier":
                        bind(_node_text(target, src), spec)
                    elif target is not None and target.type == "object_pattern":
                        for pat in target.named_children:
                            if pat.type == "shorthand_property_identifier_pattern":
                                bind(_node_text(pat, src), spec, _node_text(pat, src))
                            elif pat.type == "pair_pattern":
                                bind(_node_text(pat.child_by_field_name("value"), src), spec,
                                     _node_text(pat.child_by_field_name("key"), src))
            elif ntype == "call_expression":
                fn_node = node.child_by_field_name("function")
                args_node = node.child_by_field_name("arguments")
                if fn_node is not None and _node_text(fn_node, src) in ("require", "import") and args_node:
                    for arg in args_node.named_children:
                        if arg.type in ("string", "template_string"):
                            add(_strip_quotes(_node_text(arg, src)))
                            break
        elif lang == "python":
            if ntype == "import_statement":
                for sub in node.named_children:
                    target = sub.child_by_field_name("name") if sub.type == "aliased_import" else sub
                    if target is not None:
                        mod = _node_text(target, src)
                        add(mod)
                        alias = sub.child_by_field_name("alias") if sub.type == "aliased_import" else None
                        bind(_node_text(alias, src) if alias is not None else mod, mod)
                continue
            if ntype == "import_from_statement":
                # Preserve leading relative dots (e.g. "from .services import code_index").
                mod_node = node.child_by_field_name("module_name")
                raw_stmt = _node_text(node, src)
                m_rel = re.match(r"^\s*from\s+(\.+[A-Za-z0-9_.]*)", raw_stmt)
                base_mod = m_rel.group(1) if m_rel else (_node_text(mod_node, src) if mod_node else "")
                if base_mod:
                    add(base_mod)
                # Also emit base_mod.name candidates so `from app.services import code_index`
                # resolves submodule files (`app/services/code_index.py`).
                for child in node.named_children:
                    if child == mod_node or child.type == "relative_import":
                        continue
                    target = child.child_by_field_name("name") if child.type == "aliased_import" else child
                    if target is not None and target.type in ("dotted_name", "identifier"):
                        sub_name = _node_text(target, src)
                        if base_mod and sub_name and not base_mod.endswith(sub_name):
                            sep = "" if base_mod.endswith(".") else "."
                            add(f"{base_mod}{sep}{sub_name}")
                        alias = child.child_by_field_name("alias") if child.type == "aliased_import" else None
                        bind(_node_text(alias, src) if alias is not None else sub_name.rsplit(".", 1)[-1],
                             base_mod, sub_name)
                continue
        elif lang == "rust":
            if ntype == "use_declaration":
                raw = _node_text(node, src)
                raw = re.sub(r"^\s*(?:pub(?:\([^)]*\))?\s+)?use\s+", "", raw).rstrip(";").strip()
                add(raw.split("{", 1)[0].split(" as ", 1)[0].strip().rstrip(":"))
                continue
            if ntype == "mod_item" and node.child_by_field_name("body") is None:
                name_node = node.child_by_field_name("name")
                if name_node is not None:
                    add(_node_text(name_node, src))
                continue

        stack.extend(reversed(node.named_children))
    return imports, bindings


def _dotted(node: ts.Node | None, src: bytes) -> str:
    """Text of a pure name chain (``a``, ``a.b``, ``this.x``, ``crate::m``), else ``""``."""
    if node is None:
        return ""
    t = node.type
    if t in ("identifier", "this", "self", "package_identifier", "type_identifier"):
        return _node_text(node, src)
    if t == "scoped_identifier":
        return _node_text(node, src).replace("::", ".")
    if t in ("attribute", "member_expression", "selector_expression", "field_expression"):
        obj = (node.child_by_field_name("object") or node.child_by_field_name("operand")
               or node.child_by_field_name("value"))
        attr = (node.child_by_field_name("attribute") or node.child_by_field_name("property")
                or node.child_by_field_name("field"))
        left = _dotted(obj, src)
        if left and attr is not None:
            return f"{left}.{_node_text(attr, src)}"
    return ""


# Per language: call node types, and member-access node type -> (object field, member field).
_CALL_NODES: dict[str, tuple[str, ...]] = {
    "go": ("call_expression",),
    "typescript": ("call_expression", "new_expression"),
    "tsx": ("call_expression", "new_expression"),
    "javascript": ("call_expression", "new_expression"),
    "python": ("call",),
    "rust": ("call_expression",),
}
_MEMBER_NODES: dict[str, tuple[str, str]] = {
    "selector_expression": ("operand", "field"),
    "member_expression": ("object", "property"),
    "attribute": ("object", "attribute"),
    "field_expression": ("value", "field"),
    "scoped_identifier": ("path", "name"),
}


def _extract_call_sites(lang: str, root: ts.Node, src: bytes) -> list[tuple[int, str]]:
    """Return (1-based line_no, call reference) for every call expression in ``root``.

    A reference is ``name`` for an unqualified call, ``qual.name`` when the callee is reached
    through a name chain (a package or module alias, ``self``/``this``, a variable, a type), and
    ``.name`` for a member of any other expression (``f().name()``, ``xs[0].name()``)."""
    sites: list[tuple[int, str]] = []
    call_nodes = _CALL_NODES.get(lang, ())
    stack = [root]
    while stack:
        node = stack.pop()
        ntype = node.type
        name, qual, member = "", "", False
        if ntype in call_nodes:
            fn = node.child_by_field_name("function") or node.child_by_field_name("constructor")
            if fn is not None and fn.type == "identifier":
                name = _node_text(fn, src)
            elif fn is not None and fn.type in _MEMBER_NODES:
                obj_field, name_field = _MEMBER_NODES[fn.type]
                name = _node_text(fn.child_by_field_name(name_field), src)
                qual, member = _dotted(fn.child_by_field_name(obj_field), src), True
        elif lang == "bash" and ntype == "command":
            name = _node_text(node.child_by_field_name("name"), src)

        name = name.strip()
        if (
            name
            and len(name) >= 2
            and name not in _NOISY_CALL_NAMES
            and name.isidentifier()
        ):
            sites.append((node.start_point.row + 1, f"{qual}.{name}" if member else name))

        stack.extend(reversed(node.named_children))
    return sites


def _parse_tree(lang: str, text: str) -> tuple[ts.Node | None, bytes]:
    ts_lang = _ts_language(lang)
    src = text.encode("utf-8", "replace")
    if ts_lang is None or not src:
        return None, src
    parser = ts.Parser(ts_lang)
    tree = parser.parse(src)
    return (tree.root_node if tree else None), src


def _extract_symbols(lang: str, root: ts.Node | None, src: bytes, lines: list[str]) -> list[SymbolOutline]:
    if not lines:
        return []
    raw: list[SymbolOutline] = []
    if lang == "sql":
        raw = _extract_sql_symbols(lines)
    elif lang == "markdown":
        raw = _extract_markdown_symbols(lines)
    elif root is not None:
        if lang == "go":
            raw = _extract_go_symbols(root, src)
        elif lang in ("typescript", "tsx", "javascript"):
            raw = _extract_jsts_symbols(root, src)
        elif lang == "python":
            raw = _extract_python_symbols(root, src)
        elif lang == "rust":
            raw = _extract_rust_symbols(root, src)
        elif lang == "bash":
            raw = _extract_bash_symbols(root, src)

    total = len(lines)
    cleaned: list[SymbolOutline] = []
    for s in raw:
        name = s.name.strip()
        if not name:
            continue
        s.name = name
        s.start_line = max(1, min(s.start_line, total))
        s.end_line = max(s.start_line, min(s.end_line, total))
        s.signature = _clean_signature(s.signature)
        cleaned.append(s)
    cleaned.sort(key=lambda item: (item.start_line, item.end_line))
    return cleaned


def _calls_in_span(
    call_sites: list[tuple[int, str]], start_line: int, end_line: int, own_symbol: str
) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for ln, name in call_sites:
        if start_line <= ln <= end_line and name != own_symbol and name not in seen:
            seen.add(name)
            out.append(name)
            if len(out) >= MAX_CALLS_PER_CHUNK:
                break
    return out


def _byte_pieces(text: str, most: int) -> list[str]:
    """``text`` in pieces of up to ``most`` bytes, cut between two characters."""
    data = text.encode("utf-8", "surrogatepass")
    pieces, start = [], 0
    while start < len(data):
        end = start + most
        while end < len(data) and data[end] & 0xC0 == 0x80:
            end -= 1
        pieces.append(data[start:end].decode("utf-8", "surrogatepass"))
        start = end
    return pieces


def _build_chunks(
    lines: list[str],
    symbols: list[SymbolOutline],
    call_sites: list[tuple[int, str]],
) -> list[ParsedChunk]:
    total = len(lines)
    if total == 0:
        return []

    top_spans: list[SymbolOutline] = []
    for s in symbols:
        if not s.top_level:
            continue
        if top_spans and s.start_line <= top_spans[-1].end_line:
            continue
        top_spans.append(s)

    chunks: list[ParsedChunk] = []

    def append_windowed(
        start_line: int,
        end_line: int,
        sym_name: str,
        sym_kind: str,
        receiver: str,
        signature: str,
        implements: list[str] | None = None,
        interface_methods: list[str] | None = None,
    ) -> None:
        while start_line <= end_line and not lines[start_line - 1].strip():
            start_line += 1
        while end_line >= start_line and not lines[end_line - 1].strip():
            end_line -= 1
        if start_line > end_line:
            return
        cur = start_line
        first_window = True
        while cur <= end_line:
            win_end, overlap, size = min(end_line, cur + MAX_CHUNK_LINES - 1), CHUNK_OVERLAP_LINES, 0
            for ln in range(cur, win_end + 1):
                size += len(lines[ln - 1].encode("utf-8", "surrogatepass")) + 1
                if size > MAX_CHUNK_BYTES and ln > cur:  # long lines are not worth storing twice
                    win_end, overlap = ln - 1, 0
                    break
            # More than one piece only of a single line that is too long, as in a bundle.
            for body in _byte_pieces("\n".join(lines[cur - 1 : win_end]), MAX_CHUNK_BYTES):
                chunks.append(ParsedChunk(
                    chunk_index=len(chunks),
                    symbol_name=sym_name,
                    symbol_kind=sym_kind,
                    start_line=cur,
                    end_line=win_end,
                    content=body,
                    receiver=receiver,
                    signature=signature,
                    calls=_calls_in_span(call_sites, cur, win_end, sym_name),
                    implements=list(implements or []) if first_window else [],
                    interface_methods=list(interface_methods or []) if first_window else [],
                ))
                first_window = False
            if win_end >= end_line:
                break
            cur = max(cur + 1, win_end - overlap + 1)

    if not top_spans:
        append_windowed(1, total, "", "", "", "")
        return chunks

    cursor = 1
    for sym in top_spans:
        if sym.start_line > cursor:
            append_windowed(cursor, sym.start_line - 1, "", "", "", "")
        append_windowed(
            sym.start_line,
            sym.end_line,
            sym.name,
            sym.kind,
            sym.receiver,
            sym.signature,
            sym.implements,
            sym.interface_methods,
        )
        cursor = sym.end_line + 1
    if cursor <= total:
        append_windowed(cursor, total, "", "", "", "")
    return chunks


# ── Public API ────────────────────────────────────────────────────────────────────────────


def parse_file_ast(rel_path: str, content: str, language: str = "") -> ParsedCodeFile:
    """Parse raw file source into symbols, imports, calls, and syntax-aligned chunks."""
    lang = (language or "").strip().lower() or detect_language(rel_path)
    norm = content.replace("\r\n", "\n")
    lines = norm[:-1].split("\n") if norm.endswith("\n") else (norm.split("\n") if norm else [])

    root, src = _parse_tree(lang, norm)
    symbols = _extract_symbols(lang, root, src, lines)
    imports, bindings = _extract_imports(lang, root, src) if root is not None else ([], [])
    call_sites = _extract_call_sites(lang, root, src) if root is not None else []
    chunks = _build_chunks(lines, symbols, call_sites)
    return ParsedCodeFile(
        rel_path=rel_path,
        language=lang,
        line_count=len(lines),
        imports=imports,
        import_bindings=bindings,
        symbols=symbols,
        chunks=chunks,
    )


def _match_symbol(
    symbols: list[SymbolOutline], sym_name: str, s_line: int, e_line: int
) -> SymbolOutline | None:
    """The declaration a client chunk labels. kode labels a member ``Type.method`` (Go:
    ``*Type.method``) where the AST names it ``method`` with receiver ``Type``."""
    if not sym_name:
        return None
    recv, dot, member = sym_name.rpartition(".")
    recv = type_name(recv)
    named = [s for s in symbols
             if s.name == sym_name or (dot and s.name == member and s.receiver == recv)]
    if not named and dot and not _IDENT_RE.match(recv):
        # kode cannot label a generic receiver (``(c *Cache[K, V])`` becomes ``V].Get``).
        named = [s for s in symbols if s.name == member and s.receiver]
    # A label names a declaration inside the chunk's own lines; the same name elsewhere in the
    # file is another declaration.
    pool = [s for s in named if s.start_line <= e_line and s.end_line >= s_line]
    return min(pool, key=lambda s: abs(s.start_line - s_line)) if pool else None


_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _error_spans(root: ts.Node) -> list[tuple[int, int]]:
    """1-based line spans of the ERROR and MISSING nodes of a tree."""
    spans: list[tuple[int, int]] = []
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            spans.append((node.start_point.row + 1, node.end_point.row + 1))
        elif node.has_error:
            stack.extend(node.children)
    return spans


def _parse_chunk_alone(
    lang: str, content: str, start_line: int
) -> tuple[list[SymbolOutline], list[tuple[int, str]]] | None:
    """Symbols and call sites of one chunk parsed on its own, in file line numbers; ``None``
    when the chunk does not parse cleanly by itself either."""
    prefix = "package p\n" if lang == "go" else ""
    text = prefix + content
    root, src = _parse_tree(lang, text)
    if root is None or root.has_error:
        return None
    offset = start_line - 1 - prefix.count("\n")
    symbols = _extract_symbols(lang, root, src, text.split("\n"))
    for sym in symbols:
        sym.start_line += offset
        sym.end_line += offset
    return symbols, [(ln + offset, ref) for ln, ref in _extract_call_sites(lang, root, src)]


def enrich_synced_file(
    rel_path: str, language: str, chunks: list[dict[str, Any]]
) -> tuple[str, list[str], list[str], list[dict[str, Any]]]:
    """Enrich pre-sliced chunks (such as those pushed by ``kode`` via POST /code/sync) with
    ``receiver``, ``signature``, ``calls``, ``implements``, ``interface_methods``, and file-level
    ``imports`` and import bindings in a single AST pass."""
    lang = (language or "").strip().lower() or detect_language(rel_path)
    if not chunks:
        return lang, [], [], []

    max_line = max(max(int(c.get("end_line") or 1), int(c.get("start_line") or 1)) for c in chunks)
    # Reconstruct a line-accurate buffer so one Tree-sitter parse covers the whole file.
    buf = [""] * max_line
    for c in sorted(chunks, key=lambda item: int(item.get("chunk_index") or 0)):
        start = max(1, int(c.get("start_line") or 1))
        c_lines = (c.get("content") or "").replace("\r\n", "\n").split("\n")
        for offset, text_line in enumerate(c_lines):
            idx = start - 1 + offset
            if idx >= len(buf):
                buf.extend([""] * (idx - len(buf) + 1))
            buf[idx] = text_line

    full_text = "\n".join(buf)
    root, src = _parse_tree(lang, full_text)
    symbols = _extract_symbols(lang, root, src, buf)
    file_imports, bindings = _extract_imports(lang, root, src) if root is not None else ([], [])
    file_calls = _extract_call_sites(lang, root, src) if root is not None else []
    # A client may send text that no longer parses as a whole: kode redacts ``key: value`` and
    # ``token := ...`` look-alikes in code, leaving ``repoKeys :[redacted] ...``. Tree-sitter's
    # recovery can then swallow or misplace the declarations that follow, so a chunk touching
    # an error is parsed on its own when that parse is clean.
    errors = _error_spans(root) if root is not None and root.has_error else []

    enriched: list[dict[str, Any]] = []
    for c in chunks:
        c_copy = dict(c)
        s_line = int(c_copy.get("start_line") or 1)
        e_line = max(s_line, int(c_copy.get("end_line") or s_line))
        sym_name = (c_copy.get("symbol_name") or "").strip()
        symbols_here, call_sites = symbols, file_calls
        if any(a <= e_line and b >= s_line for a, b in errors):
            alone = _parse_chunk_alone(lang, c_copy.get("content") or "", s_line)
            if alone is not None:
                symbols_here, call_sites = alone
        matched = _match_symbol(symbols_here, sym_name, s_line, e_line)
        if matched is None and not sym_name:
            # An unlabelled chunk takes the top-level declaration it starts in. A labelled one
            # that matched nothing keeps its label: an enclosing declaration is a guess, and in
            # a tree recovered from a parse error, often the wrong one.
            for s in symbols_here:
                if s.top_level and s.start_line <= s_line <= s.end_line:
                    matched = s
                    sym_name = s.name
                    c_copy["symbol_name"] = s.name
                    c_copy["symbol_kind"] = c_copy.get("symbol_kind") or s.kind
                    break

        if not c_copy.get("receiver") and matched is not None:
            c_copy["receiver"] = matched.receiver
        else:
            c_copy.setdefault("receiver", "")
        if not c_copy["receiver"] and c_copy.get("symbol_kind") == "method" and "." in sym_name:
            # No declaration found (unparseable span): kode's ``Type.method`` label names it.
            recv = type_name(sym_name.rpartition(".")[0])
            c_copy["receiver"] = recv if _IDENT_RE.match(recv) else ""

        if not c_copy.get("signature"):
            if matched is not None and matched.signature:
                c_copy["signature"] = matched.signature
            elif sym_name:
                first_line = next(
                    (ln.strip() for ln in (c_copy.get("content") or "").splitlines() if ln.strip()),
                    "",
                )
                c_copy["signature"] = _clean_signature(first_line)
            else:
                c_copy["signature"] = ""

        client_calls = c_copy.get("calls")
        if isinstance(client_calls, list) and client_calls:
            c_copy["calls"] = [str(x) for x in client_calls[:MAX_CALLS_PER_CHUNK] if x]
        else:
            c_copy["calls"] = _calls_in_span(call_sites, s_line, e_line, sym_name)

        if not c_copy.get("implements"):
            c_copy["implements"] = list(matched.implements) if matched else []
        if not c_copy.get("interface_methods"):
            c_copy["interface_methods"] = (
                list(matched.interface_methods) if matched else []
            )

        enriched.append(c_copy)

    return lang, file_imports, bindings, enriched


# ── Internal repository import resolution ────────────────────────────────────────────────


def resolve_internal_imports(
    importer_path: str,
    raw_imports: list[str],
    known_paths: set[str],
    go_pkg_index: dict[str, list[str]] | None = None,
) -> list[str]:
    """Resolve raw AST import specifiers to existing ``rel_path``s inside the same checkout."""
    if not raw_imports or not known_paths:
        return []

    lang = detect_language(importer_path)
    importer_dir = posixpath.dirname(importer_path)
    resolved: list[str] = []
    seen: set[str] = set()

    def accept(candidate: str) -> bool:
        norm = posixpath.normpath(candidate).lstrip("/")
        if norm in known_paths and norm != importer_path and norm not in seen:
            seen.add(norm)
            resolved.append(norm)
            return True
        return False

    def try_jsts_base(base: str) -> None:
        for ext in ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", "/index.ts", "/index.tsx", "/index.js"):
            if accept(base + ext):
                return

    for spec in raw_imports:
        if not spec:
            continue
        if lang in ("typescript", "tsx", "javascript"):
            if spec.startswith("."):
                try_jsts_base(posixpath.join(importer_dir, spec))
            elif spec.startswith(("@/", "~/")):
                tail = spec[2:]
                for prefix in ("", "src/", "frontend/src/", "app/"):
                    try_jsts_base(prefix + tail)
        elif lang == "python":
            if spec.startswith("."):
                dots = len(spec) - len(spec.lstrip("."))
                tail = spec[dots:].replace(".", "/")
                anc = importer_dir
                for _ in range(max(0, dots - 1)):
                    anc = posixpath.dirname(anc)
                base = posixpath.join(anc, tail) if tail else anc
                if not accept(base + ".py"):
                    accept(posixpath.join(base, "__init__.py"))
            else:
                rel_mod = spec.replace(".", "/")
                for prefix in ("", "backend/", "src/"):
                    if accept(prefix + rel_mod + ".py") or accept(prefix + rel_mod + "/__init__.py"):
                        break
        elif lang == "go":
            # Match internal Go package directories by path suffix (e.g. "acme/kode/internal/config" -> "internal/config").
            if go_pkg_index:
                parts = spec.strip("/").split("/")
                for i in range(len(parts)):
                    suffix = "/".join(parts[i:])
                    targets = go_pkg_index.get(suffix)
                    if targets:
                        for t in targets[:4]:
                            accept(t)
                        break
        elif lang == "rust":
            clean = spec
            for lead in ("crate::", "self::"):
                if clean.startswith(lead):
                    clean = clean[len(lead) :]
            if clean.startswith("super::"):
                parent = posixpath.dirname(importer_dir)
                seg = clean[len("super::") :].replace("::", "/")
                if not accept(posixpath.join(parent, seg + ".rs")):
                    accept(posixpath.join(parent, seg, "mod.rs"))
            else:
                seg = clean.replace("::", "/")
                for base_dir in (importer_dir, "src", ""):
                    cand = posixpath.join(base_dir, seg) if base_dir else seg
                    if accept(cand + ".rs") or accept(posixpath.join(cand, "mod.rs")):
                        break
                    # Strip trailing symbol item (`crate::foo::Bar` -> `src/foo.rs`)
                    if "/" in seg:
                        mod_seg = seg.rsplit("/", 1)[0]
                        mod_cand = posixpath.join(base_dir, mod_seg) if base_dir else mod_seg
                        if accept(mod_cand + ".rs") or accept(posixpath.join(mod_cand, "mod.rs")):
                            break

    return resolved


def build_go_package_index(known_paths: set[str]) -> dict[str, list[str]]:
    """Map Go package directory paths to their primary non-test .go file(s) for :IMPORTS_FILE."""
    by_dir: dict[str, list[str]] = {}
    for p in sorted(known_paths):
        if p.endswith(".go") and not p.endswith("_test.go"):
            d = posixpath.dirname(p)
            if d:
                by_dir.setdefault(d, []).append(p)
    # Keep only the first primary file per package dir so package imports create clean 1-to-1
    # anchor edges rather than fanning out to 20 sibling files in the same package.
    return {d: files[:1] for d, files in by_dir.items()}


# ── Import-aware call resolution ─────────────────────────────────────────────────────────

_IMPORT_SCOPED_LANGS = frozenset({"go", "python", "typescript", "tsx", "javascript"})


def member_name(symbol_name: str, symbol_kind: str = "", receiver: str = "") -> str:
    """Bare name a call uses for a symbol: kode labels members ``Type.method`` or
    ``*Type.method``; the AST and every call site name them ``method``."""
    if symbol_kind == "method" or receiver:
        return symbol_name.rsplit(".", 1)[-1]
    return symbol_name


def type_name(receiver: str) -> str:
    """``*Cache[K, V]`` -> ``Cache``."""
    return re.sub(r"\[.*", "", (receiver or "").strip().lstrip("*&"))


def parse_bindings(raw: list[str] | None) -> dict[str, tuple[str, str]]:
    """``["sb github.com/x/sandbox", "z .x y"]`` -> ``{"sb": (path, ""), "z": (".x", "y")}``."""
    out: dict[str, tuple[str, str]] = {}
    for item in raw or []:
        parts = item.split(" ")
        if len(parts) in (2, 3) and parts[0] and parts[1]:
            out.setdefault(parts[0], (parts[1], parts[2] if len(parts) == 3 else ""))
    return out


def _is_method(row: dict[str, Any]) -> bool:
    return row.get("symbol_kind") == "method" or bool(row.get("receiver"))


class CallResolver:
    """Resolve the call references of a checkout's chunks to callee chunks.

    Go, Python, TypeScript and JavaScript resolve through the caller file's imports:

    - ``pkg.F`` reaches only ``F`` in the package or module the file imports as ``pkg``, and
      nothing when that import is outside the checkout (``errors.New`` never reaches a ``New``
      of the repository).
    - ``F`` stays in the caller's package (Go) or file, then its named imports (Python, TS/JS).
    - ``x.M()`` on a value of unknown type reaches methods ``M`` of the caller's own
      package/file and of the packages/files it imports, receiver type ``x`` and the caller's
      own receiver type first; ``self.M``/``this.M`` stays in the caller's file.

    Other languages keep name matching across the checkout. Every reference keeps at most
    ``limit`` callees, nearest first.

    ``symbols`` rows carry chunk_id, rel_path, language, symbol_name, symbol_kind, receiver,
    start_line; ``bindings`` maps a file to its import bindings (see ``_extract_imports``).
    """

    def __init__(
        self,
        symbols: list[dict[str, Any]],
        bindings: dict[str, list[str]],
        known_paths: set[str],
        limit: int = 4,
    ) -> None:
        self.limit = limit
        self.known_paths = known_paths
        self.go_dirs = {posixpath.dirname(p) for p in known_paths if p.endswith(".go")}
        self.raw_bindings = bindings
        self.by_member: dict[str, list[dict[str, Any]]] = {}
        for row in symbols:
            name = member_name(row.get("symbol_name") or "", row.get("symbol_kind") or "",
                               row.get("receiver") or "")
            if name:
                self.by_member.setdefault(name, []).append(row)
        self._bindings: dict[str, dict[str, tuple[str, str]]] = {}
        self._modules: dict[tuple[str, str], list[str]] = {}
        self._scope: dict[str, set[str]] = {}

    def go_import_dir(self, import_path: str) -> str | None:
        """Checkout directory of a Go import path: the longest path suffix that is a package
        directory. ponytail: without a domain in the first element (``net/http``, but also a
        local module ``acme/kode/...``) the suffix needs two elements, so the standard library
        never lands on a same-named top-level directory; reading go.mod would make it exact."""
        parts = [p for p in import_path.strip("/").split("/") if p]
        shortest = 1 if parts and "." in parts[0] else 2
        for i in range(1, len(parts) - shortest + 1):
            suffix = "/".join(parts[i:])
            if suffix in self.go_dirs:
                return suffix
        return None

    def bindings_of(self, rel_path: str) -> dict[str, tuple[str, str]]:
        if rel_path not in self._bindings:
            self._bindings[rel_path] = parse_bindings(self.raw_bindings.get(rel_path))
        return self._bindings[rel_path]

    def module_files(self, importer: str, spec: str) -> list[str]:
        key = (importer, spec)
        if key not in self._modules:
            self._modules[key] = resolve_internal_imports(importer, [spec], self.known_paths)
        return self._modules[key]

    def _bound(self, caller_path: str, lang: str, local: str, rest: str = "") -> tuple[set[str], str]:
        """(files, or Go package dirs, and the imported symbol name) behind the import bound to
        ``local``, followed by the dotted ``rest`` (``pkg.mod`` of ``import pkg``). Empty
        places: the import is outside the checkout."""
        spec, name = self.bindings_of(caller_path)[local]
        if lang == "go":
            d = self.go_import_dir(spec)
            return ({d} if d is not None else set()), ""
        if lang == "python":
            sep = "" if spec.endswith(".") else "."
            mod = f"{spec}{sep}{name}" if name else spec
            path = [p for p in rest.split(".") if p]
            # Longest importable module first; what remains names a class in it.
            for cut in range(len(path), -1, -1):
                sub = ".".join([mod, *path[:cut]]) if cut else mod
                if files := self.module_files(caller_path, sub):
                    left = path[cut:]
                    return set(files), (left[0] if left else "")
            if name and not rest:
                return set(self.module_files(caller_path, spec)), name
            return set(), ""
        return set(self.module_files(caller_path, spec)), (name or rest.split(".", 1)[0])

    def _lookup(self, caller_path: str, lang: str, qual: str) -> tuple[set[str], str] | None:
        """Resolve a call qualifier through the longest import binding it starts with."""
        binds = self.bindings_of(caller_path)
        if lang == "go":
            return self._bound(caller_path, lang, qual) if qual in binds else None
        parts = qual.split(".")
        for cut in range(len(parts), 0, -1):
            local = ".".join(parts[:cut])
            if local in binds:
                return self._bound(caller_path, lang, local, ".".join(parts[cut:]))
        return None

    def scope_of(self, caller_path: str, lang: str) -> set[str]:
        """The caller's own file (Go: package) plus every one it imports from the checkout."""
        if caller_path not in self._scope:
            scope = {posixpath.dirname(caller_path) if lang == "go" else caller_path}
            for local in self.bindings_of(caller_path):
                scope |= self._bound(caller_path, lang, local)[0]
            self._scope[caller_path] = scope
        return self._scope[caller_path]

    def _rank(self, caller: dict[str, Any], rows: list[dict[str, Any]], prefer: set[str]):
        c_path = caller["rel_path"]
        c_dir = posixpath.dirname(c_path)
        rows = [r for r in rows if r["chunk_id"] != caller["chunk_id"]]
        rows.sort(key=lambda r: (
            0 if type_name(r.get("receiver") or "") in prefer else 1,
            0 if r["rel_path"] == c_path else 1,
            0 if posixpath.dirname(r["rel_path"]) == c_dir else 1,
            r["rel_path"], r.get("start_line") or 0, r["chunk_id"],
        ))
        return rows[: self.limit]

    def resolve(self, caller: dict[str, Any], ref: str) -> list[dict[str, Any]]:
        """Callee chunks of one call reference (``F``, ``pkg.F``, ``x.M``, ``.M``)."""
        qual, dot, name = ref.rpartition(".")
        cands = self.by_member.get(name) or []
        if not cands:
            return []
        c_path = caller["rel_path"]
        lang = caller.get("language") or detect_language(c_path)
        own_type = type_name(caller.get("receiver") or "")
        prefer = {qual.rsplit(".", 1)[-1], own_type} - {""}

        if lang not in _IMPORT_SCOPED_LANGS:
            # ponytail: plain name matching where imports carry no bindings (Rust, shell, SQL).
            return self._rank(caller, cands, prefer)

        go = lang == "go"
        place = (lambda r: posixpath.dirname(r["rel_path"])) if go else (lambda r: r["rel_path"])
        own = posixpath.dirname(c_path) if go else c_path

        if not dot:
            local = [r for r in cands if place(r) == own and not _is_method(r)]
            if local or go:
                return self._rank(caller, local, set())
            if name not in self.bindings_of(c_path):
                return []
            files, symbol = self._bound(c_path, lang, name)
            if not symbol:
                return []
            hits = cands if symbol == name else (self.by_member.get(symbol) or [])
            return self._rank(caller, [r for r in hits if r["rel_path"] in files
                                       and not _is_method(r)], set())

        if qual in ("self", "cls", "this"):
            return self._rank(caller, [r for r in cands if r["rel_path"] == c_path and _is_method(r)],
                              {own_type})
        found = self._lookup(c_path, lang, qual) if qual else None
        if found is not None:
            places, cls = found
            if cls:  # a class imported by name: ``Cls.method()``
                return self._rank(caller, [r for r in cands if r["rel_path"] in places
                                           and type_name(r.get("receiver") or "") == cls], set())
            return self._rank(caller, [r for r in cands if place(r) in places and not _is_method(r)],
                              set())
        # A method called on a value whose type is unknown: stay within the caller's scope.
        scope = self.scope_of(c_path, lang)
        return self._rank(caller, [r for r in cands if _is_method(r) and place(r) in scope], prefer)
