"""Resource budgets for long-lived companion and worker processes.

Only disposable caches/logs are capped. Durable delivery identities and unresolved
sends are retained so resource housekeeping cannot cause a duplicate reply.
"""

MEMBER_CACHE_ENTRIES = 256
MEMBER_CACHE_SECONDS = 120
DIAGNOSTIC_ENTRIES = 256
SENT_ID_CANDIDATES = 1000
RETENTION_MAINTENANCE_SECONDS = 3600
LOG_MAX_BYTES = 1024 * 1024
LOG_BACKUPS = 1
GIT_OUTPUT_BYTES = 2 * 1024 * 1024


def resource_policy():
    """Executable reference checked against the versioned resource contract."""
    return {
        'member_cache_entries': MEMBER_CACHE_ENTRIES,
        'member_cache_seconds': MEMBER_CACHE_SECONDS,
        'diagnostic_entries': DIAGNOSTIC_ENTRIES,
        'sent_id_candidates': SENT_ID_CANDIDATES,
        'retention_maintenance_seconds': RETENTION_MAINTENANCE_SECONDS,
        'log_max_bytes': LOG_MAX_BYTES,
        'log_backups': LOG_BACKUPS,
        'git_output_bytes': GIT_OUTPUT_BYTES,
        'durable_delivery_identities_expire': False,
        'unresolved_sends_expire': False,
    }
