---
name: trace-code
description: Find out what a change to a function, type or file would touch, from the synced code graph. Use before changing shared code, or when asked who calls something or how a part of the code works.
---

# Trace code before changing it

1. Call `list_code_repos` for the `repo_key` of this repository. Note when its checkout was last updated.
2. If you do not know the name of the symbol, call `search_code` with what it does in plain words.
3. Call `inspect_code_symbol` with the name. It returns the definitions, callers, callees, importers and the decisions that mention it. Do the same for each caller that would have to change, until you reach code that would not.
4. The index holds the last sync. Read a file before you rely on a line of it, and search the working tree for callers that are newer than the index.
5. Answer with `path:line` for each place. Keep what you have read apart from what only the index says, and name the remembered decisions that a change would go against.
