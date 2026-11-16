# 0034: Supervised Teams connection recovery and local diagnostics

Status: Accepted direction for local implementation. Decision date: 2026-10-29.

The user requested automatic reconnect, replies to eligible missed messages, visible connection debugging and one activation dialog instead of console windows. This extends [0032](0032-teams-desktop-webhooks.md) and [0033](0033-teams-automatic-relay-profiles.md); it does not authorize new sources or audiences.

Use one coordinator-owned webhook runtime under a bounded backoff supervisor. Close owned receiver/tunnel resources before replacement. Confirmed tunnel reconnects trigger targeted catch-up; preserve the durable delivery ledger, baseline, audience checks and uncertain-send holds. Authentication requires a deliberate sign-in. Keep event-driven delivery with no frequent collection-polling fallback.

A cached status heartbeat supplies fixed phase codes and bounded timestamped events. A readonly desktop diagnostic projection shows aggregate counts and safe labels, never raw logs, URLs, identity, credentials or chat bodies. Start has one nonmodal progress window; existing hidden subprocess behavior extends to background Windows utilities and Git.

Manual restart alone leaves missed work unattended. Periodic message polling conflicts with the adopted event-delivery contract. Moving Graph/SQLite work to the UI or heartbeat thread would introduce unsafe concurrency. These alternatives are rejected.

Recovery adds retry/state complexity and cannot guarantee temporary relay uptime. Offline fault tests, frozen independent reviews, native Windows checks and separately reported live relay recovery are required. The reference contracts are [SPEC version 10](../../apps/teams-assistant/SPEC.md) and [recovery vectors](../../apps/teams-assistant/recovery.contract.json).
