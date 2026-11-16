# Bounded files in local chat messages

Status: Accepted direction from the user's request for Utopia chat attachments; implementation choices use the existing local queue boundary.

PNG/JPEG images and UTF-8 text/code are optional parts of a mission POST. The existing local-origin, session-token, provider and access checks apply. There is no arbitrary-path API, new tool permission, upload listing or file download route. The bounded schema and acceptance vectors are in [SPEC](../../apps/agent-world/SPEC.md) and [attachment vectors](../../apps/agent-world/attachments.contract.json).

Use canonical base64 in a bounded JSON request instead of a persistent upload store. This keeps files bound to the message's existing idempotency key and avoids orphaned uploads and new resource ownership rules. The browser holds selected files until acknowledged, including exact retries. Server memory holds original contents only for queued/running turns. Private history keeps names, types, sizes and a digest for retry reconciliation; public snapshots exclude the digest and original bytes. Assistant responses can quote uploaded content and remain subject to existing result retention. This is not a zero-retention guarantee for the selected AI service.

Text is explicitly quoted as user data in the current prompt. Codex receives generated private temporary image paths using its native image option; Claude receives native base64 image blocks through stream-json stdin. Neither adapter gains broader tools or access. Temporary names ignore user filenames and directories are removed after execution, cancellation or failure. A process crash may leave a private temporary directory; no attachment replay occurs after restart. Original files must be attached again when needed in a follow-up.

A persistent upload store and PDF/Office extraction would add lifecycle, parser and ownership boundaries beyond this feature. Revisit if larger files, document formats or retained file references are requested. Offline subprocess fixtures prove transport and cleanup, not model image understanding or account authentication.
