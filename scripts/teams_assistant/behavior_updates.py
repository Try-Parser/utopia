"""Atomic behavior-only edits and coordinator-boundary preference application."""
import json
import os
from pathlib import Path
import secrets
import stat
from contextlib import contextmanager

from .behavior_settings import behavior_revision, merge_behavior_settings
from .behavior import reply_behavior
from .profiles import registration_key
from .state import InstanceLock, StateError


MAX_CONFIG=131072


@contextmanager
def config_edit_lock(path):
    lock=InstanceLock(Path(path).parent/'config.edit.lock')
    try:lock.__enter__()
    except StateError:
        raise ValueError('Settings are being saved elsewhere. Please try again.') from None
    try:yield
    finally:lock.__exit__(None,None,None)


def _read_config(path):
    path=Path(path)
    before=path.lstat()
    if (not stat.S_ISREG(before.st_mode) or path.is_symlink()
            or getattr(before,'st_file_attributes',0)&0x400 or before.st_size>MAX_CONFIG):
        raise ValueError('Private configuration is not a bounded regular file.')
    with path.open('rb') as handle:
        opened=os.fstat(handle.fileno())
        if (opened.st_dev,opened.st_ino)!=(before.st_dev,before.st_ino):
            raise ValueError('Private configuration changed while reading.')
        raw=handle.read(MAX_CONFIG+1)
    if len(raw)>MAX_CONFIG:raise ValueError('Private configuration is too large.')
    config=json.loads(raw.decode('utf-8'))
    if not isinstance(config,dict):raise ValueError('Invalid private configuration.')
    return raw,config


def read_config_snapshot(path):
    """Bounded regular-file bytes and parsed configuration from the same open."""
    return _read_config(path)


def atomic_write_config(path,candidate,*,expected_bytes=None):
    """Caller owns config_edit_lock; preserve fresh-read conflicts before replace."""
    path=Path(path)
    raw=(json.dumps(candidate,indent=2,ensure_ascii=True)+'\n').encode('utf-8')
    if len(raw)>MAX_CONFIG:raise ValueError('Private configuration is too large.')
    temporary=path.with_name(path.name+'.'+secrets.token_hex(12)+'.tmp')
    try:
        descriptor=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(descriptor,'wb') as handle:
            handle.write(raw);handle.flush();os.fsync(handle.fileno())
        if expected_bytes is not None and _read_config(path)[0]!=expected_bytes:
            raise ValueError('Settings changed elsewhere. Reload before saving.')
        os.replace(temporary,path)
    finally:
        temporary.unlink(missing_ok=True)


def save_reply_behavior(path,preferences,*,expected_registration=None,expected_revision=None):
    path=Path(path)
    with config_edit_lock(path):
        raw,current=_read_config(path)
        identity=registration_key(current)
        if expected_registration is not None and expected_registration!=identity:
            raise ValueError('The signed-in application changed. Reload before saving.')
        revision=behavior_revision(current)
        if expected_revision is not None and expected_revision!=revision:
            raise ValueError('Reply preferences changed elsewhere. Reload before saving.')
        candidate=merge_behavior_settings(current,preferences)
        atomic_write_config(path,candidate,expected_bytes=raw)
        return candidate


class BehaviorReloader:
    def __init__(self,path,initial_config):
        self.path=Path(path)
        self.identity=registration_key(initial_config)
        self.applied_revision=behavior_revision(initial_config)
        self.error=None

    def status(self):
        return {'applied_behavior_revision':self.applied_revision,'behavior_reload_error':self.error}

    def refresh(self,assistant):
        try:
            _raw,current=_read_config(self.path)
            if registration_key(current)!=self.identity:
                raise ValueError('Registration changed')
            revision=behavior_revision(current)
            if revision!=self.applied_revision:
                assistant.apply_reply_behavior(reply_behavior(current),revision)
                self.applied_revision=revision
            self.error=None
        except (OSError,ValueError,TypeError,KeyError,RecursionError):
            self.error='Saved reply preferences could not be applied; the last valid preferences remain active.'
        return self.status()
