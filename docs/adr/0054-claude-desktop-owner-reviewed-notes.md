# 0054: Claude Desktop pushes owner-reviewed notes through a local MCP extension

Status: Accepted (2026-12-12)

## Context

The owner wants the assistant to know what Claude Desktop knows. No API or file
lets another program read Claude Desktop data. Claude Desktop can, however, call
a local stdio MCP server packaged as a `.mcpb` extension.

## Decision

- Ship `Utopia-Teams-Claude-Connector.mcpb` next to Setup.exe. It runs the
  installed runtime
  (`${HOME}\AppData\Local\Programs\UtopiaTeamsAssistant\runtime\python.exe -I -B`)
  on a bundled launcher, which imports `teams_assistant.desktop_connector` from
  the installed app.
- It has one tool, `save_work_context` (items 1-5, each at most 400 characters).
  The tool writes through `lessons.add(pending=True)`:
  - the same `lesson_text` filter as Teach;
  - global owner scope;
  - stored as `state='retired'`, `via='claude_desktop'`, unapproved.
- Such a row influences no reply or native run until the owner chooses Use in
  the Learning window. Use means restore, which makes the row approved and
  active.
- Don't use sets `via='claude_desktop_refused'`. The row stays unapproved and
  retired, blocks the same sentence from being saved again, and is evicted
  before any active lesson. A later Use or Edit sets `via` back to
  `claude_desktop`.
- Bounds:
  - 50 waiting rows, 400 total, 200 active (enforced on restore and edit);
  - 64 KiB per JSON-RPC line;
  - `BEGIN IMMEDIATE` with a 5 s busy timeout, filtering before the lock, and
    COMMIT before any reply.
- `lesson_text` refuses invisible characters for every lesson source, both when
  saving and when reading:
  - categories Cc, Cf, Co, Cs and Cn;
  - variation selectors and tags;
  - default-ignorable blanks;
  - a combining mark with no base.

  It also checks the NFKC form.
- The connector never sends anything, reads Teams, lists or reads lessons,
  changes settings or creates the store.
- Install and Uninstall refuse while any process runs from the install folder.
- Not included: an MCP SDK, a list or delete tool, a sync job, and
  `server/discover` support until a real capture needs it.

## Consequences and residuals

- R1: the owner may approve an injected sentence without reading it.
- R2: paraphrases are not de-duplicated.
- R3: an "already known" reply reveals that an identical global lesson exists.
- R4: any process running as the same user can start the server; such a process
  can already write the store.
- R5: useful facts that contain a refused word are refused.
- R6: Claude Desktop's own MCP log may hold tool arguments.
- R7: a save on a full store evicts the oldest unapproved retired row (waiting
  notes, Don't use tombstones, retired learned lessons). This can happen at most
  50 times before the owner acts.
- R8: a redirected LocalAppData breaks the `${HOME}` command path.
- R9: Use on a waiting note whose sentence was already made global by Use for
  everyone leaves two identical active lessons; the owner retires one.
- R10: lookalike letters from other scripts (Cyrillic or Greek letters inside
  Latin words) are not folded; the keyword filter misses them.
- Worker learning on a full store evicts waiting notes first.
- Step 0, a capture of a real Claude Desktop session, is still pending.
