# ADR 0037: Meeting mentions and optional channel access

Status: accepted for implementation

The responder omitted Graph meeting chats because its supported-kind checks included only direct and group chats. The channel switch also could not supply the missing channel permissions or discover channels. A real owner mention was readable through Graph but never entered the delivery ledger.

One chat-policy reference maps direct messages to direct-message settings and group/meeting chats to the group-mention setting. A real authenticated owner mention chooses a written reply. Existing membership, privacy, source freshness, manual reply and delivery uncertainty checks remain authoritative.

Channel access uses a separate encrypted token vault for the same app registration and account owner. Additional channel consent never replaces normal chat tokens. A graph router selects the appropriate client for channel data and subscription maintenance, and rejects a different channel identity. Missing or revoked optional channel access is reported separately while healthy chats continue.

Owner-enabled discovery derives eligible channels from authenticated joined teams and current channel membership. Every participant must pass the existing trusted-work rules. Coverage and service limits are visible. Channel delivery identity distinguishes parent threads while preserving existing legacy deduplication records. Discovery budgets apply to actual metadata wire pages and remaining request deadlines, with safe resumable continuations. Bounded channel recovery follows documented reply-chain ordering and same-resource pagination; an incomplete recovery window cannot advance its cursor.

Newly monitored sources do not trigger bulk replies to old history. Established cursors continue normal recovery; a specifically requested missed mention can be re-observed through the authenticated notification pipeline. Every new channel begins its initial window at first eligibility/approval, including manual channels and approval that arrives after worker startup. Initial boundaries are persisted independently from successful scan cursors before content retrieval, preserving missed-message recovery across a failed first scan and restart.

Verification includes Docker routing, consent isolation, identity, recovery and delivery regressions; native meeting intake and real reply verification; and a read-only permission-required path before channel approval. Real channel access remains unverified until Microsoft grants the required permissions. This decision does not authorize bypassing administrator consent, trusting new tenants or sending test messages into company channels.

This extends [0031](0031-local-teams-project-assistant.md) and [0034](0034-teams-supervised-recovery.md).
