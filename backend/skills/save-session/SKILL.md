---
name: save-session
description: Keep what this session has found out in the project's long-term memory, so that later sessions and other agents need not find it out again. Use at the end of a task, or when the user asks to remember, save or hand over the work.
---

# Save what this session found out

1. Go over the conversation and list what a later session would have to find out again: decisions with their reasons, constraints, gotchas, the cause of a bug, what the user wants. Leave out the diff, test runs and what the code says plainly. There are usually three to eight such facts, and sometimes none.
2. For each one, call `search_memory` with its subject. Skip it when memory says the same already. When memory says something that is no longer true, note the uuid of that fact.
3. Call `remember_fact` once per fact. Write `fact` as a whole sentence that names its subject, gives the reason, and can be understood without this conversation. Pass the uuids of the facts it takes the place of in `replaces`.
4. Leave out passwords, keys, tokens and personal data.
5. Tell the user in a short list what was stored and what it replaced. When a call answered "Not stored", say so and name the fact.
