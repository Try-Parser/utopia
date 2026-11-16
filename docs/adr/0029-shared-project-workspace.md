# ADR 0029: Office and chat share private project context

Status: Accepted direction. Extends [0026](0026-provider-aware-missions.md) and [0027](0027-chat-attachments.md).

The selected B workspace keeps the live office central and the conversation docked alongside it. One project conversation should survive refresh and follow the ready, supported provider assigned to a message. Installed executables without an adapter remain unavailable; models use their provider's configured default.

Persist a random conversation ID and up to 2,000 characters of user-edited notes beside the workspace-hashed private queue history, outside the repository. Authenticated same-origin project endpoints restore the last 20 Utopia chat messages and edit notes with a revision check. No external session transcripts or account settings are imported. Existing provider authentication, role and access ceilings remain authoritative.

The v1 reference policy and golden vectors in `apps/agent-world/project-context.contract.json` permit cross-provider ancestors only within the current persisted project conversation. Legacy requests retain their same-provider policy. At acceptance, pin notes in memory for that job; retry identity includes the conversation reference. Pass at most three linked ancestors, with each reply capped at 2,000 characters, and quoted project notes as user data rather than access grants. Raw attachment contents remain ephemeral. Restart interrupts unfinished jobs without replay. Corrupt context fails closed without overwriting the saved file.

The event stream exposes context metadata only. Private restored user messages and notes require the existing per-server token. The UI renders all notes, replies, paths and diffs as text. File cards open the existing reported-path diff endpoint; they show the current workspace diff, which can include pre-existing changes, and do not certify tests or reviews. Notes stay on this computer but are sent to the chosen provider with subsequent messages. The UI explains these boundaries and offers explicit note clearing by saving an empty value.

The private queue data directory is owned by one server process. This change does not add concurrent multi-process writers, a provider account manager, arbitrary model discovery, or a code editor. Browser, HTTP and offline subprocess fixtures establish deterministic behavior; they do not establish live AI response quality.
