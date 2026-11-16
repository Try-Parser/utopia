# 0050: Distinguish known absence from unavailable evidence

Status: Accepted (2026-11-05)

The bounded R8 review found the same classification error in two paths. A positively matched bot receipt became a known empty dependency when its parent could not be fetched, despite an independently valid mention. A lost pending-memory capture became an empty initial capture, despite an established registry that required it. Earlier tests covered healthy ancestry and corrupted state but omitted these loss paths.

Use a small pure continuity reference with checksum-pinned vectors at both callers. Keep addressing separate from dependency evidence: preserve the exact receipt source and unknown state when freshness fails. Continue collecting available validated ancestor scope facts while marking incomplete ancestry read-only. Do not change current requester attribution or block unrelated healthy scopes.

Memory bootstrap, legacy migration, intact-pair adoption and established evidence loss are explicit states. Publish a bounded target-bound witness before the registry/pending pair. Missing pending evidence preserves sticky Codex denial; missing registry history with a surviving witness preserves global denial. Every reader and mutator uses the same locked classification, and a failed denial write cannot publish replacement clean evidence. Existing exclusions and active captures survive migration.

Preserve all failed review/probe/model receipts and cumulative repair counts. This revised plan follows the previous plan's repair cap; it does not waive any acceptance or reset historical counters. Verify real inaccessible-parent paths, actual SQLite/WAL loss and interrupted publication, then fresh independent reviews, canonical Docker checks and the entire source-bound model corpus before activation. Complete erasure of every independent registration/history witness remains indistinguishable locally from first use without another surviving registration source; no such detection or arbitrary same-account isolation is claimed.
