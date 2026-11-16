# 0049: Preserve procedure provenance across native runs

Status: Accepted (2026-11-05)

Saved procedures from both providers help the assistant recover routine access autonomously. A Codex memory database can also be modified with ordinary SQLite statements that a shell guard does not identify as file writes. A backdated row timestamp does not establish owner authorship or exclude a native-run modification.

Use one bounded, WAL-aware decoder for memory lookup and metadata-only provenance. Fingerprint full row identity and every injected or ranking field. Persist a baseline before native execution so in-run lookups and interrupted runs cannot accept new content as an established procedure. Publish exact changed-version denials before clearing pending evidence. Incomplete evidence withholds that provider; corrupt or overflowing denial state stays restrictive rather than evicting old exclusions. Retain legacy deny aliases when record identities change.

Memory changes are audited without treating ordinary concurrent owner memory updates as configuration changes that hold an otherwise safe reply. Unchanged clean procedures from both providers remain available under privacy and prompt-size bounds. Procedures remain hints, never permission grants or current service verification. The memory-provenance contract pins bounds and behavioral vectors; real temporary SQLite/WAL, restart and native lifecycle tests verify the boundary. This does not claim arbitrary same-account process isolation or retroactive proof of historical authorship.
