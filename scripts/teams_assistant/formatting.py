"""Deterministic readable Teams text; never trust model-generated HTML."""
import html
import re
import unicodedata
from urllib.parse import urlsplit
from .privacy import contains_sensitive_material


def display_name(value):
    """Graph metadata is display-only, bounded and never an authorization input."""
    if not isinstance(value, str) or contains_sensitive_material(value):
        return ''
    return ' '.join(''.join(c for c in value if not unicodedata.category(c).startswith('C')).split())[:120]


def trusted_link(value):
    if not isinstance(value, str) or len(value) > 2000 or any(c.isspace() or ord(c) < 32 for c in value):
        return ''
    try:
        parsed = urlsplit(value)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
            return ''
        return value
    except ValueError:
        return ''


def canonical_reply(value, source_ids=()):
    """Remove presentation markup after evidence validation, retaining literal text."""
    text = value.replace('\r\n', '\n').replace('\r', '\n')
    code=[]
    prefix='\x01CODE'
    while prefix in text:prefix+='X'
    def protect(literal,block=False):
        token=prefix+str(len(code))+'\x02'
        code.append((token,literal,block))
        return token+('\n' if block else '')
    text=re.sub(r'^[ \t]{0,3}(`{3,}|~{3,})[^\n]*\n(.*?)^[ \t]{0,3}\1[ \t]*(?:\n|$)',
                lambda match:protect(match[2],True),text,flags=re.M|re.S)
    text=re.sub(r'`([^`\n]+)`',lambda match:protect(match[1]),text)
    for identity in source_ids:
        text = text.replace('[' + identity + ']', '')
    # Only remove citation-shaped internal identifiers, not ordinary bracketed prose.
    text = re.sub(r'\[(?:git-|local-|jira-|confluence-|activity-)[A-Za-z0-9_.:-]+\]', '', text)
    text = re.sub(r'\[([^\]\n]+)\]\((https://[^\s)]+)\)', r'\1 (\2)', text)
    text = re.sub(r'^\s{0,3}#{1,6}\s+', '', text, flags=re.M)
    text = re.sub(r'^\s*[-*+]\s+', '• ', text, flags=re.M)
    for marker in ('**', '__', '~~'):
        text = text.replace(marker, '')
    text = re.sub(r'(?<!\w)\*([^*\n]+)\*(?!\w)', r'\1', text)
    lines = [re.sub(r'[ \t]+', ' ', line).strip() for line in text.split('\n')]
    text = re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()
    text=re.sub(r' +([.,;!?])', r'\1', text)
    for token,literal,block in code:
        if block and literal.endswith('\n'):text=text.replace(token+'\n',literal)
        text=text.replace(token,literal)
    return text


def teams_html(text):
    """All markup is fixed; pre preserves code whitespace in Teams and readback."""
    escaped=html.escape(text,quote=False)
    if text!=text.strip() or re.search(r'^[ \t]|\t| {2,}',text,re.M):return '<pre>'+escaped+'</pre>'
    return escaped.replace('\n','<br>')
