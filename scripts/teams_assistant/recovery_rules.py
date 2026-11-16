"""Pure admission rule for already-authenticated historical retirement evidence."""


def permits_fresh_request(current_ref, dependency_refs, ingestion_sequence, retirement):
    """Retiring history never admits its exact request, ancestry or pre-boundary work."""
    if (not isinstance(current_ref, str) or not isinstance(dependency_refs, (tuple, list, set))
            or type(ingestion_sequence) is not int or ingestion_sequence < 1
            or not isinstance(retirement, dict)
            or retirement.get('disposition') != 'retired_unknown'
            or type(retirement.get('ingestion_boundary')) is not int
            or retirement['ingestion_boundary'] < 1):
        return False
    retired = retirement.get('request_ref')
    if not isinstance(retired, str) or not retired or current_ref == retired or retired in dependency_refs:
        return False
    return ingestion_sequence > retirement['ingestion_boundary']
