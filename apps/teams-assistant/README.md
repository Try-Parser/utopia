# Local Teams assistant

**Response privacy:** Guarded local AI execution uses the existing local account. The model checks its draft in context, and final replies receive a tool-free privacy review plus a fresh secret check immediately before sending. Normal work architecture, account use and access questions remain answerable. A bounded wording repair can remove a questionable detail and recheck the safe answer while retaining its facts and uncertainty. Cached drafts and retries use the same checks, without repeating native work. Existing file/tool, recipient and action guards remain; these layers do not guarantee absolute read isolation or perfect model judgment. Live replay and rollout still require their separate verification gates. The same review also notes project claims the run's read sources or native evidence do not support; one repair rewrites only those claims, and if it fails the original reply is still sent with an 'Unconfirmed claims' note in History. Grounding never holds a reply; only privacy can.

**Local AI execution:** The single reply path uses the guarded installed CLI with its project context and approved work tools. Codex requires a passing sandbox check and receives the trusted work-tool server through authenticated local HTTP MCP. Browser work uses a parent-owned Chrome bridge for approved numbered staging environments, reusing the existing signed-in profile. It controls its own new tabs and reports observed assertions. The model interprets each message with its conversation, reply parent and relevant local Claude/Codex work history; keyword matching does not decide intent. Saved history supplies context and must be rechecked for current results.

Work tools cover Jira reading, creation and updates, local repository investigation, Datadog and CloudWatch evidence, numbered staging browser/API checks, and Jenkins pipeline builds. They reuse approved account sessions and verify write results. A Jenkins queue receipt stays pending until its build result and requester provenance are checked; equivalent default parameters cannot trigger a duplicate build. Replies preserve confirmed findings when a later observation fails, and current test claims require fresh assertions after the last browser input. Essential missing task details go to the original requester after relevant lookup.

An explicit local-owner recovery can retire historical failed runs without replaying them or claiming they completed. Their original records and unknown outcomes remain intact. Fresh authorized work can then proceed; old request IDs and replies that explicitly depend on them remain protected. Recovery uses private backups, application locks and checked durable evidence. It does not resend old Teams messages or grant new account permissions.

Connection checks follow the task. Browser verification reuses the existing Chrome session without requiring an unrelated API or AWS login. Explicit WEB API/account work can renew its registered grant through a parent-controlled consent flow when that session is available. It verifies the account and requested permissions; password or OTP prompts produce a specific access diagnostic.

**Choose your character:** Open Settings → Connection → Chibi appearance, or choose during first-run setup. Kai is the existing developer, Nova is a fox and Mochi is a robot; the classic appearance remains available. Each new character relaxes when idle and reacts when poked. Save to switch immediately while keeping your Teams connection and conversation history.

Native replies report whether verification actually ran, its environment, checks and evidence, or the specific blocked prerequisite. Saved instructions and old results are useful context; they are not a current staging pass. Native tasks retain completed outcomes across a restart and hold uncertain interrupted runs instead of repeating their effects. Useful project/testing lessons are remembered only after the reply was delivered, stay with the same person/chat, carry provenance and require rechecking. Review or forget these through the existing conversation-context controls.

Settings → Reply behavior now separates **role/personality** from **permissions**. Public web research and Jira comment reading are on by default. Code edits and isolated Python checks are off by default; enabling either also requires selecting the eligible work folders. Ordinary source code can be edited with conflict checks; private, agent-policy, security and build/deployment files remain protected. The check tool runs Python unittest discovery on a sanitized copy in an offline Docker container, not arbitrary host commands or the full project stack.

You can ask “Review the comment in this Jira link,” “Investigate this project's issue,” or “Search the web for the current documentation.” Focused Jira links fetch that comment, and requests for a discussion/discovery read a bounded paginated thread. Related ticket metadata provides keys for follow-up research; missing access and truncated coverage are reported. Public page reading does not inherit a browser login. Private/group answers use Teams' native quoted reply so readers can follow the original question; channel answers retain the existing thread. Optional edits/checks require an explicit request and the corresponding local setting. Jira posting, commits and deployment are not granted by those settings.

Open `pythonw scripts/teams_desktop.py` for the animated desktop companion, or run `python scripts/teams_reply.py` from the repository. This worker reads new Teams DMs and explicit group-chat mentions from approved work accounts and replies in the same conversation using the signed-in work account. Greetings, general questions and friendly jokes are welcome. Project-specific questions use retrieved work evidence; general conversation does not search project files or services. Replies come only from work sources and say plainly when those hold no answer; a message that holds a secret value is left unanswered and shown in History. In your own 1:1 between your accounts you can ask for a summary of messages others sent you in the last 24 hours. It uses an installed local AI CLI and its existing login; no separate model API key is needed. CLI usage can still consume the account's quota. Replies are natural and concise.

## Install on Windows

Run **Utopia-Teams-Setup.exe**, then open **Utopia Teams Assistant** from the desktop or Start menu. The installer includes Python and Tk, so a separate Python installation is not needed. Your existing Codex or Claude installation and its sign-in are used automatically.

The first-run wizard walks through four steps:

1. Enter your name and role, and choose the 3D or Classic chibi.
2. Enter the Application (client) ID and Directory (tenant) ID from your Microsoft Entra app registration.
3. Choose project folders. Jira/Confluence connection details are optional.
4. Choose reply preferences, sign in to Microsoft, then select whether to start automatic replies.

You can finish without starting replies if sign-in is still awaiting administrator approval. Interrupted setup resumes on the next launch. Existing valid settings are preserved and open normally. To revisit setup, pause replies and choose **Settings → Open setup wizard**.

The chibi starts at the bottom-right above the taskbar and can be dragged elsewhere. Appearance changes keep the smooth Windows transparency renderer. Application files install under `%LOCALAPPDATA%\Programs\UtopiaTeamsAssistant`; private settings and history remain under `%LOCALAPPDATA%\Utopia\teams-assistant` and are kept when uninstalling.

## Images and natural conversation

Paste a screenshot or image into an approved Teams conversation, with a question if you have one. The assistant can read PNG, JPEG, GIF and WebP images, consider recent conversation context and investigate related project evidence. Images are temporary inputs, not saved into conversation history. Images shared as external/file references may be unavailable with the current permissions; the assistant says when it cannot inspect them.

In **Reply behavior**, choose whether images and reactions are enabled and whether it should select between answering, reacting and staying quiet. Questions still receive an answer. A brief acknowledgement may fit a reaction; a finished exchange may need no further message. It follows your name, voice, teaching examples and answer-length preferences. These choices do not widen approved conversations or permit personal-data disclosure or unsupported work claims.

## Developer setup on Windows

Register a single-tenant public desktop client in Entra with redirect `http://localhost`. Add Microsoft Graph delegated `User.Read`, `Chat.Read` and `ChatMessage.Send`. Tenant policy can require administrator approval even when a permission normally permits user consent.

```powershell
python scripts/teams_reply.py configure --client-id YOUR_APP_ID --tenant-id YOUR_TENANT_ID --projects-root C:\Projects --atlassian-site https://YOUR_SITE.atlassian.net --atlassian-env C:\Private\atlassian.env --jira-project YOUR_PROJECT --confluence-space YOUR_SPACE
python scripts/teams_reply.py login
python scripts/teams_reply.py doctor
python scripts/teams_reply.py search "What does the billing subscription feature do?"
python scripts/teams_reply.py run
```

`login` opens the Microsoft sign-in page and temporarily listens on a random loopback port. Complete sign-in in that browser. Opening localhost before starting login will show connection refused; no persistent localhost site is created. Configure first, then sign in; `doctor` reports installation and saved authentication, not a successful live model inference.

The selected private environment file must contain `ATLASSIAN_SITE`, `ATLASSIAN_EMAIL` and `ATLASSIAN_TOKEN`. Keep it outside approved repositories. Other key names and prefixes are set in `organization.owner.credential_keys` (`email`, `jira_token`, `bitbucket_token`, `atlassian_prefixes`). Jira project and Confluence space allowlists are required; no allowlist means that source is disabled. Failed or expired credentials leave local evidence available and mark the affected external sources unavailable. `search` prints only source metadata and availability, never source bodies or credentials.

The default configuration is `%LOCALAPPDATA%\Utopia\teams-assistant\config.json`. Repository roots are discovered beneath the supplied project roots; hidden agent folders, dependency trees and worktree caches are skipped. Inspect the resulting repository list and add useful aliases in this private config. Tracked project source/docs are searched with hard file and byte bounds; configured work documents and sanitized daily activity are separate bounded local sources. Remote Bitbucket is represented by local checkouts and immutable origin links; this worker does not fetch remote branches or inspect live PR status.

### Organization profile

The repository contains no organization data. Everything that names one organization (Atlassian site, Bitbucket workspace, Jenkins controller, Console and staging hosts, the OAuth consent host, people to tag on new tickets, owner names and account ids, environment names, Jira custom field ids, watched repositories, saved-memory names) lives in the same private `config.json`. The worker validates it at start-up (a malformed value rejects the configuration and names the field) and applies changes on restart. An absent value disables the capability that needs it; nothing falls back to a built-in organization. Allowlists are built exactly from these values: whole host names, an escaped staging template with one bounded number, and an escaped workspace.

| Setting | Config path | Example |
|---|---|---|
| Atlassian site, projects, spaces | `atlassian.base_url`, `.projects`, `.spaces` | `https://example.atlassian.net`, `["ENG"]` |
| Atlassian credential file (each person's own; never imported) | `atlassian.env_file` | `~/Desktop/work-access.txt` |
| Bitbucket workspace | `atlassian.bitbucket_workspace` | `example-org` |
| Owner account ids (owner's own; never imported), team, new-ticket mentions | `atlassian.owner_account_ids`, `.default_team_id`, `.new_ticket_mentions` | `[{"account_id": "557058:…", "name": "Jordan Lee"}]` |
| Jira custom fields | `atlassian.fields` (`testing_instructions`, `affected_pages`, `rc_ready_prs`, `team`, `story_points`, `test_environment`, `monitoring_source`, `sprint`) | `{"sprint": "customfield_10038"}` |
| Saved workflow rule names | `atlassian.workflow_rule_memories` | `["tickets-stop-at-waiting-for-qa"]` |
| Jenkins controller | `jenkins.url` | `https://ci.example.test` |
| OAuth MCP servers and the bot's own aliases | `connections.oauth_servers`, `connections.bot_aliases` | `{"example-mcp": "example-mcp-bot"}` |
| Watched repositories | `reply_behavior.native_watched_repositories` | `["web-api", "web-app"]` |
| Product name, owner names and credential files (owner's own; never imported) | `organization.product_name`, `organization.owner` | `{"display_names": ["Alex Rivera"], "delivery_credentials": "~/Desktop/work-access.txt"}` |
| Console and consent hosts | `organization.hosts.console`, `organization.hosts.auth` | `["console.example.test"]`, `api.example.test` |
| Environments | `organization.environments` (`staging_prefix`, `staging_host_template`, `release_candidate_aliases`) | `stage`, `stage{n}.example.test` |
| Account kinds for reconnects | `organization.accounts` | `{"web": {"description": "WEB API/MCP account work", "connection": "example-mcp"}}` |
| Pinned sign-in procedures, work collection | `organization.memory.operational_procedures`, `organization.work_collection` | `["retry-on-disconnect"]`, `~/Desktop/projects` |

[`tests/fixtures/example-organization.json`](../../tests/fixtures/example-organization.json) is a complete example; the tests run under it.

To share these values with coworkers, the owner gives them a JSON file holding only these sections (the same shape as the example). Coworkers choose **Import organization profile** in Settings or in the setup wizard's Project knowledge step. The import accepts only the keys in the table. The owner's personal settings (`organization.owner`, `atlassian.owner_account_ids` and `atlassian.env_file`) decide whose credential files are protected, whose requests count as the owner's and which file holds the owner's Atlassian token, so the import skips them, lists them as not imported and keeps the coworker's own. It refuses anything that looks like a password or token (credential files are named, never copied) and values nested more than 8 levels deep, validates the result with the checks the worker runs when it loads its configuration (organization profile, reply behavior and connection settings), lists every value it adds or replaces, and writes nothing until the coworker chooses Import.

## Operation

Open the desktop companion with `pythonw scripts/teams_desktop.py`. It requires Windows and an installed Python with Tkinter. Drag the character to move it. Both idle and active views keep the controls out of the way: hover over the character for a small **More** badge, or right-click/press Shift+F10 to open **History**, **Settings**, **Hide** and **Quit**. Hide keeps the notification-area icon available; right-click that icon to Show or Quit. Double-click the character or press Ctrl+H for History; Ctrl+, opens Settings. Quit stops only a worker started by this desktop app. Opening the app does not start automatic replies.

The 3D-rendered character relaxes into a seated pose after about 45 seconds without activity. Poke it for a brief reaction; dragging and double-clicking do not poke it or send any message. Its notification appears for new activity, stays while work is underway, then fades after about seven quiet seconds. Repeated status refreshes do not keep it visible. Hiding a notification keeps the character in place. **Reduce animation** removes floating and fading while retaining notifications and pose changes. The character uses transparent rendered images rather than an interactive 3D model.

You can drag the character to the left or right edge of a monitor. Its movement uses the visible character rather than invisible window padding; the menu badge and notification stay reachable at the edges.

The small menu badge is centered directly above the character's head and stays reachable near screen edges. The speech notification keeps its tail pointed toward the character; it flips below with an upward tail when there is no room above.

When restoring an existing active reply session after an app update, `pythonw scripts/teams_desktop.py --resume-replies` opens the companion and queues its normal Start action. The same sign-in and single-worker checks apply. A normal launch without this option waits for you to choose Start replies.

Teams delivery uses Microsoft Graph webhooks. **Automatic** relay mode creates a temporary HTTPS address when you choose **Start replies**. The worker first binds its own notification receiver, then starts a managed Cloudflare tunnel; a verified official `cloudflared` download is used if it is not already installed. You need an internet connection, but no Azure subscription or Cloudflare account. Pausing or quitting the owned worker closes its tunnel. Opening or hiding the desktop alone does not start a relay.

[Cloudflare Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/) have no uptime guarantee and change hostname on restart. Use **manual** relay mode with a stable HTTPS URL for an always-on deployment. Only the Teams callback receiver is exposed. The worker reconciles its previous callback subscriptions before replacing them; uncertain remote writes remain held rather than blindly duplicated. [Microsoft's polling requirements](https://learn.microsoft.com/en-us/graph/api/resources/teams-api-overview?view=graph-rest-1.0#polling-requirements) permit Teams change-detection polling only once per day. There is no frequent-polling fallback.

Start replies opens one progress dialog while the receiver, tunnel and Teams subscriptions connect. Background commands stay hidden. Hide dismisses only that dialog. **Connection** shows connection steps, heartbeat age, retained subscription/message counts and retry activity; **Copy diagnostics** excludes chat text, credentials and callback addresses. Settings shows the public URL only in Manual mode; the receiver port is under collapsed **Advanced** settings.

Transient connection failures retry automatically with increasing delays. A confirmed reconnect checks for eligible missed messages using the retained delivery history; sent replies stay deduplicated and uncertain sends remain held. Authentication failures require **Reconnect Microsoft** while stopped. A temporary tunnel can still be unavailable; recovery is not an uptime guarantee.

Settings also exposes **Application (client) ID** and **Directory (tenant) ID** from Microsoft Entra. Save only while replies and sign-in are stopped, then sign in with the new registration. Each registration keeps separate private tokens and history. Existing registration files stay in place; switching back restores them. IDs are validated before saving. After sign-in, the primary button shows disabled **Signed in**. This checks saved credentials locally; Start replies checks Microsoft access. An expired access token can refresh without another interactive login. Use **Reconnect Microsoft** while replies are paused if consent was revoked or the saved sign-in no longer works.

`run --draft --once` processes one notification iteration and retains drafts without sending; it still needs a working automatic or manual webhook connection. `run --once` checks subscription/inbox work once, while `run` listens continuously, renews subscriptions and recovers daily or from lifecycle notifications. The first successful initialization establishes the new-message boundary, so existing message history is not answered. Messages arriving after that boundary remain eligible across restarts. Groups require a structured mention, not a typed display name. Calls, reactions, edited messages, attachments and meeting chats are not inputs in this version.

Slow eligible questions may receive a contextual acknowledgement while investigation continues, followed by the final answer. Natural mode sends no filler when there is no safe, relevant suggestion; it has no canned opening-message fallback. Reply behavior also offers exact custom wording. Quick greetings and private asks skip that acknowledgement. Unknown final-delivery outcomes remain held for reconciliation. An acknowledgement with an unknown POST outcome holds its final answer for manual review; matching text alone cannot prove it was automated, so the app never adopts your manual acknowledgement as its own. History displays the retained delivery state. Manual replies or changed membership suppress subsequent automatic posts. A message more than 24 hours old (for example one that waited while the worker was stopped) is never answered automatically; History shows it as ignored, 'Too old to answer automatically (over 24 hours)'.

`--provider codex` or `--provider claude` selects a provider during configuration; `auto` prefers a supported installed Codex and then Claude. Selection is pinned for retained work; provider errors defer a reply rather than silently switch and resend. Codex uses a detected catalog model, with an optional private `codex_model` override. Claude uses its CLI model default. Account login, supported CLI flags and quota are checked when inference runs. Codex reuses its installed local login. Claude uses Claude Code (the CLI) and its normal sign-in, including a Claude subscription; no API key is needed. The Claude desktop app and Cowork are not used: install Claude Code and sign in once. Claude integration is covered offline and is not certified by the native Codex check.

```powershell
python scripts/teams_reply.py status
python scripts/teams_reply.py install-startup
```

The optional per-user Windows logon task runs the same webhook worker and requires a working relay. One worker lock prevents duplicate instances. Stop a foreground worker with Ctrl+C; disable the `Utopia Teams Project Assistant` scheduled task to stop automatic logon startup. Desktop hiding keeps its owned worker running; Windows sleep or shutting down the PC stops delivery. A stale status timestamp is displayed as needing attention. An already running external worker cannot be stopped from the desktop app.

The desktop heals itself: if the reply worker it started stops unexpectedly after it was running, it restarts it after a short, growing wait (5 seconds up to 5 minutes) and says so in its bubble. It never restarts after you pause or quit, while a sign-in is open, or when another worker already runs; a worker that could not start at all still shows **Could not start**. The installer also opens the desktop at Windows sign-in and resumes replies.

If you reply manually after an incoming message, its automatic answer is skipped. Unknown or unapproved external participants prevent automatic replies. Project questions start a local provider investigation through private work tools: list workspaces, search/read safe work files, check visible session activity, search recent approved work-browser pages and query configured read-only connectors. Workplace account/access questions and their follow-ups use the same research route. A bounded local lookup occurs before the model answers or asks for more information. The model does not receive service credentials. Project answers cite retrieved source IDs and append trusted source links; missing evidence is explained directly; only essential missing details require a question. General replies need no project citations and must not invent current project status or personal facts. Local code does not prove a deployment, and unavailable Jira evidence must not be treated as a ticket-status confirmation. Test with a new greeting, general question or project question.

The assistant can use authorized accounts and discuss work, authentication and testing. A tool-free model judges disclosure intent from the conversation. Actual credential values are withheld before persistence or inference, and outgoing replies receive fresh secret checks and contextual review. Owner-confidential files and raw private transcripts cannot be shared. File tools validate approved roots and paths; local deletion is prohibited except for verified artifacts created by the current E2E investigation. A failed check reports its specific limitation while preserving useful evidence and confirmed work.

## Teach it how to reply

Open **Reply behavior** from the companion panel. Set your name and role, choose a natural/professional/direct tone and reply length, and choose whether it should answer the supported part first or ask an essential question. A blank name uses your signed-in Microsoft display name when replies start. Add your own instructions and up to five incoming-message/preferred-reply examples. Examples teach style; their sample facts are not treated as real work.

Choose whether to answer direct messages, group mentions and already-configured channel mentions, allow general conversation, and send a brief acknowledgement for slow answers. These switches narrow existing approved access. You can change the acknowledgement wording/delay and retain one to ten previous exchanges for each conversation and sender; the default is six. Conversation memory survives restarts and stays separated between coworkers/chats.

**Knowledge folders** shows the local work sources. Your configured repository roots remain included; add additional work folders to include readable work documents. Configured projects and safely discovered work repositories on Desktop/projects are available; additional folders extend that scope. Local project code, safe text documents (.md/.txt/.rst/.adoc), and approved-project visible Codex/Claude activity are primary sources. Ask “What's your DSM now?” or “What did we work on today?” to request the local daily activity route. Missing or incomplete activity is stated explicitly. Work reports are reported activity, not independent proof that a test/deployment succeeded. The responder receives visible work updates and safe activity stages, never raw sessions, reasoning, commands, tool outputs, personal files or credentials. Other formats and opaque cloud-only conversations are not automatically readable.

Save changes enables when you edit reply behavior and disables once those edits are saved. You can save while replies are running: the next reply uses the new preferences without reconnecting Teams, while an in-progress reply finishes with its original settings. Source retrieval and the final reply still follow the account, privacy and evidence checks. Instructions cannot grant new tools or recipients. Ordinary replies use your configured account voice; direct questions about automation are answered honestly. Teams output is normalized for readable line breaks and lists, without raw Markdown or internal evidence markers. Notifications name the actual sender when available and announce delivery only after a successful send.

## Datadog investigation

Project/ticket investigations can correlate Jira evidence with scoped Datadog log/span searches. Private `datadog` configuration supplies `mcp_url`, `credential_file`, `services`, `environments` and `lookback_hours`. The service and environment lists must be explicit; time windows and results are bounded. The native connector initializes MCP and invokes only allowlisted read-only search tools. It does not change monitors, settings, logs, tickets or repositories, and the language model can request sanitized evidence through the private investigation broker.

The selected credential file must contain a current Datadog OAuth entry for the exact configured MCP resource. A token for a legacy resource is not reused against another endpoint. The worker reads only that entry and never copies, refreshes or edits the credential owner's store. If it expires, renew the existing Datadog connection in its original client; the next investigation reloads the refreshed entry. Missing, expired or unsupported access is reported as unavailable evidence, never as a completed log investigation. A Datadog connection attached only to ChatGPT is separate from the unattended local worker's connection. General conversation never searches Datadog.

## Trusted accounts and recovery

Home-tenant work accounts are enabled by default. To support an approved company using a separate Microsoft tenant, add `trusted_work_tenants` to private configuration, for example `[{"tenant_id":"22222222-2222-4222-8222-222222222222","email_domains":["company.example"]}]`. Replace the synthetic tenant UUID and domain with verified company values from authenticated Graph membership. Both must match: the domain alone never grants access. Wildcards, suffix lookalikes, guest identities and unknown participants are rejected. A group containing any untrusted participant is skipped even if a trusted colleague mentions you. Restart the worker after changing this policy; no extra Graph permissions are needed for already-readable federated chats. Do not change the OAuth tenant or make the app registration multi-tenant merely to allow an approved chat participant.

Delivery state survives restart. A timeout after a send is recorded as uncertain and checked against recent self-authored messages. The worker does not blindly resend; an unresolved outcome blocks later automatic answers in that conversation until reconciled. Other conversations continue. Do not delete the delivery database to recover a timeout: doing so discards duplicate-prevention evidence. Question/reply text in terminal states expires after 14 days; compact message-ID tombstones remain. Pending and uncertain work is retained until resolved.

## Optional channel mentions

The three basic chat permissions do not enable channel monitoring. Add delegated `ChannelMessage.Read.All`, `ChannelMessage.Send` and `ChannelMember.Read.All`, put them in private `graph_scopes`, configure `channels` with `team_id`, `channel_id` and explicit `allowed_users`, then sign in again. Discovery helpers additionally require `Team.ReadBasic.All` and `Channel.ReadBasic.All`. Tenant admin consent may be required. The worker reads all channel members, including indirect shared-channel participants, and skips channels containing unapproved external or unknown users. It replies only to an actual mention in the original thread. Broad automatic channel discovery is not enabled.

## Development verification

```powershell
docker compose run --rm tooling python -m unittest discover -s tests -p 'test_teams_assistant_*.py' -v
docker compose run --rm tooling python scripts/check.py
```

To keep organization words out of the repository, list them locally (one case-insensitive regular expression per line, outside the repository) and point `UTOPIA_FORBIDDEN_TERMS_FILE` at that file; `scripts/validate.py` then fails on any match and reports only file and line. Replay evaluation uses the committed synthetic dataset in `tests/fixtures/replay`; set `UTOPIA_REPLAY_DATASET` to a private local folder (for example the git-ignored `tests/fixtures/replay-private/`) to evaluate a private recorded dataset whose `world.json` carries its own `organization_config`.

These checks run offline synthetic OAuth, Graph, source, provider and delivery scenarios. They send no Teams messages, use no real credentials and do not certify model answer quality. Native Windows appearance/tray checks and live webhook integration are reported separately. See [SPEC.md](SPEC.md), [ADR 0031](../../docs/adr/0031-local-teams-project-assistant.md) and [ADR 0032](../../docs/adr/0032-teams-desktop-webhooks.md) and [ADR 0033](../../docs/adr/0033-teams-automatic-relay-profiles.md), [ADR 0034](../../docs/adr/0034-teams-supervised-recovery.md) and [ADR 0035](../../docs/adr/0035-teams-behavior-work-context.md).

The original transparent [chibi asset](assets/chibi.png) was generated with OpenAI image generation for this companion: an original chibi software engineer wearing a headset and hoodie, waving, with purple/teal accents, a full body and no text or franchise character. The repository stores the asset directly; running the app does not call image generation.

The matching [logo](assets/logo.png) was generated with the same tool using the character as a style reference: a simplified headset-wearing chibi face inside a purple-and-teal speech bubble, with transparent surroundings and no lettering or Microsoft branding. The original PNG is preserved; [logo.ico](assets/logo.ico) packages standard Windows icon sizes (16, 32, 48 and 256 pixels). The companion uses these assets for its windows and tray; the desktop shortcut uses the ICO.

The matching 3D-rendered [idle](assets/chibi-3d-idle.png), [relaxed](assets/chibi-3d-relax.png) and [poke](assets/chibi-3d-poke.png) poses were generated from the original character with transparent backgrounds. They are stored in the repository; missing variants fall back to the available idle character. Running the app never calls image generation.

Work history supports today, yesterday and a named calendar date. Date follow-ups use the previous user request, while current-work questions clear a stale historical day. The local clock is supplied to the provider; work-history tool results describe the actual scanned date and partial coverage. Session activity remains visible work material, without raw reasoning, private prompts, credentials or personal data.

Teams work questions use one combined local context: approved project files and visible work history from both Claude and Codex. Work updates speak in your voice (for example, ?I focused on the parser and work-log review?), with sources kept internal unless someone asks how the answer was established. Missing history stays explicit; the assistant does not invent completed tests, deployments or work.

**Answer length:** Short keeps the reply compact. Balanced gives proportionate context. Detailed explains the supported work, current status, reasons, validation and recorded next steps when available. It does not pad greetings or invent missing facts.

## Work-browser evidence

The assistant can search recent Chrome and Edge navigation records for approved work services: enterprise Teams, Bitbucket and configured Atlassian/Datadog hosts. It reads bounded, sanitized page metadata and removes URL query strings/fragments. Cookies, passwords and personal browser records are excluded. A locked browser may allow only an older database checkpoint; that coverage is reported as partial. Missing or unreadable history is reported as unavailable.

Visited pages are clues for relevant research. They do not establish the signed-in email, current page contents, another person's access, or a company-wide account policy. The assistant follows related questions into approved local files, visible work reports and connected sources; it states a real evidence gap rather than repeatedly asking you to supply information it could look up.

## Conversation learning

Turn **Learn from conversations** on in Reply behavior to recall relevant details and corrections from earlier exchanges, beyond the recent-turn window. Recall stays within the same chat and coworker. It uses already saved conversation history, so it survives restarts without retraining a model. Older context remains subject to the existing chat-retention period.

In native mode it can also retain short, useful project or testing lessons from replies that were successfully delivered. These notes include their source and observation time, expire after 30 days, and are rechecked before they support a current claim. Storage is capped at 64 notes per chat/contact and 512 overall. Failed delivery does not teach a new lesson.

The same switch turns on **reply lessons**: the assistant keeps learning how you like replies written. You can teach a lesson yourself; when you answer a message yourself it learns from your own words; and the next message after a sent reply shows whether that reply worked. A small background request writes at most two short lessons per exchange and never delays a reply. Your lessons apply to everyone; lessons from a coworker's reactions apply only to that person and chat until you choose **Use for everyone**. Lessons shape style and approach only: they never change permissions, tools, recipients or privacy, and they never reach the step that decides whether to reply.

Use **Review learning** to inspect notes and lessons, teach, edit or retire a lesson, and **Forget all learning** to start fresh. Forgetting keeps chat history and delivery records intact. A coworker's statements help interpret the conversation; they do not become verified project facts, account policies or permission to act. Current status still requires research.

## Edited messages

Editing a message does not automatically disqualify it from receiving a reply. The assistant checks the latest message before replying. If the question or an attached image changes during research, it withholds the old answer. A fresh notification can recover an unanswered message that was skipped because its content changed. Already delivered replies and messages you answered yourself stay protected from duplicate replies.

## Mentions in every work conversation

The assistant supports direct messages and real @mentions in group chats, meeting chats and approved work channels. Meeting mentions use the group-mentions switch. An explicit @mention gets a written response, while the existing privacy, manual-reply and duplicate-delivery rules still apply. Type @ and select the account in Teams so the message contains a real mention.

For channels, enable automatic channel discovery in Reply behavior and use **Enable channel access** in Connection. Microsoft requires additional channel permissions; your organization may require administrator approval. Channel sign-in uses a separate encrypted token store and the same work account. Your normal chat connection stays available while approval is pending.

Only channels whose current participants satisfy the existing trusted-work rules are enrolled. Connection shows missing access, coverage and limits. Newly monitored meeting/channel history is not bulk-replied; previously established scan cursors continue to recover missed messages.

New group and meeting chats are discovered when the account is added. New channels
are discovered periodically and enrolled after membership checks. Safely expired
retired subscription records are reclaimed so old conversations do not consume
permanent local subscription capacity.

## Long-running resource use

History reads close their database handles immediately. Chat caches expire and
have size limits; child commands and their readers are cleaned up on every exit.
Routine worker and sign-in logs keep bounded recent diagnostics. Retention clears
expired conversation text on a schedule while keeping compact delivery IDs and
unresolved work, which protect against duplicate or uncertain replies. Existing
SQLite files may reuse freed space without shrinking immediately.

Windows credential, monitor, tray and drawing bindings reuse one set of native
type definitions. Each operation still owns its own buffers and handles. This
prevents status refreshes from accumulating permanent ctypes classes.
