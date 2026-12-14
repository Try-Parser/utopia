"""Deterministic readable Teams text and message times; never trust model-generated HTML."""
from datetime import datetime, timezone
from html.parser import HTMLParser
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


def timestamp(value):
    if not isinstance(value,str) or len(value)>40:
        raise ValueError('Invalid timestamp')
    result=datetime.fromisoformat(value.replace('Z','+00:00'))
    if result.tzinfo is None:
        raise ValueError('Missing timezone')
    return result.astimezone(timezone.utc)


def utc(value=None):
    return (value or datetime.now(timezone.utc)).isoformat(timespec='milliseconds').replace('+00:00','Z')


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts=[]
        self.suppressed=0
        self.preserve_whitespace=False
        self.pre_depth=0
        self.after_break=False
        self.anchors=[]

    def handle_starttag(self,tag,attrs):
        if tag=='a':
            href=dict(attrs).get('href') or ''
            try:
                parsed=urlsplit(href)
                safe=(not self.suppressed and parsed.scheme in ('http','https') and bool(parsed.hostname)
                      and not parsed.username and not parsed.password and len(href)<=2048)
            except ValueError:safe=False
            self.anchors.append((len(self.parts),href if safe else ''))
        if tag=='pre':
            self.preserve_whitespace=True
            self.pre_depth+=1
            self.after_break=False
        if tag in ('script','style'):
            self.suppressed+=1
        if tag in ('p','div','br','li'):
            self.parts.append('\n')
        if tag=='br':self.after_break=not self.pre_depth

    def handle_endtag(self,tag):
        if tag=='a' and self.anchors:
            start,href=self.anchors.pop()
            if href and href not in ''.join(self.parts[start:]):self.parts.append(' ('+href+')')
        if tag=='pre':self.pre_depth=max(0,self.pre_depth-1)
        if tag in ('script','style') and self.suppressed:
            self.suppressed-=1

    def handle_data(self,data):
        if not self.suppressed:
            if self.after_break:
                # Graph pretty-prints each br with a source newline; it is not
                # another rendered line break. Literal pre content is untouched.
                if data.startswith('\r\n'):data=data[2:]
                elif data.startswith('\n'):data=data[1:]
                self.after_break=False
            self.parts.append(data)


TEXT_LIMIT=6000   # text_body keeps at most this many characters.


def text_body(message):
    body=message.get('body',{})
    content=body.get('content','') if isinstance(body,dict) else ''
    if not isinstance(content,str) or len(content)>32768:
        return ''
    if body.get('contentType')=='html':
        parser=_Text();parser.feed(content);content=''.join(parser.parts)
        if parser.preserve_whitespace:return content[:TEXT_LIMIT]
    return re.sub(r'[ \t]+',' ',content).strip()[:TEXT_LIMIT]
