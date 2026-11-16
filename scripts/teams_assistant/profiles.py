"""Deterministic private state isolation for Microsoft app registrations."""
import hashlib
from pathlib import Path
import re
import uuid


def registration_key(config):
    """Canonical registration identity; neither UUID is a filesystem component."""
    try:
        client = str(uuid.UUID(config['client_id']))
        tenant = str(uuid.UUID(config['tenant_id']))
    except (KeyError, TypeError, AttributeError, ValueError):
        raise ValueError('Application and directory IDs must be UUIDs') from None
    return hashlib.sha256((client + ':' + tenant).encode('ascii')).hexdigest()


def state_directory(config_path, config):
    """Keep legacy files in place and route other registrations into profiles.

    The anchor is an identity hash, never a caller-provided storage path. Refuse
    redirected profile directories instead of reading another identity's state.
    """
    current = registration_key(config)
    anchor = config.get('legacy_registration')
    if 'legacy_registration' in config and (not isinstance(anchor, str) or not re.fullmatch(r'[0-9a-f]{64}', anchor)):
        raise ValueError('Invalid original registration identity')
    base = Path(config_path).expanduser().resolve().parent
    if anchor is None or anchor == current:
        return base
    profiles = base / 'profiles'
    target = profiles / current
    for directory in (profiles, target):
        if directory.is_symlink() or getattr(directory, 'is_junction', lambda: False)():
            raise ValueError('Private registration state cannot use linked directories')
        if directory.exists() and not directory.is_dir():
            raise ValueError('Private registration state must be a directory')
    if target.resolve() != target or not target.resolve().is_relative_to(base):
        raise ValueError('Private registration state escaped its configured directory')
    return target
