# 0040: Teams research and owner-selected work permissions

Status: Accepted

## Problem

The local responder invoked an installed provider but exposed only six read-only broker tools. Public search was unavailable, and Jira issue reads omitted comments even when coworkers sent a focused-comment link. Standalone chat sends also lost the visible question/answer connection.

## Decision

Keep one broker and advertise its actual locally selected capabilities to both providers. Add public search and HTTPS-page reading with no browser cookies or account credentials and a pinned public-network transport. Exact approved Jira comment links fetch distinct comment evidence; bounded thread lookup reports partial coverage. The installed provider's native unrestricted tools remain disabled: broker research now supplies the missing capability instead of inheriting unrelated local permissions.

Settings retain the existing role, tone and teaching fields and add explicit research/edit/check switches. Research is the default. Optional edits require a selected work folder, regular eligible text file, unique replacement and SHA-256 precondition. Optional Python checks operate only on a bounded sanitized copy in an isolated existing Docker image; no arbitrary host commands or credential mounts. Tool annotations and server dispatch reflect actual permissions. No source text or Teams message can change them. These scoped actions do not confer commits, releases or Jira mutation.

The current message must directly request each enabled action. A registration-private durable action attempt is reserved using the coordinator's incoming message identity before inference. Pending side effects and completed receipts survive interruption; an automatic retry can report those receipts but cannot repeat the actions. Owned check-container names are recorded before launch and recovered by exact identity at startup, in addition to normal automatic removal and finally cleanup. The assistant's entire executing source/install tree is excluded from its own edit tool. Research evidence IDs include the fetched content, so rereading a changed URL cannot silently return an older registered body.

Final answers and progress messages in private/group chats use native Graph `replyWithQuote` with the incoming source ID. Channels retain their original thread. An uncertain quote POST remains uncertain; it never falls back to a second plain message.

## Verification limits

Offline fixtures validate broker routing, permission denials, exact comment identity, network boundaries, native Graph payloads and recovery. Real read-only connector checks establish actual retrieval for their observed requests. Synthetic model adapters do not certify live research quality; a real incoming Teams question is needed to verify visible client rendering. Public search providers may reject/challenge traffic, and such failure stays explicit. The fixed isolated Python checks do not replace a project's normal development-stack verification.
