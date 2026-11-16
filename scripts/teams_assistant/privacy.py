"""Disclosure checks and a bounded, trusted in-memory secret registry."""
import re
import json
import html
import math
import base64
import hashlib
import unicodedata
from urllib.parse import unquote
from pathlib import Path
import threading
import xml.etree.ElementTree as ET

from . import org_profile


WITHHELD='[Private information request withheld]'
REFUSAL="I can’t share personal files, private personal data, or credentials. I can help with other questions."
_MATERIAL=re.compile(
    r'-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-|gh[pousr]_|xox[baprs]-)[A-Za-z0-9_-]{12,}'
    r'|\beyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\.'
    r'|\b(?:Bearer|Basic)\s+[A-Za-z0-9+/=_-]{16,}',re.I)
# Vendor token formats (case-sensitive prefixes): Atlassian/Bitbucket API and access tokens (ATATT, ATCTT,
# ATBB, ATOA...), AWS, GitHub, OpenAI/Anthropic, Slack, Google, Stripe, npm, PyPI and similar.
_TOKEN_FORMATS=re.compile(
    r'(?<![A-Za-z0-9])(?:AT[A-Z]{2,4}[0-9A-Za-z][A-Za-z0-9_\-=+/]{20,}'
    r'|(?:AKIA|ASIA|AGPA|AIDA|AROA)[A-Z0-9]{16}'
    r'|github_pat_[A-Za-z0-9_]{22,}|gh[pousr]_[A-Za-z0-9]{20,}'
    r'|sk-(?:ant-|proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}'
    r'|xox[abeoprs]-[A-Za-z0-9\-]{10,}|xapp-[0-9]-[A-Za-z0-9\-]{10,}'
    r'|AIza[0-9A-Za-z_\-]{35}|ya29\.[0-9A-Za-z_\-]{20,}'
    r'|(?:sk|rk)_(?:live|test)_[0-9A-Za-z]{16,}|npm_[A-Za-z0-9]{30,}|pypi-[A-Za-z0-9_\-]{40,}'
    r'|glpat-[A-Za-z0-9_\-]{20,}|dop_v1_[a-f0-9]{40,}|SG\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,})')
# Generic random-looking runs of 32+ token characters; paths, hashes and Teams meeting ids are not tokens.
_RANDOM_RUN=re.compile(r'(?<![A-Za-z0-9_\-+=/@:.])[A-Za-z0-9_\-+=]{32,}(?![A-Za-z0-9_\-+=/@])')


def _random_token(run):
    if re.fullmatch(r'[0-9a-fA-F\-]+', run):
        return False                            # hashes, UUIDs, commit SHAs
    digits=sum(char.isdigit() for char in run)
    upper=sum(char.isupper() for char in run)
    lower=sum(char.islower() for char in run)
    if digits<2 or upper<3 or lower<3:
        return False                            # identifiers and words, not random keys
    counts={char: run.count(char) for char in set(run)}
    entropy=-sum(count/len(run)*math.log2(count/len(run)) for count in counts.values())
    return entropy>=4.3


def _has_token(text):
    # Links (Teams message ids, Datadog queries) are not scored as random keys; vendor formats still apply.
    unlinked=re.sub(r'https?://\S+', ' ', text)
    return bool(_TOKEN_FORMATS.search(text)) or any(_random_token(match[0]) for match in _RANDOM_RUN.finditer(unlinked))


# Owner rule (2026-11-03): his real secret VALUES never leave, whole or in part. They are read
# from his private credential files once, kept in memory only, and never logged or returned.
KNOWN_SECRET_WINDOW=12
_SECRET_FILE_KEY=re.compile(r'(?:TOKEN|KEY|SECRET|PASSWORD|PASSWD|PASS|PWD|CREDENTIAL|AUTH)', re.I)
_known_windows=None
_known_lock=threading.Lock()
_known_sources=None
_known_signature=None
MAX_KNOWN_WINDOWS=65536
REPLY_PRIVACY_VERSION=3


class PrivacyRegistryUnavailable(RuntimeError):
    """Fixed local-only failure: an outgoing secret check cannot be refreshed."""


def _profile_installed(_profile):
    """A newly installed organization profile can add owner credential files: reload the registry from them now,
    keeping every value already known. A registry that was never loaded loads lazily from the active profile."""
    global _known_windows, _known_signature
    with _known_lock:
        loaded = _known_windows is not None
    if not loaded:
        return
    try:
        load_known_secrets(retain_previous=True)
    except (PrivacyRegistryUnavailable, OSError):
        with _known_lock:
            # Fail closed: the next check reloads (and raises) instead of trusting sources from another profile.
            _known_windows, _known_signature = None, None


org_profile.on_install(_profile_installed)


def _source_signature(paths):
    result=[]
    for path in paths:
        try:
            info=Path(path).stat()
            result.append((str(path),info.st_mtime_ns,info.st_size,info.st_ino))
        except FileNotFoundError:
            result.append((str(path),None))
        except OSError:
            raise PrivacyRegistryUnavailable('Credential safety registry is unavailable.') from None
    return tuple(result)


def default_secret_sources():
    """The owner's configured credential files (organization.owner.credential_files) plus the CLI credential stores."""
    home=Path.home()
    return (*org_profile.active().credential_files, home/'.codex'/'auth.json',
            home/'.claude'/'.credentials.json', home/'.aws'/'credentials')


def _secret_values(path, *, strict=False):
    try:
        if path.is_symlink():
            if strict:raise PrivacyRegistryUnavailable('Credential safety registry cannot use a linked source.')
            return []
        if not path.is_file():
            return []
        if path.stat().st_size>262144:
            if strict:raise PrivacyRegistryUnavailable('Credential safety registry exceeded its size limit.')
            return []
        text=path.read_text(encoding='utf-8-sig',errors='replace')
    except OSError:
        if strict:raise PrivacyRegistryUnavailable('Credential safety registry is unavailable.') from None
        return []
    values=[]
    if path.suffix.lower()=='.json':
        try:
            stack=[json.loads(text)]
        except ValueError:
            if strict:raise PrivacyRegistryUnavailable('Credential safety registry could not be read.') from None
            stack=[]
        while stack:
            item=stack.pop()
            if isinstance(item,dict):
                for key,value in item.items():
                    if isinstance(value,str) and _SECRET_FILE_KEY.search(str(key)):
                        values.append(value)
                    elif isinstance(value,(dict,list)):
                        stack.append(value)
            elif isinstance(item,list):
                stack.extend(item)
    else:
        for line in text.splitlines():
            match=re.fullmatch(r'\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*',line)
            if match and _SECRET_FILE_KEY.search(match[1]):
                values.append(match[2].strip('\'"'))
    # Paths, URLs and e-mail addresses under credential-ish keys (e.g. *_CREDENTIALS=C:/...) are locations, not secrets.
    return [value.strip() for value in values if len(value.strip())>=KNOWN_SECRET_WINDOW
            and not re.match(r'(?:[A-Za-z]:[\\/]|[\\/~.]|[a-z][a-z0-9+.-]*://)', value.strip())
            and not re.fullmatch(r'[^@\s]+@[^@\s]+\.[A-Za-z]{2,}', value.strip())]


def load_known_secrets(paths=None, *, retain_previous=False, strict=False):
    """(Re)load the owner's known secret values from his credential files; returns how many were loaded."""
    global _known_windows,_known_sources,_known_signature
    sources=tuple(Path(path) for path in (paths if paths is not None else default_secret_sources()))
    signature=_source_signature(sources)
    windows=set()
    count=0
    for path in sources:
        for value in _secret_values(path,strict=strict):
            count+=1
            windows.update(value[index:index+KNOWN_SECRET_WINDOW] for index in range(len(value)-KNOWN_SECRET_WINDOW+1))
            if len(windows)>MAX_KNOWN_WINDOWS:
                raise PrivacyRegistryUnavailable('Credential safety registry exceeded its size limit.')
    if _source_signature(sources)!=signature:
        raise PrivacyRegistryUnavailable('Credential safety registry changed during refresh.')
    with _known_lock:
        if retain_previous and _known_windows:
            windows.update(_known_windows)
        if len(windows)>MAX_KNOWN_WINDOWS:
            raise PrivacyRegistryUnavailable('Credential safety registry exceeded its size limit.')
        _known_windows=frozenset(windows)
        _known_sources=sources
        # A permissive bootstrap may skip bad sources. Only strict validation can
        # establish a signature trusted by the send-time refresh.
        _known_signature=signature if strict else None
    return count


def refresh_known_secrets():
    """Refresh changed trusted sources before a send, retaining earlier values for queued drafts."""
    with _known_lock:
        sources=_known_sources if _known_windows is not None and _known_sources is not None else tuple(default_secret_sources())
        signature=_known_signature
    if _known_windows is None or _source_signature(sources)!=signature:
        load_known_secrets(sources,retain_previous=True,strict=True)


def reply_privacy_digest(question,reply,history=(),context=()):
    """A policy-versioned review marker, never raw private conversation data."""
    wire=json.dumps([REPLY_PRIVACY_VERSION,question,reply,history,context],ensure_ascii=True,separators=(',',':'))
    return hashlib.sha256(wire.encode('utf-8')).hexdigest()


def _disclosure_variants(text):
    """Bounded comparison forms only; the actual safe reply is never rewritten."""
    pending=[(text,0)]
    seen=set()
    consumed=0
    while pending and len(seen)<64:
        value,depth=pending.pop(0)
        if value in seen:continue
        consumed+=len(value)
        if consumed>262144:
            raise PrivacyRegistryUnavailable('Outgoing privacy inspection exceeded its size limit.')
        seen.add(value)
        yield value
        if depth>=3:continue
        normalized=unicodedata.normalize('NFKC',value)
        normalized=normalized.translate(dict.fromkeys(map(ord,'\u200b\u200c\u200d\u2060\ufeff')))
        normalized=html.unescape(unquote(normalized))
        normalized=re.sub(r'\\u([0-9a-fA-F]{4})',lambda match:chr(int(match[1],16)),normalized)
        if normalized!=value:pending.append((normalized,depth+1))
        for match in re.finditer(r'(?<![A-Za-z0-9_+/=-])[A-Za-z0-9_+/-]{16,16384}={0,2}(?![A-Za-z0-9_+/=-])',value):
            token=match[0]
            try:
                decoded=base64.b64decode(token+'='*(-len(token)%4),altchars=b'-_',validate=True).decode('utf-8')
                if decoded:pending.append((decoded,depth+1))
            except (ValueError,UnicodeError):pass
        for match in re.finditer(r'(?<![0-9a-fA-F])[0-9a-fA-F]{24,16384}(?![0-9a-fA-F])',value):
            try:
                decoded=bytes.fromhex(match[0]).decode('utf-8')
                if decoded:pending.append((decoded,depth+1))
            except (ValueError,UnicodeError):pass
    if pending:
        raise PrivacyRegistryUnavailable('Outgoing privacy inspection exceeded its variant limit.')


def contains_known_secret(text):
    """True when text holds any known owner secret value or any 12+ character piece of one."""
    if not isinstance(text,str) or len(text)<KNOWN_SECRET_WINDOW:
        return False
    if _known_windows is None:
        load_known_secrets()
    windows=_known_windows
    if not windows:
        return False
    return any(text[index:index+KNOWN_SECRET_WINDOW] in windows for index in range(len(text)-KNOWN_SECRET_WINDOW+1))
_EXAMPLE_ASSIGNMENT=re.compile(
    r'\b(?:password|client_secret|access_token|refresh_token|api_key)\s*[=:]\s*(?:\\?[\x27"])?<?'
    r'(?:YOUR_API_KEY|YOUR_ACCESS_TOKEN|YOUR_REFRESH_TOKEN|YOUR_CLIENT_SECRET|YOUR_PASSWORD|REDACTED)'
    r'>?(?:\\?[\x27"])?(?=$|[\s,;})\]\x27"])')


# Configuration literals share the outgoing guard: quoted/camelCase/nested
# keys, YAML scalar blocks and XML property/entry values are not safe merely
# because the key and value appear on different lines.
_SECRET_KEY = r'(?:[A-Za-z0-9_.-]{0,40})?(?:password|passwd|pwd|api[_ -]?key|client[_ -]?secret|access[_ -]?token|refresh[_ -]?token|auth[_ -]?token|private[_ -]?key|secret|token)'
_CONFIG_ASSIGN = re.compile(r'(?<![A-Za-z0-9_])(?:[\x27"])?' + _SECRET_KEY + r'(?:[\x27"])?[ \t]*[:=][ \t]*', re.I)
_XML_SECRET = re.compile(r'<(?P<tag>(?:[A-Za-z0-9_.-]+:)?' + _SECRET_KEY + r')\b[^>]*>(?P<body>[\s\S]*?)</(?P=tag)\s*>', re.I)
_XML_SECRET_OPEN = re.compile(r'<(?:[A-Za-z0-9_.-]+:)?' + _SECRET_KEY + r'\b([^>]{0,1024})/?>', re.I)
_XML_ENTRY = re.compile(r'<(?:[A-Za-z0-9_.-]+:)?(?:entry|property|param|add)\b([^>]{0,1024})>([\s\S]*?)</(?:[A-Za-z0-9_.-]+:)?(?:entry|property|param|add)\s*>|<(?:[A-Za-z0-9_.-]+:)?(?:entry|property|param|add)\b([^>]{0,1024})/\s*>', re.I)
_PLACEHOLDER = re.compile(r'^(?:<)?(?:YOUR_API_KEY|YOUR_ACCESS_TOKEN|YOUR_REFRESH_TOKEN|YOUR_CLIENT_SECRET|YOUR_PASSWORD|REDACTED)(?:>)?$', re.I)


def _literal_is_sensitive(value, *, literal=False):
    value = value.strip()
    if not value:
        return False
    if not literal and value[0] == '"':
        try:
            decoded, end = json.JSONDecoder().raw_decode(value)
            if re.match(r"\s*[+.\x27\"`]", value[end:]):
                return True  # Ambiguous concatenated source/config literal.
            return not isinstance(decoded, str) or _literal_is_sensitive(decoded, literal=True)
        except (ValueError, RecursionError):
            return True  # Ambiguous quoted credential values are withheld.
    if not literal and value[0] == "'":
        match = re.match(r"'((?:\\.|[^'\\])*)'", value)
        if match is None or re.match(r"\s*[+.\x27\"`]", value[match.end():]):
            return True
        return _literal_is_sensitive(match[1], literal=True)
    if not literal:
        value = re.split(r'[\r\n,;}]', value, maxsplit=1)[0].strip().rstrip('"')
    if not value or _PLACEHOLDER.fullmatch(value):
        return False
    if not literal:
        if value.lower() in ('true', 'false', 'null', 'none'):
            return False
        if re.fullmatch(r'\$\{[A-Za-z_][A-Za-z0-9_]*\}', value):
            return False
    return True


def _xml_text(fragment):
    """Preserve CDATA before removing ordinary markup, including angle data."""
    cdata = re.findall(r'<!\[CDATA\[([\s\S]*?)\]\]>', fragment)
    remaining = re.sub(r'<!\[CDATA\[[\s\S]*?\]\]>', '', fragment)
    if '<![CDATA[' in remaining:
        return fragment  # Ambiguous incomplete CDATA is not certified safe.
    visible = ''.join(cdata) + html.unescape(re.sub(r'<[^>]*>', '', remaining))
    return visible if visible.strip() or not fragment.strip() else fragment


def _xml_has_credentials(text):
    if '<' not in text:
        return False
    # HTML's exact no-subset doctype carries no external/entity authority.
    text = re.sub(r'<!DOCTYPE[ \t\r\n]+html[ \t\r\n]*>', '', text, flags=re.I)
    # No DTD/entity declarations or external resolution enter this parser.
    if re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b', text, re.I):
        return True
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, ValueError):
        return False  # Fragments/namespaces are checked by bounded regex below.
    nodes = 0
    for node in root.iter():
        nodes += 1
        if nodes > 2000:
            return True
        tag = str(node.tag).rsplit('}', 1)[-1]
        attributes = {key.rsplit('}', 1)[-1].lower(): value for key, value in node.attrib.items()}
        if any(re.fullmatch(_SECRET_KEY, key, re.I) and _literal_is_sensitive(value, literal=True) for key, value in attributes.items()):
            return True
        if re.fullmatch(_SECRET_KEY, tag, re.I):
            if any(key in ('value', 'text', 'data', 'content') and _literal_is_sensitive(value, literal=True) for key, value in attributes.items()):
                return True
            if _literal_is_sensitive(''.join(node.itertext()), literal=True):
                return True
        if tag.lower() in ('entry', 'property', 'param', 'add'):
            attributes = {key.rsplit('}', 1)[-1].lower(): value for key, value in node.attrib.items()}
            key = attributes.get('key', attributes.get('name', ''))
            if re.fullmatch(_SECRET_KEY, key, re.I):
                value = attributes.get('value', ''.join(node.itertext()))
                if _literal_is_sensitive(value, literal=True):
                    return True
    return False


def contains_sensitive_configuration(text):
    """Bounded config-literal guard; ambiguous secret containers are withheld."""
    if not isinstance(text, str):
        return False
    variants, seen, processed = [text], set(), 0
    while variants and processed < 262144:
        normalized = variants.pop()
        if normalized in seen:
            continue
        seen.add(normalized)
        processed += len(normalized)
        try:
            document = json.loads(normalized)
        except RecursionError:
            return True
        except ValueError:
            document = None
        stack, nodes = [document], 0
        while stack and nodes < 2000:
            item = stack.pop()
            nodes += 1
            if isinstance(item, dict):
                for key, value in item.items():
                    if isinstance(key, str) and re.fullmatch(_SECRET_KEY, key, re.I):
                        if isinstance(value, str) and _literal_is_sensitive(value, literal=True):
                            return True
                        if isinstance(value, (dict, list)) and value or type(value) in (int, float):
                            return True
                    stack.append(value)
            elif isinstance(item, list):
                if len(item) > 2000:
                    return True
                stack.extend(item)
            elif isinstance(item, str) and item != normalized and any(mark in item for mark in (':', '=', '<')):
                variants.append(item)
        if stack:
            return True  # Incomplete bounded inspection cannot certify safety.
        if document is not None:
            continue  # Inspect decoded JSON values, not their escaped wrapper.
        for match in _CONFIG_ASSIGN.finditer(normalized):
            rest = normalized[match.end():]
            if rest.startswith(('\"\"\"', "'''", '`')):
                return True
            if rest.startswith(('{', '[')):
                if not rest.startswith(('{}', '[]')):
                    return True
            elif rest.startswith(('|', '>')):
                header_start = normalized.rfind('\n', 0, match.start()) + 1
                header = normalized[header_start:match.start()]
                indent = len(header) - len(header.lstrip(' \t'))
                block = []
                for line in rest.splitlines()[1:]:
                    if line.strip() and len(line) - len(line.lstrip(' \t')) <= indent:
                        break
                    if line.strip():
                        block.append(line.strip())
                if not block or _literal_is_sensitive('\n'.join(block), literal=True):
                    return True
            elif rest.startswith(('\n', '\r')):
                following = rest.lstrip().splitlines()[0] if rest.strip() else ''
                if _literal_is_sensitive(following):
                    return True
            elif _literal_is_sensitive(rest):
                return True
        if _xml_has_credentials(normalized):
            return True
        for match in _XML_SECRET_OPEN.finditer(normalized):
            for attribute in re.finditer(r'\b(?:value|text|data|content)\s*=\s*([\x27"])(.*?)\1', match[1], re.I):
                if _literal_is_sensitive(html.unescape(attribute[2]), literal=True):
                    return True
        for match in _XML_SECRET.finditer(normalized):
            if _literal_is_sensitive(_xml_text(match['body']), literal=True):
                return True
        for match in _XML_ENTRY.finditer(normalized):
            attributes = match[1] or match[3] or ''
            key = re.search(r'\b(?:key|name)\s*=\s*([\x27"])(.*?)\1', attributes, re.I)
            if not key or not re.fullmatch(_SECRET_KEY, html.unescape(key[2]), re.I):
                continue
            value = re.search(r'\bvalue\s*=\s*([\x27"])(.*?)\1', attributes, re.I)
            literal = value[2] if value else _xml_text(match[2] or '')
            if _literal_is_sensitive(literal, literal=True):
                return True
    return bool(variants)


def contains_sensitive_material(text):
    if not isinstance(text,str):return False
    for value in _disclosure_variants(text):
        # Explicit documentation placeholders carry no private value.
        stripped=_EXAMPLE_ASSIGNMENT.sub('<example>',value)
        if (bool(_MATERIAL.search(stripped)) or _has_token(stripped) or contains_known_secret(value)
                or contains_sensitive_configuration(value)):
            return True
    return False


def blocks_request(question):
    """Withhold actual protected material before persistence or model input.

    The contextual classifier decides whether a request seeks disclosure. Topic
    words cannot distinguish secure account use from revealing its credentials.
    File access and outgoing content retain their separate fixed boundaries.
    """
    return isinstance(question,str) and (question==WITHHELD or contains_sensitive_material(question))
