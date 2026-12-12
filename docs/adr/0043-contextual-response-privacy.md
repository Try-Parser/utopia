# 0043: Contextual response privacy for guarded local CLI execution

Status: Accepted (2026-11-05, user clarification in the ongoing Teams Assistant task)

## Problem

An interim stabilization change stopped all production Claude jobs while waiting for an absolute OS-enforced credential-read boundary. This conflated two distinct requirements: protecting outgoing responses and preventing every possible local credential read. The user clarified that either local model should understand the conversation and filter protected material from its response. A separate Windows account or virtual machine is not a prerequisite for that behavior.

Prepared drafts and progress messages also bypassed the generation-time output check, while the known-secret registry did not notice rotation. These were reachable disclosure gaps independent of the execution-account choice.

## Decision

Retain the guarded local execution architecture in ADR 0042. Restore Claude's guarded production adapter while preserving credential-path denies, hooks, no-delete/protected-branch controls, membership/source checks, audit, budgets and action deduplication. These controls are defense in depth; they do not establish absolute same-account read isolation.

The native brain must review its final draft in conversation context and avoid private or confidential disclosures, including fragments, encodings and extraction disguised as ordinary work. A separate tool-free contextual disclosure judgment screens final drafts, including those retained by older builds. Its strict boolean verdict can allow the exact text, replace it with the fixed safe refusal (superseded 2026-12-12 by ADR 0055: no fixed refusal is sent; a credential value rejects the row and a veto holds the draft), or hold it unsent when review is unavailable. It cannot run tools or repeat native actions. Cache a successful judgment only by a policy-versioned digest of the exact question, reply and available conversation context.

Immediately before final and progress Graph text POSTs, refresh changed trusted secret sources and repeat the deterministic token/configuration/known-value check. Retain earlier known values in a bounded process-local registry for queued drafts. Compare bounded HTML, URL, Unicode, base64, hex and invisible-separator forms without rewriting safe text. A failed registry refresh holds the final reply and cancels optional progress. Protected unsent progress is scrubbed. An uncertain prior POST keeps its original evidence for reconciliation; privacy review cannot authorize resending it.

Do not enable Codex merely by flipping a flag: its trusted work-tool capability must be established alongside its existing sandbox checks. Live replay still requires enforceable interception of native side effects and remains unavailable until that boundary exists. Restoring ordinary guarded runtime does not make replay safe.

## Consequences and verification

The assistant can use its existing local account with layered response privacy. Neither model judgment nor finite detectors guarantee that every possible disclosure is caught. Private account material stays outside source and verification fixtures.

Docker regression tests use generated/local fixture secrets, fake Graph/provider transports, guarded-run seams and pinned response-privacy vectors. They cover restoration, retained/retried drafts, rotation during review, encoded disclosures, optional progress and uncertain-send preservation. They do not certify live model accuracy, Windows enforcement or deployment readiness.
