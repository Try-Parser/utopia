# Utopia Cyberworld

## Start here: no coding knowledge needed

1. On desktop, chat opens automatically. On smaller screens, open **Ask Utopia**. Start typing or speaking. **Automatic** routing chooses a ready AI assistant and task mode; its configured model is used without a model selection.
2. Write what you need and select **Send**. For example, ?Explain this project in simple words? or ?Make the heading easier to read.? You do not need to decide whether it is a question or a task.
3. To talk instead, select **Speak** and allow the microphone. Your words appear as text. They send after five seconds of silence. Minimize chat to cancel listening.
4. **Advice only** lets Utopia read project files and suggest changes. **Make changes** lets it edit files on this computer when enabled. If unavailable, ask the person who set up Utopia. It does not publish your project.
5. Read replies in chat. **Activity** shows progress, **Results** shows finished replies, and **Questions** is where you answer a helper who needs information. You can begin with just chat; **Computers** is for looking at detailed work.

Replies use paragraphs, headings and lists to make them easier to scan. Code appears under an expandable **Code** section. After the latest finished reply, **Explain simply** and **What next?** can fill a follow-up question for you when supported. Select **Send** when ready; these suggestions never send on their own or replace a message you are writing.

Utopia opens on **All projects**, showing detected active sessions from supported local AI providers together, regardless of their project. An old saved project filter cannot hide them after refresh. You can still choose one project for this visit; **Show all projects** returns to the full office. Cloud-only or unsupported providers need a compatible activity integration.

The **Halloween** button beside the office controls turns seasonal pumpkins, cobwebs, bats and lights on or off. Your choice is remembered on this device. These decorations do not affect your helpers or their work.

Use **How to use Utopia** in chat whenever you need a reminder. Project memory saves project notes and the last twenty Utopia chat turns locally. Recent linked replies can follow a different supported assistant, and the chat restores after refresh on an updated server. Open Project memory to inspect or edit notes; saving an empty value clears them. Unsent drafts and original attachment bytes are not restored. If Utopia cannot connect or asks for setup help, contact the person who installed it.


A local game-style control room for the AI Department. Six characters represent planning, design, build, review, QA, and security roles. One office combines native tasks, local sessions and recorded checkpoints. The office is live-only. Use **Office view** to switch between **Isometric** and **Top-down** views of the same agents and computers. Camera choice survives reload when browser storage is available.

From the repository root, start:

```text
python scripts/agent_world.py
```

Open **http://127.0.0.1:8787**. The server binds only to loopback. Use `--port 8788` if the port is occupied, or `--runs-root <checkpoint-directory>` to choose a different local evidence root. By default it reads the current user's `.task-runs` directory.

## See work on the computers

Select a department's main monitor for **Code & activity**, or its side monitor for **App preview**. **Computers** opens the same view with a department selector. Native task activity and answers update as events arrive; reported file-change counts appear on the little screens. Select a reported file in the enlarged display to see its current workspace diff. The diff can include edits made before that task. Previewing a file changes no source code. Some large, binary, private or outside-workspace files are unavailable, and diff previews are bounded. Raw commands and tool output remain excluded from the broad office feed and native job history; exact local-session speech bubbles and selected transcripts can display them.

In **App preview**, enter the URL of your already-running local app, such as `http://localhost:3000`, and choose **Connect preview**. The actual page appears in the enlarged screen, then in the department's small side monitor when closed. Its development server's live reload shows UI changes; **Reload** refreshes manually. The app must allow embedding. Remote URLs, credentials, non-HTTP URLs and this office's own port are rejected. The URL remains in browser memory only. Closing with Escape returns focus to the monitor. External sessions with role-only telemetry show their reported role state, without fabricated code or output.

## Watch the living office

**Live office** is the default. Start agents normally in your terminal or editor and recognized local processes arrive in the lobby. Native tasks assigned through this app appear alongside them. Stable avatars walk around furniture to their confirmed departments, show reported work and deliver task packets on explicit handoff events. Select a coworker to inspect its evidence. Departments expand to accommodate role-known parallel sessions.

The office fills the browser window. Select a coworker or choose **Workers** to open the inspector over the right side; **Escape** closes it and restores focus. **Task flow & activity** opens the event feed, work journal, and connection details in a drawer. On phones the drawers cover the screen, so the office remains the whole page when they are closed. **Closer view** enlarges the floor for inspection, and **Whole office** returns to the overview. Assignment opens the journal in the Activity drawer automatically.

Waiting coworkers now walk through reception and the coffee corridor immediately, even before a task event arrives. This is ambient animation: an unknown process still says **Task unknown**, and walking does not change working counts. A confirmed task sends the same worker to its department's chair; an explicit handoff sends it toward the next department. The furnished office includes shared workstations, windows, file cabinets, printers and server racks.

**Pause movement** stops scene travel without stopping real agents. **Play movement** resumes it. Reduced-motion preferences disable movement by default; choosing Play explicitly enables it for this view. If no workers are detected, the office stays empty rather than inventing live staff.

Process detection cannot reveal a session's role or next task. The owning agent workflow can report those through the authenticated metadata helper. Unknown roles stay in the lobby; stored sessions remain in the inventory. Native completion never invents the next specialist. This view observes the workflow your agents already run and does not automatically execute a next step. Reduced motion places avatars at their destination and keeps textual routing evidence.

On task start, call this from your workflow's event hook, repeating every 10–15 seconds while active:

```text
python scripts/agent_world_heartbeat.py --provider Codex --session-id worker-one --state working --role builder --task-id work-42 --workspace <project-directory>
```

On an actual handoff:

```text
python scripts/agent_world_heartbeat.py --provider Codex --session-id worker-one --state waiting --role builder --task-id work-42 --handoff-to reviewer --event-id work-42-review-1 --workspace <project-directory>
```

The receiving session reports its own session identifier, role reviewer, state working and the same taskId. Roles are planner, designer, builder, reviewer, qa and security. Use opaque references rather than prompts or descriptions; task/event IDs are hashed before serving them. A handoff requires role, taskId and eventId; repeated retained events are idempotent and conflicting metadata is rejected. At most eighty handoff records remain in memory for five minutes. Fresh events animate for up to thirty seconds and appear as **Reported handoff** in Field notes. The helper invokes no AI provider and grants no execution permission. Existing plain heartbeat callers remain valid.

## Assign real native tasks

Enable live missions using automatically detected local AI tools and their existing accounts:

```text
python scripts/agent_world.py --enable-live --workspace <repository-root>
```

To make local edit missions available, add `--allow-edits`. Open **Ask Utopia** and type or speak directly. Routing chooses a detected ready provider and specialist automatically; expand settings only for an optional override or to change the allowed access. Type or speak directly: the assistant interprets whether to answer a question or perform requested work; no New task button is needed. Auto (Coordinator) is the default specialist. One or several ready providers work without a selection. Automatic routing uses task hints and shares recent linked context across ready supported providers when shared project memory is available; older servers retain the same provider for compatible follow-ups; manual provider overrides can be remembered. Read only is the default; only coordinator and builder roles can request workspace changes, and only when the operator enabled edits and selected adapter supports them. The UI shows the configured starting workspace. Tasks use the selected provider's existing account and configured model; this interface sets no model or account credentials.

Read-only assistants can read local folders on accessible local drives, including projects outside Utopia's starting workspace. Name a project or give its full path in chat; bounded folder-name discovery provides matching hints under Desktop, Documents, Projects, repos and src. You do not need to copy a project or open another server. This grants no extra write access: edit missions remain scoped to the configured workspace. Use `--workspace-only` if you prefer to restrict reads to the starting workspace. Operating-system permissions still apply. Keep the same server and private data directory when restarting so saved chats remain available; legacy saved turns restore in chronological order. See [ADR 0030](adr/0030-local-folder-access.md).

Codex and Claude Code have native mission adapters. The detector also recognizes other common installed AI tools and shows them with an adapter-needed status when it cannot launch them. New adapters can be registered without rewriting the queue or interface. Detection checks PATH and bounded per-user installation locations every two seconds without executing provider/version/login commands or reading credential stores. Installing or removing a recognized executable updates the mission form automatically; it does not launch anything.

Claude's initial adapter uses restricted file tools: reading/searching for read-only missions, with Edit/Write added for local edit missions. Shell commands, MCP and delegation are unavailable through this adapter. It requires Claude Code 2.1.248 or newer for restricted mode; an older version fails rather than weakening access. These flags follow the [official Claude CLI reference](https://code.claude.com/docs/en/cli-reference). Installed does not mean logged in; account or permission failures are shown as failed runs, with no automatic switch to another provider.

Live tasks run sequentially to avoid simultaneous edits. Ten unfinished missions may be queued. A character animates after its assigned native turn actually starts, and field notes follow recorded command, file, tool, search, and plan events. The character represents the assigned role; it does not invent mappings for the session's internal subagents. There is no made-up live completion percentage. Expand **Agent result** to read the final response. **Turn complete** means the native turn ended successfully, not that tests or review gates passed. Follow the workspace's Frank workflow to assess actual readiness before any delivery.

Use **Cancel mission** to stop queued work or terminate the owned process tree. Changes already made may remain. Windows runs use an owned job object; Linux runs use an owned process group, with stream consumption bounded independently of the leader's lifetime. Owned helper processes are cleaned up when a turn ends, so this queue is not a host for persistent background services. Runs have a 30-minute default limit; `--task-timeout <seconds>` supports 1–7200 seconds. The server never retries or replays missions automatically. A disconnected browser does not cancel a native run. Restarted unfinished records become **interrupted**, with unknown prior process outcome; inspect the workspace before launching replacement work.

Mission history and the requested final answer stay under the user's private `.agent-world` directory, separated by workspace. `--data-dir <private-directory>` chooses another location outside source and workflow evidence folders. Raw commands, tool outputs, reasoning, and CLI stderr are not stored or served. Prompts go to the native subprocess via stdin; Codex uses `--ephemeral` and Claude uses `--no-session-persistence`. Provider identity stays attached to the original job across retries and server restarts. Native access and account behavior belong to the installed CLI; read-only is not a Docker container and the configured repository can have existing trusted hooks or tools. No sandbox bypass option is provided. Browser submission requires a local Origin and session token, and retries of the same retained request ID reconcile the original job.

`--provider-binary claude=<native-executable>` or `--provider-binary codex=<native-executable>` can override an installed executable if it is absent from searched locations. Repeat the option for different providers. The former `--codex-binary <native-executable>` remains a compatibility alias. Shell wrappers are not executed; known npm installations can resolve to their actual Node entrypoint, and unresolved wrappers are shown as unavailable. A runner being available means the executable was found; login is established only by an actual successful run. Authentication or access failures appear as failed jobs. This interface does not commit, push, publish, deploy, or send external messages.

The event interface and invocation follow [official Codex non-interactive documentation](https://learn.chatgpt.com/docs/non-interactive-mode), checked against the installed CLI help. Credentials remain in their original native account store.

## Discover sessions launched elsewhere

The live office automatically scans accessible local AI processes and Codex/Claude session records. Discovery is available even without `--enable-live`, and never launches Claude or another provider. Open **Connections & discovery** for session-list filters and a refresh button. These filters affect the journal inventory, while active characters remain on the floor.

Built-in process signatures recognize Codex, Claude Code, Gemini CLI, OpenCode, Aider, Ollama, LM Studio, Cursor, Windsurf, GitHub Copilot, Amazon Q, and Kiro. Recognition identifies a matching executable or runtime package entrypoint. It does not certify the executable's identity or reveal every chat inside an app. Node/Python mentions in ordinary prompt arguments are not treated as provider entrypoints. Windows uses OS process metadata, Linux uses readable `/proc` records, and macOS offers a partial executable-name scan.

The scanner reads bounded session metadata under `$CODEX_HOME/sessions` or the current user's `.codex/sessions`, and `$CLAUDE_CONFIG_DIR/projects` or the current user's `.claude/projects`. It also reads recent Codex thread IDs from the current user's local Codex runtime logs when available. A Codex state database can add a workspace basename and verified agent role, but is optional; absent or incompatible state databases still allow thread discovery. Versioned database filenames are discovered rather than tied to one installation. Override the profile with `--codex-home <directory>`, or the individual record roots with `--codex-sessions-root <directory>` and `--claude-projects-root <directory>`. It exposes opaque aliases, provider, workspace basename, PID when known, observation time, and evidence. It does not expose prompts, titles, message bodies, commands, account settings, credentials, or reasoning. No discovered metadata is copied to source or persisted by the scanner.

**Process alive** means the OS observed a matching process at the last scan. Its internal session count and task activity may be unknown. An explicit resume/session UUID in process arguments can correlate a session record with that process. **Recently updated** and **Stored session** describe disk records, not running agents. Codex runtime log sightings identify recent activity in an exact thread but do not prove its turn is still working. Process/history inventory refreshes every five seconds, while live Codex metadata is checked more frequently. File and state timestamps alone never make a character animate as working.

For another person's machine, run `python3 scripts/agent_world.py` (or `python` where it selects Python 3) from that person's checkout and open the printed localhost address on the same machine. The default profile roots follow that OS user's home directory; no path from the developer's computer is required. Keep the server on its default loopback address because the inventory describes private local work. Use `--codex-home` only if Codex uses a nondefault profile. A shared server for several people would require a separate authenticated per-machine collector and user isolation; this local scanner does not collect another computer's sessions.

Scans are bounded to 3,000 OS processes, 2,000 traversal entries per metadata root, 200 newest metadata candidates per root, eight header lines of at most 64 KiB each, and 200 returned inventory entries. Active process and fresh adapter entries take priority over history. Limits, skipped aliases, denied access, or unsupported collector lanes show **Partial inventory**. Collector failure clears current process entries while preserving separately read records with unknown activity. Hidden in-app conversations, browser/cloud sessions, Docker/WSL namespaces and inaccessible users' processes require a source adapter; this is not a claim that every session of every application is observable.

For another provider's native executable, add `--provider-process "My AI=my-agent.exe"`. This is an executable-name rule, not a command to execute. For sessions hidden behind a shared app process or model server, have a local integration report metadata:

```text
python scripts/agent_world_heartbeat.py --provider "My AI" --session-id opaque-session --state working --workspace <project-directory>
```

To place an adapter-connected worker in conference while it awaits an answer, report `--state waiting --awaiting-human`; send the next state report without that flag after the human responds. Report every 10–15 seconds and on state changes; allowed states are working, waiting, idle, and ended. The helper calls only the authenticated local metadata endpoint. It launches no provider and sends no prompt. API integrations can GET `/api/sessions` for the session token and POST `/api/sessions/heartbeat` with required provider, sessionId, state, workspace and nullable pid, plus optional role, taskId, handoffTo, eventId and awaitingHuman, using the local Origin and `X-Agent-World-Token` header. The PID is adapter-supplied metadata, not OS verification. States are labeled **Adapter: working** etc.; a heartbeat older than 30 seconds is expired, and after five minutes it disappears. Only fresh adapter-reported work animates an external character. Heartbeats are held in memory and never grant task execution or control over the external session.

### Codex lifecycle bridge

To show Codex sessions and subagents from the local Codex user profile, start the single Utopia Cyberworld server and install its lifecycle bridge:

```powershell
python scripts/install_agent_world_codex_hook.py
```

The installer uses the server's default port 8787; pass `--port <port>` if you started Utopia Cyberworld on another port. It preserves other entries in `~/.codex/hooks.json` and installs a copy of the reporter under `~/.codex/hooks/`. Open `/hooks` in Codex to review and trust the new user-level hooks, then start or resume the session. Codex does not run untrusted user hooks. The current turn's earlier work cannot be replayed by this bridge. `SessionStart`, prompt, tool, stop, interrupt, session-end, and subagent lifecycle events update the office immediately when Codex emits them. Known tool names assign a department; unknown tools remain unassigned. The bridge has no access to a task's private contents and sends no prompt, tool input/output, or transcript. An event older than thirty seconds no longer counts as active work, so a long silent tool can temporarily look idle until another event arrives. Hook coverage depends on the Codex client and tool path; process discovery and local event-log observation remain fallback signals.

The Claude storage layout follows [official Claude session documentation](https://code.claude.com/docs/en/agent-sdk/sessions). For a Codex integration attached to its owning app-server, [official thread-list and runtime-status APIs](https://learn.chatgpt.com/docs/app-server) can supply authoritative thread metadata; starting a separate app-server does not reveal another instance's loaded threads.

## Observe real workflow checkpoints

The office journal includes **Recorded runs**, refreshing local checkpoint metadata every five seconds. The reader supports both Frank `schemaVersion` states with `phase` and portable journal states with `current.phase`. It reads only `<ticket>/<run>/state.json`, limits file size and run count, and exposes only directory labels, phase, tier, modification time, and recorded status. It never serves acceptance criteria, prompts, next actions, credentials, or transcripts.

Checkpoint writers must update their own records. A checkpoint older than 15 minutes without a recorded completed phase appears as **Stale checkpoint**. A recorded completed phase is labeled **Recorded complete**; it does not certify that tests passed or that anything deployed. There is no per-agent mapping or trustworthy completion percentage, so the office does not animate inferred real work. Checkpoint entries cannot launch tasks; sending a chat command submits an explicit native task. A disconnected reader clears its last results and shows an explicit unavailable state.

The live office requires the Python server. Demo simulation, player movement controls and simulated missions have been removed. No hosting or public upload is configured: real evidence stays local. Historical workflow checkpoints have no per-agent events; the live task adapter supplies events only for sessions launched through its own queue.

## Verify

Python regressions run with the existing development tooling:

```text
docker compose run --rm tooling
```

Office model tests use the existing Node development image:

```text
docker run --rm --network none -v <repository-root>:/workspace:ro -w /workspace node:22-alpine3.24 node --test apps/agent-world/engine.test.cjs apps/agent-world/game-model.test.cjs apps/agent-world/office-model.test.cjs
```

The world can scroll horizontally on small screens while page controls and mission content remain responsive. Character controls and crew rows are keyboard buttons, mission creation uses a modal dialog, and operating-system reduced-motion preferences disable character animations and transitions. Browser checks complement these design choices; they do not establish full accessibility conformance.

Python live tests and the browser fixture server execute offline subprocess fixtures rather than model calls. They verify stream handling, native process cancellation, access selection, replay protection, persistence, and actual HTTP/UI journeys; they do not establish native account availability. The optional native connection smoke is separate.

The Chromium browser journeys are `apps/agent-world/browser.test.cjs` and `apps/agent-world/browser-burst.test.cjs`. The parallel-worker journey uses its own fixture server so its 30-second active heartbeat window is independent of the longer interface journey. Run both in the development Playwright Docker environment when changing the office UI or session flow.

The office includes a furnished eight-seat conference room and equally sized, numbered computers. Each department starts with five desks around a shared circular workspace and adds pods for more role-known parallel sessions. Room height grows with new pods, and occupied computers retain stable identities during the visit. Click a computer or select its number in the enlarged display; every workstation has an independent app URL. Changed occupants disconnect the prior preview. Unknown roles remain in reception. Large offices scroll inside the floor view, and meetings are not inferred from the conference furniture.

### Show what agents are doing

Characters now show a reported action and short task name, with different props for Coding, Designing, Reviewing, Testing, Auditing and other observed actions. Native tasks use their mission title and structured tool-event category. A running process without supported work events stays marked Connect activity; the office does not read prompts or guess its task.

An existing agent hook/adapter can call the metadata reporter whenever its task/action changes, and renew its heartbeat at least every30seconds while active:

```powershell
python scripts/agent_world_heartbeat.py --provider Codex --session-id worker-a --state working --role builder --task-id checkout --task-label "Fix checkout layout" --action coding
python scripts/agent_world_heartbeat.py --provider Codex --session-id worker-b --state working --role reviewer --task-id checkout --task-label "Review checkout layout" --action reviewing
python scripts/agent_world_heartbeat.py --provider Codex --session-id worker-a --state working --role builder --task-id checkout --task-label "Fix checkout layout" --action helping --target-provider Codex --target-session-id worker-b
python scripts/agent_world_heartbeat.py --provider Codex --session-id worker-a --state waiting --role builder --task-id checkout --task-label "Checkout patch ready" --handoff-to reviewer --event-id checkout-transfer --target-provider Codex --target-session-id worker-b
```

Helping walks to the exact colleague with a visible link; handoff displays a named task packet and persistent transfer row. The source computer remains assigned to its owner. Use --target-job-id instead of the provider/session pair when targeting a running native office job. Reporting metadata never launches a provider or another task. Display labels are opt-in local metadata, so supply a concise task name rather than private prompt/transcript content. Click a character or Task flow card for its task, current action and destination; click its computer for available output/diffs or its local app preview.

The live office keeps native task assignment, cancellation, and results in the Activity drawer. Its work journal groups native tasks, local sessions, and recorded runs; checkpoint records never create agent characters.

Detected idle/unassigned characters walk reception, corridor and coffee routes as a labelled visual waiting routine. Unknown departments stay unassigned; cosmetic walking never claims tasks, collaboration or meetings. Reported working actors stay at their computers or explicit help/handoff destinations. Pause movement and reduced-motion settings also apply to waiting routines.

### Automatic local tool activity

The live office now reads bounded Claude Code and Codex session event tails automatically. An exact live Claude session with Edit/Write activity goes to a Build computer; Bash and project-reading activity also use Build. Planning, web research and agent coordination use Planning. This department is derived from the tool category, not a claim about a specialist's assigned role. The inspector and computer display identify Local session tool events.

The office feed shows a short timeline of structured actions as they arrive. Each worker's speech bubble automatically shows a short excerpt of the newest instruction, assistant response, tool call or result from that exact local Claude/Codex transcript when the provider writes one. Select the worker or its computer for more of the recorded text. These views may show private code and instructions visible in your CLI or extension, so treat the local office screen as private. Text stays in the local browser session and is not added to the general feed or Utopia Cyberworld history. A provider that exposes only process or session presence cannot supply speech; a reported task label appears only when an adapter actually sent one.

When a Codex app session updates its local runtime database before writing a fresh rollout file, the office follows the exact thread ID in bounded runtime records. Known runtime turn/tool targets add fixed Turn activity and Tool activity labels to that worker's timeline, placing the recently observed session at a shared computer. The selected output view says when the extension has not written a current transcript; runtime log entries cannot reconstruct its CLI-like text. It does not claim the turn is still working or assign a department; an explicit tool/lifecycle event or adapter report is needed for that state.

The office opens with a worker reporting current activity selected. Selecting another worker keeps that selection until the worker disappears. A parent Claude session lists its working subagents in the inspector; its own action remains unknown unless separately observed. The header distinguishes identified workers from process-only connections. On desktop the inspector overlays the right edge of the full-width office; on mobile it opens as a full-screen sheet.

Turn completion stops the working pose. Supported tool events expire after five minutes without activity; unlinked Claude work is shown only while its last event is within thirty seconds. Claude subagent logs appear as separate workers linked to their parent session. The parent inspector lists working children without claiming the parent's own task is known. Fresh Codex task_started/tool events can appear with explicit unknown process linkage. Recorded completed turns do not create live workers. Unsupported providers, hidden threads, truncated/oversized logs and unavailable event streams still need an adapter. Fresh explicit role heartbeats take precedence.

The broad reader exposes fixed activity labels. The browser separately reads bounded exact-session transcript tails for worker speech bubbles and selected output views, including prompt and tool content where the provider wrote it. This does not certify file-change success, tests, or organizational roles. Actual code diffs remain available for native office jobs, and app previews remain user-connected. See [ADR0013](adr/0013-local-session-tool-activity.md).

### Live updates

Sessions and native jobs now share one persistent live stream. The browser receives pushed snapshots rather than requesting them every five seconds. Known local file activity is checked every250ms; native state uses the same producer. Unchanged tails are cached. The connection continues while a tab is hidden, reconnects automatically and clears stale workers if it fails. The header shows Live or Live/partial while receiving the stream. Explicit Refresh discovery and task operations can still make one-shot requests.

Initial discovery and newly started processes/files still depend on the separate, slower background inventory. This is near-live activity, with no guaranteed hard latency. Existing provider/log bounds and unknown states remain. Recorded checkpoint rows are historical evidence and retain their separate refresh. Eight stream clients, finite stream lifetimes and bounded Unicode-safe frames keep resource usage finite. See [ADR0014](adr/0014-live-office-stream.md).

The modern live office has five numbered computers around a shared circular workspace in each department. Employees are actual supported AI sessions and native jobs, not invented staff. Every computer is selectable; departments add more pods when over five workers need desks. The office floor uses camera zoom and drag-to-pan instead of scrollbars.

When a provider records a human-input request or ends an assistant reply with a written question, its worker sits in the conference room while the answer is pending. The question itself appears in the worker bubble when its local transcript is readable; the shared activity feed shows only a fixed waiting label. After the answer and next work event, the worker returns to its computer. On session or task close, workers remain on the floor long enough to walk to breakout or the marked exit before leaving the scene. Disconnecting the local reader still clears the office immediately.

Head bubbles show the latest readable local session instruction, assistant response, tool call or result as the transcript changes. Explicitly reported task and handoff labels appear when no transcript excerpt is available. The office does not fabricate dialogue.

The office uses an isometric game view with a raised floor, walls, doors and furniture. Rotate buttons turn the office in 30-degree steps; on desktop, drag the floor with a mouse or pen to pan. The Top-down view rotates too. Characters still represent supported real sessions or native tasks. On phones, the initial close-up scales to the available portrait height and follows a working or human-waiting employee across departments. Panning or zooming manually stops automatic following; use Whole office to see the full floor. Activity bubbles move around room signs and the fixed controls when space allows. Code, app previews, reported task bubbles and live activity retain their source/ownership boundaries as the camera moves.

Planning activity uses the conference room: reported planning, and Planning department research/coordination, route workers to distinct meeting chairs. Their department computer remains assigned for code/activity and any connected app preview. Coding or another activity returns them to their own desk; explicit helping/handoff follows the recipient's current location. The initial eight chairs expand for additional concurrent planners. Meeting placement reflects activity metadata and does not imply a conversation or expose private reasoning.


## Chat and voice commands

Choose **Ask Utopia** in the lower-right corner to open the docked conversation sidebar and send typed or spoken messages. The desktop sidebar is nonmodal and reserves 360 pixels beside the office. The office and its drawers resize alongside it. On screens below 1000 pixels wide, conversation fills the screen and the covered office is inert until minimized. Minimize returns focus to the launcher; Escape closes it only when focus is inside the panel. Team settings expand from the provider/specialist/access summary above the pinned composer. Suggestions fill the draft without sending. Opening another modal pauses microphone capture and keeps its draft. Choose an available provider once; the default Auto (Coordinator) specialist interprets questions and work requests without a task-mode click. Questions receive direct answers; explicit action requests use the applicable workspace workflow. Unclear requests get a clarification. Access remains explicit and defaults to read only. Every message uses a separate native runner turn in the server's configured workspace. Follow-ups automatically reference the latest retained message from the same provider in this tab; up to three earlier exchanges are included, with each prior answer limited to 2000 characters. Switching providers keeps their conversation context separate. This does not continue a detected terminal session. Intent guidance is model-based; offline tests verify wiring and boundaries, not real model classification accuracy. Use **Questions** for an existing agent's human-input request. Native missions still require `--enable-live`; local edits still require `--allow-edits` and an eligible provider/role. Read only remains the default.

Type up to 600 characters and select **Send command**, or use Ctrl/Command + Enter. The microphone control (**Speak command**) starts browser speech recognition only after you select it. The panel shows interim speech under the composer and places final recognized text in the draft. After 5 seconds of silence, the final command sends automatically with the selected routing/access. **Finish & send** ends capture and waits for final recognition. Closing the panel, hiding the page, permission denial, recognition errors, no final speech, and text exceeding 600 characters do not automatically send a command. An oversized transcript is retained as a bounded draft for editing.

Speech recognition requires browser support and microphone permission; typing remains available otherwise. Browser recognition may send audio to its speech service. Utopia adds no audio-upload endpoint or recording store. Test speech accuracy with your actual browser and microphone; simulated recognition checks do not prove real microphone behavior.

The panel shows at most twenty command/response pairs. On an updated local server, Project memory restores this project conversation after refresh and shares up to three linked recent replies across supported providers. User-edited project notes (2,000 characters maximum) are saved outside the repository beside private task history and pinned when each new message is accepted. Notes and replies are quoted data, never extra permission to change files. External session transcripts and account settings are not imported. Notes are sent to the chosen provider with subsequent messages; avoid storing passwords or keys. Conflicting note saves retain your draft and offer Reload saved notes. Progress and answers come from the existing runner's live stream. If submission has an unknown outcome, **Retry same command** reconciles the original request ID with its original provider/access instead of creating another task. Keep the tab open to reconcile; a reload loses this in-memory retry state, as with the existing runner. Submitted task history and parent reference IDs follow the runner's existing local storage policy; quoted conversation text is resolved from that history rather than saved again. An updated server restores the saved conversation; older servers still start a fresh visible conversation on refresh and show shared memory unavailable. Reconnect memory retries a failed restore before enabling new submissions. Reported file cards in chat open the current workspace diff, which can include earlier changes; a finished reply does not certify review or test approval. See [ADR 0029](adr/0029-shared-project-workspace.md).

The live HTTP stream sends both channels on every new connection, then sends only changed channels. Session activity no longer retransmits unchanged native task history. Heartbeats, reconnect behavior and existing origin/admission checks remain in place.


Office camera, movement, coordinates and the Ask Utopia launcher wrap together along the bottom of the available office. Narrow docked widths create another row instead of overlapping. In very short compact windows the header controls scroll independently so all actions remain reachable.
# Chat files

In Ask Utopia, select **Attach**, drop a file onto the message box, or paste a screenshot. PNG/JPEG images and PDF/Word (DOCX)/Excel (XLSX)/PowerPoint (PPTX) documents (1 MiB each), plus UTF-8 text/code files (64 KiB each) are supported: up to 4 files and 2 MiB total. Documents are read as text: embedded images/charts and exact layout are excluded. Scanned PDFs need screenshots or an OCR text copy. Spreadsheet formulas are shown without running them, and cached values may be old. Reading errors appear in chat before contacting an AI. Legacy DOC/XLS/PPT, archives and audio/video are not supported. Add a message explaining what you need, then Send or Speak; voice auto-send includes the selected files. Remove a file with its × button before sending.

Files are sent to the assigned AI assistant. Utopia discards original contents after the run; names and replies can remain in local history, and replies may quote your files. Reattach files when needed for follow-up questions. Refreshing the page clears unsent files. If Attach is disabled with an update note, use a local server running the updated backend.


### Optional PDF reader setup

The core server and Office readers require Python standard library only. PDF reading uses a separate optional interpreter with pypdf 6.21.1 or newer. The pinned setup is:

```powershell
python -m venv "$env:USERPROFILE/.agent-world/document-reader-v1"
& "$env:USERPROFILE/.agent-world/document-reader-v1/Scripts/python.exe" -m pip install --require-hashes -r scripts/requirements-agent-world-documents.txt
```

Utopia detects that private environment automatically. On Linux use `.agent-world/document-reader-v1/bin/python` under your home. Alternatively set the server-owned `AGENT_WORLD_DOCUMENT_PYTHON` to an interpreter with the optional reader. Restart the local server after setup. The UI advertises PDF only when the reader is ready; existing image/text and standard-library Office support do not depend on pypdf. Do not install optional dependencies into the core server environment to enable them.

### Halloween office

The Halloween toggle shows wall/floor decorations and gives coworkers witch, pumpkin or vampire costumes. Decorations stay with their walls as you rotate the office. Artwork covers multiple walls so the office still looks festive when the cutaway hides one side. Top-down view shows flat holiday symbols instead of edge-on wall artwork. Outfits follow each coworker as they sit or move. Turn Halloween off to restore the usual office. This changes appearance only; coworkers keep their names, roles and sessions.

Halloween includes large wall banners, bat pairs, hanging ghosts, and large pumpkin clusters beside reception and inside rooms. Decorations follow the Halloween toggle and remain on their wall or floor when the office rotates.

Chat defaults to Automatic routing: type or speak a request without choosing an assistant or model. It routes coding, review, testing and security toward ready Codex, and questions, planning and design toward ready Claude Code, with a compatible ready adapter as fallback. Retained follow-ups prefer their existing assistant. These are local routing hints, not a model-quality ranking; the provider uses its configured default model. Optional manual provider/specialist overrides remain in settings. Existing access limits, server edit authorization, attachments and exact retry identity still apply. Installed tools without a launch adapter remain unavailable, and authentication is checked by the provider at launch.

On startup, each discovery channel places its already-detected workers at their current assigned desk, conference seat or cafe seat when its first authoritative snapshot arrives. A delayed sessions feed still initializes correctly after native standby employees are visible. New workers discovered later enter normally, and actual activity changes keep their existing walking transitions. Empty departments are not populated with invented active sessions.
