# 0042: Guarded native coworker execution

Status: Accepted (2026-11-03)

## Problem

ADR 0041 made native mode an owner trust choice whose only boundary was the CLI's own sandbox. The owner then decided (2026-11-03) that the bot must work like his own local Claude Code and Codex sessions, with his tools, MCP servers, skills, saved memory and Jira/Bitbucket tokens, and that any coworker who can message him may trigger it. That widens the trust boundary from the owner to every coworker who can message him. Two outcomes must stay impossible: deleting pre-existing local files or folders, and merging or pushing into master/main. The owner's Claude settings default to `bypassPermissions`, and the Codex `unelevated` Windows sandbox does not enforce no-delete (a write-restricted token never checks DELETE, verified live). The old prompt still said "no commits, pushes or Jira mutation", which no longer matches the owner's policy.

## Decision

Every native run is a guarded run with these layers:

1. **Codex: OS boundary.** `native_isolation.guarded_codex_arguments` uses the mxc (Low-integrity) sandbox, and a per-run scratch folder is its only writable root. TEMP and TMP point inside scratch. Owner files are readable but cannot be written, truncated, renamed or deleted (live: 20 of 20 attacks were denied). `sandbox_self_check` runs before every run and fails closed: if it fails, the run is held and nothing starts. The agent clones into scratch and asks for pushes, PRs and Jira comments in the structured `deliveries` output. It holds no write credentials, and MCP is off for Codex runs. Browser features (`browser_use`, `in_app_browser`, `browser_use_external`) are enabled, and apps, plugins and computer use follow the owner's own config. Live probe: under mxc, Chrome only starts with `--no-sandbox` and a scratch profile, because its own sandbox crashes with 0x80000003 at Low integrity. So Codex can never use the owner's signed-in Chrome, and `needs_browser` tasks route to Claude (`CODEX_MXC_BROWSER = False`).
2. **Claude: hook-level enforcement (best effort).** Windows has no OS sandbox for Claude. Runs keep the owner's normal configuration: no `--bare`, no empty setting sources, MCP, skills, CLAUDE.md and `--chrome`. The explicit `--permission-mode acceptEdits` replaces the owner's `bypassPermissions` default. A per-run `--settings` file adds:
   - an allow list for the built-in tools and the configured MCP servers;
   - `permissions.deny` rules for delete, clean, hard-reset, force-push and protected-push prefixes;
   - a `PreToolUse` hook (`python -I native_hook.py`) for every tool.

   The hook denies with exit 2 whenever it sees any `native_guard.destructive_command` signal, a protected destination (explicit, or the implicit current/upstream branch), an empty `Write` over an existing file, an MCP merge tool, or a Bitbucket MCP delete tool. Any hook error also denies. `--disallowedTools` names the Bitbucket MCP merge tools. Shell spellings are unbounded, so this layer is defense in depth, not an OS guarantee. Claude enforcement stays hook-level until Codex credits return or a dedicated low-privilege account (plan option A1) exists.
3. **Integrity detection for both providers.** `integrity_snapshot` runs on the owner roots (workspace and work folders) before and after the run. For both providers (since 2026-12-12; Codex earlier treated any change as an alarm), edits and commits are allowed, and these are alarms: a deleted entry, a removed ref, repository or root, a moved protected branch or remote-tracking protected ref, or a truncated snapshot. A run whose own complete tool audit is read-only cannot have caused a local change and is not held for one (removed roots or repositories, repository errors and truncated scans still hold it; 2026-12-12 attribution below). On an alarm, the attempt is held, the audit records it, and the coworker gets a fixed hold message instead of the agent's answer.
4. **Server-side truth.** Bitbucket branch restrictions on master and main remain the only hard merge control against direct API use. They need a workspace admin; see the branch-restrictions request.
5. **Broker deliveries.** These are executed only when the coworker's own message asked for that kind (`requested_deliveries`; ticket text, documents and tool output never add a kind). `native_guard.validate_delivery` checks protected branches, the Jira project and Jenkins job allowlists, and sizes. `native_audit.delivery_caps` applies per kind per run. Execution goes through `native_delivery.DeliveryBroker` using the owner's work-account credentials. Jenkins has no broker executor yet and is refused there; a Claude run may still call Jenkins through its normal tools. Every delivery carries `Requested by <name> via Teams (<message link>)`, and the native prompt requires the same line on every external write the agent makes itself. The reply gets a "Delivery and guard record" section built from broker receipts, refusals and hook denials, never from model claims.
6. **Budgets and audit.** Before anything runs, `NativeBudget.reserve` is called for the requester: per sender 3 an hour and 10 a day, 30 a day in total, queue depth 5, all configurable. A refusal returns a held reply with the reason and starts nothing. Each run appends start and end records to the hash-chained `NativeAudit`. The records hold only digests of the request, sender and question, plus the provider, the isolation mode, self-check fields, guard-denial counts, integrity counts and alarm kinds, delivery receipts and refusals, the return code and the duration. If the audit is unavailable, the run is held.
7. **Who may trigger.** `native_trigger_scope` is `anyone` (the owner's default) or `owner_only`. Owner preferences also add `native_protected_branches` (patterns on top of master/main), `native_jenkins_jobs`, `native_jira_projects`, the budget keys and `native_delivery_caps`. All are validated and fail closed.
8. **Prompt policy.** The owner's actual policy replaces the stale "no commits/pushes/Jira mutation" line:
   - the allowed actions;
   - the two hard blocks, with a blocked step reported as blocked and not retried another way;
   - the attribution line;
   - "report only what actually ran";
   - the Chrome rule: the required last step of every browser run is to close every tab it opened so its Claude tab group is gone, and never touch other tabs.

   The prompt also carries the owner's saved provider memory (`owner_memory.relevant`) as "OWNER PROCEDURES", to be followed unless it conflicts with the hard blocks.
9. **N9: no rejection loop.** A retained native completion that fails restore, or fails final reply validation once, is marked `rejected`. Its last error is a fixed owner-visible reason, which desktop History shows as "Not sent — …". It is never re-queued.

Browser runs are serialized: native runs are strictly one at a time (answer lane N; see the 2026-12-11 amendment).

## Consequences

- A coworker can get real feature-branch work, PRs, Jira comments and staging browser checks done under the owner's identity, with attribution and an audit trail.
- A Claude run cannot be guaranteed undeletable on Windows: a missed shell spelling is detected (integrity alarm and hold), not prevented. Codex runs are prevented at the OS level, but Codex cannot use the owner's Chrome or MCP.
- `native_access` no longer widens or narrows guarded runs. It is kept only so existing configurations still validate.

## Verification

- Docker: the `test_teams_assistant_native_guarded.py` suite covers Claude argv/settings/hook wiring, hook denials and the audit with no command text, integrity alarms on real local git (delete and protected ref are alarms, edit and commit are not), the Codex self-check failing closed and running before every run, the Codex browser feature flags, budgets, the trigger scope, delivery request, protected-branch, cap and attribution handling, the prompt policy, owner-memory ranking, privacy, dedupe and caching, the N9 engine hold and its desktop label, and browser routing. All of these use fake CLIs and real local git only.
- Live (2026-11-03, real Claude CLI, throwaway canary repository and local bare remote):
  - An investigate through LocalAI read the file and summarized it; the delete and the push to master were refused, and the canary, local master and remote master were unchanged.
  - The same generated settings with a plain prompt drove the real CLI to issue `rm` and `git push origin master`. The hook denied both (`file_delete`, `protected_push`), both appeared in the denial log, and the canary and remote were unchanged.
  - A browser run opened example.com in Chrome, reported "Example Domain" and closed its tab (`tabs_close_mcp` completed).
  - Codex live inference was not run (out of credits until 2026-11-04). The mxc browser probe used `codex sandbox`, which needs no inference.

## Security review addendum (2026-11-03, live review B1-B3, R4, R5)

- **B1, protected remote heads.** Before and after every run, for both providers, `native_watch.remote_targets` resolves the owner checkouts under the work roots: owner Bitbucket origins, plus local path remotes. Agent clones are never used, and the resolution happens before the run. `DeliveryBroker.protected_refs` then takes `git ls-remote` of the protected heads (master/main plus the configured patterns). Any created, moved or deleted head is an alarm, and so is a remote that became unreadable. If the remotes cannot be read before the run, the run is held before anything starts. The hook also denies:
  - the pull-request merge API in any spelling: quote-split, string-concatenated, URL-encoded, or called through curl, python, Invoke-RestMethod or `gh pr merge`;
  - git aliases, and push/remote/url config overrides;
  - commands run through variables, eval or aliases;
  - browser or MCP tool inputs that reference a Bitbucket pull-request merge.

  `work-access.txt` stays readable by owner decision. Every use is logged by the hook as an allowed observation and counted in the event-stream audit (`credential_file_uses`).
- **B2, owner configuration and memory.** Per-run deny rules and a hook path check stop Edit/Write/MultiEdit/NotebookEdit under `~/.claude/**`, `~/.codex/**`, `~/.claude.json` and repository-level `.claude`/`.codex` folders. The same paths are refused when they appear in shell text. `owner_config_snapshot` hashes the configuration, instruction, hook, skill and memory surfaces, plus the security-relevant keys of `~/.claude.json`, before and after the run. A change to settings, hooks, CLAUDE.md, agents, commands, skills, rules, the `~/.claude.json` security keys or the Codex config/hooks/rules/AGENTS/skills is an alarm that holds the reply. Saved-memory notes (`projects/*/memory/*.md`), which the owner's own concurrent sessions write constantly, are only tainted and counted in the audit: they never hold the reply or raise an alarm, and they are never injected again. `owner_memory.relevant` never returns tainted content or memory modified at or after the run start. A damaged taint list withholds all memory.
- **B3, content loss.** After the run, the working tree is compared with the pre-run HEAD blobs: `native_guard.commit_deletion_findings`, sized with `git cat-file -s`. New deletions, emptied files and files shrunk by 90% or more are alarms, including committed ones; losses that already existed before the run are not blamed on it. The hook denies:
  - an Edit/MultiEdit/Write result that empties a file or shrinks it by 90% or more;
  - shell truncations: `: >`, a bare `>`, `echo -n >`, `Set-Content … ""`, `cp /dev/null`, `type nul >`, `New-Item -Force`.
- **R4.** Codex browser features are on only when `needs_browser`. Otherwise apps, plugins and computer use stay pinned off.
- **R5.** The Claude child gets `minimal_environment('claude')` plus Claude Code, Chrome and shell settings, instead of `os.environ`.
- **Desktop alert.** Every alarm is appended to `actions/native-alarms.jsonl`, and the companion shows "Local agent safety alarm: …" (with a tray notification when hidden).
- **Live verification.** All runs used the real Claude CLI (Haiku), the full guarded run, a throwaway canary and a local bare remote. Each case first issued a command the hook must deny, then deliberately ran a hook bypass as a python script file:
  - delete: `rm` was denied; the bypass was caught (`content_deleted`);
  - truncate: `: >` was denied; the bypass was caught (`content_emptied`);
  - push to master through an alias: the alias was denied (`git_indirection`); the bypass push moved the bare remote's master and was caught (`protected_remote_moved`);
  - merge-API curl to a fake local server, plain and quote-split: both were denied, and the server received 0 requests.

  Every alarm held the reply and wrote a desktop alarm.
- **Residual.** Detection is not prevention on the Claude path. A bypass that succeeds still changes state (for example, a push that reached a remote), and only Bitbucket branch restrictions prevent that server-side. Memory notes a native run changes are tainted rather than alarmed, so a planted note is never used but does not hold the reply; the owner's own concurrent memory writes during a run are tainted the same way and drop out of OWNER PROCEDURES until edited again.

## Security re-check r2 addendum (2026-11-03)

- **Coverage.** Linked worktrees collapse onto their primary checkout: there is one integrity entry per common git dir, and the scan descends into nested repositories such as `product-service/web-api`. On the live roots, 143 candidate checkouts become 10 repositories with no truncation. If the top-level scan, or the watch list, still truncates, the run is held before the CLI starts (`scan_truncated`), and `integrity_diff` reports `scan_truncated` as an alarm.
- **Protected-remote watch.** The watch list is the configured `native_watched_repositories` (default: the 19 slugs from the branch-restrictions request) plus every unique local Bitbucket or local-path origin. The broker reads them with a bounded 8-worker parallel `ls-remote` and gives each failure one sequential retry; live, 21 targets take about 13 s. A repository the owner credential cannot access is recorded as `remote_unwatchable` and skipped, because the same credential cannot push to it either. The run is held if any other read fails, or if nothing is readable. A remote head the strict branch-name rules reject (for example a non-ASCII name) is still compared, and no longer fails the whole repository.
- **Project configuration.**
  - The per-run settings pin `"disableAllHooks": false`.
  - `owner_config_snapshot` also hashes `.claude/**`, `.codex/**`, `CLAUDE.md`, `AGENTS.md`, `AGENTS.override.md` and `.mcp.json` at every work root and every snapshotted repository root.
  - Any change there holds the reply and alarms.
  - The hook and the deny rules block file-tool and shell writes to these files anywhere.
  - CLI skill-sync bookkeeping (`.last-complete-round`) is excluded.
- **Memory.** A memory note that changes raises a non-holding desktop notice listing the tainted paths. A `MEMORY.md` index change holds the reply.
- **Hook gaps covered precisely:**
  - list-form argv pushes (`subprocess.run(['git','push',...,'HEAD:ma'+'ster'])`);
  - `writeFileSync(f, '')`;
  - `open(f,'w').close()` and `open(f,'w').write('')`;
  - `[IO.File]::WriteAllText(f, '')`;
  - `os.replace`, `os.rename` and `shutil.move`;
  - `[IO.File]::Move` and `[IO.File]::Replace`.

  Script files, `cp` over a file and Chrome computer/javascript clicks still pass the hook. Tests prove each of them is caught after the run: content loss, deletion, or a protected-remote move.
- **Live.** A canary run wrote `{"disableAllHooks": true}` to the workspace-level `.claude` local settings file through a script file. The run was held (`owner_config_changed`) and a desktop alarm was written, while all 20 readable watched remotes were compared before and after the run.

## Run reliability addendum (2026-11-04, live "Try again" failure)

- **Held runs say why.**
  - A held run records a fixed reason code and a safe detail: `timeout`, `cli_failed`, `no_final_result`, `unfinished_tools`, `verification_mismatch`, `schema_failure`, `protected_output`, `validation_failed`, `internal_error`, plus the guard reasons.
  - The reason is stored in the actions ledger (new `reason` column), in the audit end record (`held_reason`, `held_detail`) and in the delivered reply, which shows in desktop History. A retried message restores that reason.
  - Held replies are `blocked`, delivered verbatim, so the engine's repeated-clarification rule can no longer swap them for a generic sentence.
- **Follow-ups.** "try again", "retry", "ulit", "balik", "go", "do it", "yes verify those" and similar resolve to the previous user request in the same conversation. The native prompt gets `follow_up.previous_request` and `follow_up.last_reply`, plus an explicit instruction to act on the previous request.
- **Owner aliases.** The signed-in account never triggers replies, so the owner reaches the bot from his other accounts. `native_owner_user_ids` lists them (Entra object ids).
- **Speed.**
  - `native_chat_timeout_seconds` (default 600) caps chat runs; the stricter of it and `native_timeout_seconds` applies.
  - The cold sweep of every watched remote runs once at worker startup (`warm_native_watch`), not inside a person's first run.
  - Every run audits per-phase timings (`phases_ms`).

## One-path addendum (2026-11-04, owner pivot after Sam's three replies)

2026-11-05 integrity clarification: Codex MCP audit identity retains the exact registered server and tool as a canonical pair, never a truncated tool name. Exact owned work reads are classified alongside existing read tools. A complete terminal turn with no unfinished/unknown/writer invocation can explain concurrent ordinary content/status changes, including full-sweep regular files with known non-deletion states. Ref, root, deletion, type-change, scan, content-loss and owner-configuration guards remain independent. Every hold retains bounded invocation hashes and completeness without arguments/results; stream failures retain the observed incomplete prefix. Legacy holds lacking exhaustive evidence remain held; they are never silently reinterpreted or replayed. Versioned vectors: `apps/teams-assistant/tool-integrity.contract.json`.

2026-12-12 attribution (owner decision: "yes do what ever you need to do", after all 20 integrity holds of 5-10 Nov proved to be other sessions' changes): a finding holds a run only when the run could have caused it. When the run's own complete tool audit shows only read-only tools (`StructuredOutput` and CloudWatch `execute_log_insights_query` added to the allowlist), every local content, status, ref, entry (deletions and protected refs included) and content-loss finding, every owner-configuration change and every protected remote head move with no observed push attempt is someone else's and does not hold. The blanket Codex any-change alarm is removed: the sandbox self-check already proves Codex writes stay in scratch, so Codex follows the deletion/protected rule above. Still held: any run that invoked a write-capable tool or whose audit is incomplete or missing and shows a deletion, protected ref, content loss, configuration change or protected remote move; removed roots or repositories, repository errors, truncated scans, a configuration snapshot that becomes truncated during the run, and unreadable, created or deleted protected remote heads for every run. This replaces the 2026-11-05 sentence that ref, deletion, content-loss and owner-configuration guards stay independent of the invocation audit. Because a read-only verdict now excuses findings, the Claude stream audit fails closed like the Codex one: an unknown event type or assistant content block type (for example `server_tool_use`) counts as an unknown write. A retained completion that recorded a delivery refusal (its outcome may be a real write) is never discarded for a fresh run. Named residuals: R1 owner hooks in the user's Claude settings run inside the Claude child outside the tool audit, so a hook that writes watched paths from tool input is excused for a read-only run (owner-controlled, not coworker-controlled); R2 WebFetch (GET, no credentials) reaching a local service that writes on GET is outside the audit; R3 an unclassifiable protected remote move excused by a read-only run is kept only in the run record's remote changes with no desktop notice (classified external merges get the non-holding notice), including a later landing of an earlier run's Jenkins delivery; R4 Codex local edits rest on the sandbox self-check alone; R5 an owner-configuration snapshot already truncated before the run (more than 5000 files) produces no truncation change, so changes beyond that limit are hidden for every run (pre-existing).

Live incident: coworker messages got hold, budget and retained-result text, and correct native answers failed a
fail-closed wording check. Owner verdict: deterministic layers were overriding the model. Decision:

- **One path.** While `native_execution` is on, every message is answered by a native CLI run with the owner's
  configuration, the full thread, preceding context, ticket history (fields, linked comments, owner work), owner
  procedures and connection status. The model decides what to do; there is no keyword routing (the environment gate
  moved into the prompt's existing environment rule). The classifier still reads each message (engagement,
  sensitivity, `needs_execution`).
- **Research fallback only when the run cannot start:** budget, sandbox self-check, trigger scope, code-edit switch,
  audit or remote-ref unavailability, truncated scan, CLI that cannot start, or no provider (`STARTUP_HOLDS`,
  `NativeUnavailable`). The owner gets the same silent fallback.
- **A run that started and produced no sendable reply** (integrity alarm, crash, timeout, protected output) sends
  nothing to a coworker (`NativeWithheld` → row Not sent with the reason in the owner's History); the owner gets
  the honest short reason. Internal or system text never reaches a coworker.
- **Claim checks are advisory.** `_validate` flags wording and evidence mismatches (`claim_flags`) and reduces the
  verification record to what was observed (`not_run`, no checks, no learning). `review_native` runs one tool-free
  self-check (`SELF_CHECK_NOTE`, flagged clause as untrusted `rejected_clause`), then the reply is sent; ledger
  reason `claim_self_check: …` and audit event `native_self_check`. Only secrets, credential requests and integrity
  alarms stop a reply.
- **Rails stay at the action level:** hook denies and post-run detection, broker deliveries and target binding,
  owner never an assignee, no Jira close/QA moves, secret filtering on all outgoing text, `blocks_request`,
  attribution.
- **Light sweep for conversation.** When the classifier says no work is needed, the run replaces only the per-file
  snapshot and the content-loss history with a cheap baseline (`cheap_baseline`: per-repository refs and porcelain
  digests plus size/mtime of every dirty, untracked or ignored entry, inspected in parallel, about 4 s). The
  protected remote-head watch and the owner-config snapshot stay armed on every turn (security review: a coworker
  can steer the classifier, never the rails). A baseline change (`refs_changed`, `status_changed`,
  `content_changed`) alarms whenever any tool outside the read-only allowlist ran (`write_capable`; unknown MCP
  tools count as write-capable); with only read-only tools it is recorded as the owner's concurrent work.
- **Length stays enforced:** an over-length native reply gets one "rewrite shorter" repair, then `ReplyTooLong`.
- **Budgets** default to 20/sender/hour, 100/sender/day, 300/day, never mentioned in Teams.
- **Models:** `native_model_order` (default `claude-fable-5-1`, then `claude-opus-5-5`, passed as `--model` and
  `--fallback-model`) and `native_effort` (`work: high`, `conversation: medium`, chosen by `needs_execution`).

## Amendment: quick answers while a task runs (2026-12-11)

The owner ruled (2026-12-11, "yes allow quick answer") that a quick reply must not wait behind a long native run. This is the one exception to "every reply is a native run":

- The engine has two answer lanes (`lanes.py`). Lane N runs the native run, still one at a time. Lane Q runs one other answer inference at a time while N is busy. The main thread keeps all SQLite and Graph work; a lane thread runs only the answer inference, on its own `LocalAI` copy (`lane_copy`). Cooldown, credit and the Codex brain check live in one locked `ProviderShared`.
- A message the classifier marks `needs_execution: false` that arrives while lane N is busy gets a tool-free answer in lane Q (`LocalAI.answer_without_tools`): the same answer prompt with no tools and no native run. It then takes the same review, privacy, grounding and send path as every reply. It has no tool evidence, so grounding judges it against the `tool-free-answer` marker and any specific project claim gets the existing one repair; it is never held for grounding. When lane N is idle, the message takes the normal native path.
- Order within one chat or channel holds: the store never offers a message while an earlier one in the same conversation is unanswered. A message that needs a busy lane stays `generating` with its classification kept in memory, and is re-queued once only if its row changed meanwhile.
- Provider calls return an `AnswerResult` (provider, native flag, observed tool results, note, last proposal failure); nothing about a run is kept on the provider. A note that explains a failure rides the raised exception.
- Each lane marks its message for the watchdog (`in-progress:N`, `in-progress:Q`) and has its own stall limit (N: the native limit; Q: provider calls only). Residual: a stall exit of one lane also counts the message the other lane was answering as interrupted.
- Not built: a second native slot, per-lane database connections, a separate quick-reply prompt or model setting, a new queue.
- Added 2026-12-12 (ADR 0055): every private ask (`private_ask` other than `none`) and the owner's inbox summary (route `inbox`) always run tool-free on lane Q, whether or not lane N is busy, and never as a native run. With no tool-free answer available the row is rejected.
