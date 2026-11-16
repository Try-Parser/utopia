"""Pure coordinator proof states; absence and unavailable evidence are distinct."""


def parent_evidence(*, matched, fresh, ambiguous):
    """Address eligibility never turns an unverified matched dependency into empty."""
    if not all(type(value) is bool for value in (matched,fresh,ambiguous)):
        return 'unknown'
    if ambiguous or matched and not fresh or fresh and not matched:
        return 'unknown'
    return 'related' if matched else 'empty'


def memory_evidence(registry,pending,witness):
    """Classify only validated, target-bound local metadata, never memory content."""
    if (registry not in ('absent','legacy','v2') or pending not in ('absent','valid')
            or witness not in ('absent','valid')):
        return 'restrict'
    if witness=='valid':
        return 'preserve' if registry in ('legacy','v2') and pending=='valid' else 'restrict'
    if registry=='absent' and pending=='absent':return 'bootstrap'
    if registry=='legacy' and pending=='absent':return 'migrate'
    return 'preserve' if registry in ('legacy','v2') and pending=='valid' else 'restrict'
