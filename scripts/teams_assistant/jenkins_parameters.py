"""Typed Jenkins text and opaque parent-owned definition identities."""
import hashlib
import hmac
import json


def parameter_text(value, limit, *, multiline=False):
    allowed = '\r\n\t' if multiline is True else ''
    if (not isinstance(value, str) or len(value) > limit
            or any((ord(c) < 32 and c not in allowed) or ord(c) == 127
                   or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        raise ValueError('Invalid Jenkins parameter text.')
    return value


def definition_fingerprint(definitions, key, *, scope):
    """The secret key and raw protected definitions stay in the parent."""
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError('A private Jenkins identity key is required.')
    if not isinstance(scope, str) or not scope or len(scope) > 2048:
        raise ValueError('A Jenkins identity scope is required.')
    wire = json.dumps({'scope': scope, 'definitions': definitions},
                      sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')
    return hmac.new(key, b'jenkins-definition-v1\0' + wire, hashlib.sha256).hexdigest()
