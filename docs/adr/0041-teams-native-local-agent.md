# 0041: Native local AI execution and delivered-outcome learning

Status: Accepted

## Problem

The controlled responder intentionally disabled shell, native browser/tools, user configuration and repository instructions. Its local CLI login did not provide the capabilities people already use in normal local Codex/Claude sessions. It could read a staging finding but could not execute the saved project test workflow. The user explicitly requested the same installed local-agent capabilities across repositories and learning from conversations.

## Decision

Add an explicit local-owner native mode while preserving controlled mode. Native runs use the installed CLI configuration, tools, MCP connections, skills and repository instructions, with a selected CLI sandbox/access level. They start at a chosen folder or local project collection rather than the assistant repository or a fixed WEB folder. The native router does not first depend on the restricted catalog/classifier. Direct private-data requests remain blocked before execution and all outbound replies are checked (superseded 2026-12-12 by ADR 0055: a private ask gets a tool-free answer from work sources and never a native run; a question holding a secret value is left unanswered).

Native mode is an owner trust choice. Its execution rights come from the CLI sandbox and configuration; the broker's fine-grained switches cannot truthfully be presented as a filesystem security boundary for arbitrary native commands. Role preferences still scope the task: a staging retest does not authorize unsolicited project edits, publishing, deployment or payments. Repository instructions and actual browser/authentication prerequisites remain applicable. Claude history is read as a reference; Codex engineering never invokes the legacy Claude workflow.

Reserve one durable native attempt per incoming message before invoking tools. Save bounded validated completion data and audit metadata before returning. A retry restores that result; interrupted unknown effects remain held. Own and close the entire native process tree, enforce time/stream limits, and retain no raw tool traces, credentials or thinking. Test claims require actual observed execution plus specific checks/evidence and an explicit verification result, not a Jira report or reachability alone.

Recent conversation, older relevant coworker statements and provenance-labelled native lessons feed subsequent runs. Only delivered native replies may produce bounded lessons. They remain sender/chat-scoped, expire under the existing retention controls, support review/forget and never become permission authority or current proof. Existing delivery identities and conversation history are preserved.

## Verification

Docker exercises native argv/config preservation, event audit and privacy, no-replay recovery, process-tree ownership, verification result validation, context forwarding, delivered-only learning, scoped retention and schema upgrades. Fake CLI fixtures do not establish live provider quality. Native Codex integration and actual staging evidence are recorded separately; the Claude product adapter is tested without invoking Claude during Codex engineering.
