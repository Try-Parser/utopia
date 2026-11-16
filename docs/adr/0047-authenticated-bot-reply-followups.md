# 0047: Authenticate follow-ups to delivered bot messages

Status: Accepted (2026-11-05)

The user reported people replying to the assistant without receiving an answer. A fresh Graph GET-only audit confirmed an unmentioned meeting reply carried a `messageReference` attachment pointing to an authenticated owner-authored bot message, but no intake row existed. The three independent mention-only checks rejected it before inference. The first structural audit did not inspect attachments; its zero-result limitation remains recorded.

Keep existing source-kind settings and membership restrictions. Add one bounded structural extractor and pure trusted-fact routing predicate, using exact-destination sent final/progress correlation and a fresh owner-parent GET. Apply the same proof at intake, context and outbound freshness checks. Support observed messageReference and chat replyToId only; do not infer targeting from text, forwarded previews or a channel root.

Explicit replies get a written answer, canonical parent context and primary/parent revision guards. This does not authorize new effects or repeating uncertain old work. Preserve all earlier guard, privacy, manual reply and delivery state controls.

Verify checksum-pinned shared vectors and real SQLite/fake Graph integration in Docker, including denied cross-chat/thread/manual/uncertain/edited/deleted references and late membership changes. Then obtain fresh independent correctness, QA/security, canonical checks and a source-bound full conversation replay. Recover only owner-requested positively identified missed replies through the normal authenticated intake pipeline after activation; no broad historical backfill or direct coordinator POST.
