# 0035: Owner-taught Teams behavior and local work context

Status: Accepted direction for local implementation. Decision date: 2026-10-29.

The user reports repetitive clarifying questions for DSM updates, weak conversational continuity, assistant-style identity, raw Markdown in Teams and anonymous notifications. They explicitly want local-machine work knowledge, configurable how/when/where to reply, and examples teaching their voice. Existing personal-data/credential exclusions and the single live app requirement remain.

Normalize private owner preferences through one versioned behavior contract. Separate owner voice/examples from untrusted incoming messages and factual evidence. Scope controls narrow already approved conversations. Persist bounded same-sender/same-conversation memory and display-only sender metadata with an additive upgrade. Authenticate the account independently of its display name. Keep unknown-send holds and exact canonical text reconciliation.

Make DSM a deterministic project-work route. Read bounded current-day assistant reports tied to approved local workspaces, plus safe work documents under configured folders. Exclude raw prompts, analysis, tool outputs, personal material and credentials. Label reported activity and incomplete evidence honestly. Keep model tools disabled; incoming chat cannot choose file paths or authorize more access. Jira/Datadog remain optional factual sources.

Canonicalize reply presentation before retention/send, then escape the canonical text for Teams HTML. This preserves line breaks and readable lists without trusting model HTML, and lets readback reconciliation compare the same plain text. UI preferences save under the existing stopped-worker lock and apply on restart.

Giving coworkers unrestricted CLI tools would expose unrelated machine context and execution. Sending raw session transcripts would mix personal data, instructions and stale claims into replies. Prompt-only memory and behavior changes would not enforce isolation, recipient scope or durable continuity. These alternatives are rejected.

Consequences: local source projection needs strict file/time/content bounds and explicit availability, and local reports cannot prove all work is complete. Owner preferences are steering, not a trained/fine-tuned model. Offline regression/privacy/upgrade/format-readback checks and independent frozen correctness/QA/security reviews precede the single-instance Windows handoff. Contracts: [SPEC v11](../../apps/teams-assistant/SPEC.md), [behavior vectors](../../apps/teams-assistant/behavior.contract.json).
