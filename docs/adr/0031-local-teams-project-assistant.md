# 0031: Local project assistant for Teams conversations

Status: Accepted direction
Decision date: 2026-10-29
Recorded date: 2026-10-29
Owner: Workstation owner
Supersedes: None
Superseded by: None

## Context

The user requests automatic replies through their Teams work account, grounded in local Bitbucket checkouts, Jira and Confluence. Replies should sound natural, use senior engineering judgment, and match light jokes in an established project conversation. The existing office service remains a single instance; a second web application is unnecessary. Incoming chat and retrieved documents are untrusted inputs to local AI.

## Decision

Use a separate standard-library worker, not a second web server. Read DMs and explicit group-chat mentions through Microsoft Graph delegated permissions. Configured channel mentions require extra scopes and complete trusted-work membership verification. Answer only in the originating conversation or thread.

On 2026-10-29 the user explicitly extended replies to a second company work tenant. Optional private rules pair a verified tenant UUID with exact work email domains; both must match Graph membership. Home-only remains the default, every participant is checked, and unapproved tenants and guests stay blocked. This extends approved recipients without changing the OAuth home tenant, scopes, source permissions or same-conversation routing. Real company identifiers remain outside Git.

The user subsequently clarified that conversation includes greetings, general questions and casual jokes, while personal files/data and credentials remain private. Route general conversation without project retrieval, require sources for project-specific factual claims, and return a clear fixed refusal for blocked private requests rather than silently ignoring them (superseded 2026-12-12 by ADR 0055: no fixed refusal; replies come only from work sources and say plainly when those hold no answer). Recognized sensitive request content is withheld from stored conversation text. This does not expand filesystem or model tool access.

Read-only Datadog investigation is also approved. A native MCP client may initialize, inspect search schemas and invoke only log/span search tools with explicit service/environment/time limits. It reads the exact matching OAuth entry from a private credential-owner store, with no Claude process, refresh or credential-store mutation. Missing/expired access is visible as unavailable investigation evidence and must not be represented as a successful search. General conversation never invokes these work sources.

Keep app configuration and delivery history in a private per-user directory outside Git. Use tenant-specific PKCE sign-in, Windows DPAPI token encryption, serialized refresh and a worker lock. Start with a new-message boundary; retain durable message IDs and reconcile uncertain sends instead of retrying a potentially successful POST.

Retrieve bounded tracked source snippets from approved local repositories and GET-only Jira/Confluence evidence. No Git fetch, issue updates or document writes. Preserve source origin, revision and availability. Give local Codex or user-selected Claude only sanitized context in an empty temporary directory, with provider tools, inherited instructions and connectors disabled. Codex uses a custom model catalog with disabled shell/patch/search and direct tool mode plus restrictive feature settings. Unsupported metadata or tool-bearing output fails closed. Implementation and verification use native Codex agents; supporting a Claude adapter is a product capability, not permission to execute Claude for engineering.

## Alternatives considered

- A Teams bot identity: appropriate for explicit bot conversations, but does not satisfy responding through the user's existing work-account conversations.
- A cloud AI relay: adds another service, separate credentials and transmission of project context; reuse existing local provider authentication instead.
- A full coding agent with project tools: remote chat inputs would gain a broader local execution surface. Supply read-only context to tool-free inference.
- In-memory deduplication: loses send outcomes across restart and can repeat messages after ambiguous network failures.

## Consequences

The worker requires the workstation to stay awake, Teams consent, working provider authentication and valid source credentials. Model subscription limits and source authorization still apply. Polling adds up to one interval of intake latency plus retrieval and model inference. Search is bounded and cannot establish that every relevant project fact was found. Working-tree evidence is explicitly distinguished from remote merge or deployment proof. Short history is separated by conversation and sender and expires after 14 days; compact delivery tombstones persist.

Native Codex tool-inventory capture against a local synthetic endpoint was blocked before HTTP on this workstation; prevention semantics were checked against official configuration/protocol source, and offline tests inspect arguments and reject tool events. This is not a live provider-quality or end-to-end Teams certification. Native live verification and account sign-in are separate operational checks.

## Verification and review

See [the executable contract](../../apps/teams-assistant/SPEC.md), [operations guide](../../apps/teams-assistant/README.md), `scripts/teams_assistant/`, and `tests/test_teams_assistant_*.py`. Docker tests use synthetic data without account credentials, model calls or real messages. Independent correctness, QA and security results remain external task evidence, not claims made by this decision record.

## Revisit when

Revisit for shared-host operation, organization-wide distribution, application rather than delegated permissions, authorized project mutations, or provider CLI changes affecting tool isolation. Use an explicit bot identity if team members prefer that interaction model.
