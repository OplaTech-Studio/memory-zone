<!-- BEGIN:nextjs-agent-rules -->
# This is NOT the Next.js you know

This version has breaking changes — APIs, conventions, and file structure may all differ from your training data. Read the relevant guide in `node_modules/next/dist/docs/` before writing any code. Heed deprecation notices.
<!-- END:nextjs-agent-rules -->

# Dashboard numbers: do not invent a savings metric

The dashboard deliberately shows **no** "Context Saved / X% fewer tokens" figure, and the
API no longer returns `tokens_saved`, `tokens_saved_pct`, `baseline_tokens` or
`with_memory_tokens`. Do not add them back, and do not derive a percentage from what is there.

The reason is not caution, it is that the quantity is unobservable from this system. A savings
figure compares against what a developer's agent *would* have spent without memory — that spend
happens in the agent's own process, on its own key, with its own model, and this platform never
sees it. The old number came from a hardcoded assumption plus a `characters/4` estimate, with the
platform's own ingestion cost not subtracted, and it was inflated roughly fivefold for months
because one constant in it had never been checked against a real call. A percentage on a
dashboard gets screenshotted into slides.

What the page shows instead is labelled by how it was obtained — **measured** (token counts from
the model endpoint), **counted** (exact Neo4j/SQLite rows), **estimated** (`characters/4` block
sizes, which understates Vietnamese). Keep those labels when editing.

Also deliberate: no ratio between build tokens and read tokens. They are different currencies
paid by different parties, so dividing them reads as payback and is not one. "Which project is
nobody using" is answered by `Reads = 0`, which the table already highlights.

And when rendering a context block, always surface `budget.truncated` / `budget.budget_too_small`.
A shortened block that looks complete is the failure mode this was built to prevent.

# Knowledge Base: `pending` is an inference, and the label says so

`KnowledgeBase.tsx` shows `failed` and `pending` per document. They are not the same kind of
number and the panel must keep saying which is which. `failed` counts terminal rows the
consumer wrote — exact. `pending` is `chunks - done - failed`, because it is a subtraction
(chunks sent minus chunks finished); it therefore also counts a chunk that died without ever
reporting. Do not relabel it "in queue" or render it as a live
queue depth.

Two consequences already handled, worth not undoing. Polling stops after `MAX_POLLS` — "until
pending is zero" is not a condition that always ends, for the reason above. And the poll effect
depends on a *boolean*, not the document array: depending on the array re-ran the effect on
every poll, restarting the interval with the counter back at zero, so the bound never applied.

# Show backend error text verbatim on upload

The upload endpoint distinguishes a scanned PDF with no text layer, an unsupported file type,
and a document that splits into more chunks than the worker budget allows. Each message says
what to do next. Replacing them with "Upload failed" is the difference between "run OCR and try
again" and a mystery — `src/lib/kb.ts` passes `body.detail` on unchanged, deliberately.

# Texts of the API are written for programs

Do not show the `message` or `note` of an answer. They are for the callers of the API ("Poll GET
/memory/jobs/{job_id}, then read ..."), and clients depend on them, so they cannot be reworded
there. Say what happened from the fields. A `detail` may be shown, because most of them say what to
do next; pass it through `errorText` (`lib/api.ts`), which holds back the few that do not. The
upload errors above stay verbatim.

A route that answers with a `job_id` has only queued the work. The page follows the job itself, as
`useDashboardData.ts` does for the rebuild of the communities: it stops when the job is over, the
project is left or too much time has passed, and `lib/communityRebuild.ts` has the words for each case.

# Rules the page relies on

- Every request but the sign-in goes through `jwtFetch` (`lib/api.ts`), or a session that is over
  shows as "Try again" for ever. `lib/hooks.check.ts` clicks through the hooks to see that.
- What lies over the page (a dialog, a drawer, a menu) calls `useLayer`: Escape closes only the topmost
  one, and the focus goes in, stays and comes back. Mark the control that gets it with `data-focus`.
- "Not known yet" is null, never 0 or an empty list. The page says "No sagas yet" and "0, counted" only
  when the server has said so.
- Text sizes are in rem, so that the size set in the browser counts.
- There are two looks. Components use the colour names only; `globals.css` has the values of both, and
  a colour of the palette that is used for text needs a light value there. What is drawn on a canvas
  takes its colours from a table by `useLook`. `lib/appearance.ts` sets the look before the first paint.
