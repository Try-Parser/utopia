"""Private project notes and shared-chat reference policy v2 (stored notes v1)."""
import json
import secrets

MAX_NOTES = 2000
MAX_FILE_BYTES = 32768


def reference_allowed(parent_provider, provider, parent_context, context, current):
    if context is not None:
        return context == current and parent_context in (None, context)
    return parent_provider == provider


class ProjectContext:
    def __init__(self, path, writer):
        self.path, self.writer = path, writer
        self._safe_path()
        if path.exists():
            if path.stat().st_size > MAX_FILE_BYTES:
                raise ValueError('Project context is too large')
            self.data = json.loads(path.read_text(encoding='utf-8'))
            self._validate(self.data)
        else:
            self.data = {'version': 1, 'conversationId': secrets.token_hex(16), 'revision': 0, 'notes': ''}
            self.writer(path, self.data)

    def _safe_path(self):
        if any(p.is_symlink() or (hasattr(p, 'is_junction') and p.is_junction())
               for p in (self.path, *self.path.parents)):
            raise ValueError('Project context links refused')

    @staticmethod
    def _validate(data):
        import re
        if (not isinstance(data, dict) or set(data) != {'version', 'conversationId', 'revision', 'notes'}
                or type(data['version']) is not int or data['version'] != 1
                or not isinstance(data['conversationId'], str) or not re.fullmatch('[a-f0-9]{32}', data['conversationId'])
                or type(data['revision']) is not int or not 0 <= data['revision'] < 2**53
                or not isinstance(data['notes'], str) or len(data['notes']) > MAX_NOTES
                or any(ord(c) < 32 and c not in '\n\r\t' for c in data['notes'])):
            raise ValueError('Invalid project context')
        data['notes'].encode('utf-8')

    def save(self, data):
        if not isinstance(data, dict) or set(data) != {'conversationId', 'revision', 'notes'}:
            raise ValueError('Invalid project notes fields')
        candidate = {'version': 1, **data}
        self._validate(candidate)
        if candidate['conversationId'] != self.data['conversationId'] or candidate['revision'] != self.data['revision']:
            return False
        if candidate['revision'] >= 2**53 - 1:
            raise ValueError('Project notes revision exhausted')
        candidate['revision'] += 1
        self._safe_path()
        self.writer(self.path, candidate)
        self.data = candidate
        return True
