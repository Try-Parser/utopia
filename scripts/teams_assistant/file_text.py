"""Text of an attached file: plain text and Word (.docx) only, bounded, never executed or opened in an app.

Nothing here touches the network. The text is screened like a message (a possible credential drops the whole file)
and rides one answer as attached_file_text; attached_payload re-checks it at every model boundary.
"""
import codecs
import io
import re
import zipfile
from xml.etree import ElementTree

from .privacy import PrivacyRegistryUnavailable, contains_known_secret, contains_sensitive_material

MAX_FILES = 2
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_CHARS = 20000
MAX_WORD_XML = 4 * 1024 * 1024
MAX_NAME = 200
SCREEN_WINDOW = 4096
SCREEN_OVERLAP = 1024
TEXT_SUFFIXES = ('.txt', '.md', '.csv', '.json', '.log')
WORD_SUFFIX = '.docx'
WORD_COMPRESSION = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
_WORD = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
_DECLARATIONS = re.compile(r'<!\s*(?:DOCTYPE|ENTITY)', re.I)
_ENCODING = re.compile(r'''\A\s*<\?xml[^>]*\bencoding\s*=\s*["']([^"']+)["']''')


class FileRefused(ValueError):
    """The file is not read; the reason never leaves the coordinator (no name, URL or content)."""


def supported(name):
    return isinstance(name, str) and name.lower().endswith(TEXT_SUFFIXES + (WORD_SUFFIX,))


def clean_name(name):
    if (not isinstance(name, str) or not name.strip() or len(name) > MAX_NAME
            or any(ord(c) < 32 or ord(c) == 127 for c in name)):
        raise FileRefused('invalid file name')
    return name.strip()


def _plain_text(data):
    """UTF-8 (BOM optional), or UTF-16 only with its BOM; strict decoding; NUL refused; never parsed as JSON."""
    try:
        if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            text = data.decode('utf-16')
        else:
            text = data.decode('utf-8-sig')
    except UnicodeError:
        raise FileRefused('not UTF-8 or UTF-16 text') from None
    if '\0' in text:
        raise FileRefused('binary content')
    return text


def _word_text(data):
    """w:t text of word/document.xml, one line per paragraph; any DTD or entity declaration is refused."""
    try:
        if not zipfile.is_zipfile(io.BytesIO(data)):
            raise FileRefused('not a Word document')
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            info = archive.getinfo('word/document.xml')
            if info.flag_bits & 0x1 or info.file_size > MAX_WORD_XML:
                raise FileRefused('encrypted or oversized Word document')
            if info.compress_type not in WORD_COMPRESSION:   # Only these bound their output; bzip2/LZMA do not.
                raise FileRefused('unsupported Word compression')
            with archive.open(info) as stream:
                xml = stream.read(MAX_WORD_XML + 1)   # Bounded even when the archive header understates the size.
    except (KeyError, zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, OSError, ValueError) as error:
        if isinstance(error, FileRefused):
            raise
        raise FileRefused('unreadable Word document') from None
    if len(xml) > MAX_WORD_XML:
        raise FileRefused('oversized Word document')
    try:
        decoded = xml.decode('utf-8')
    except UnicodeError:
        raise FileRefused('Word document is not UTF-8') from None
    declared = _ENCODING.match(decoded)
    if _DECLARATIONS.search(decoded) or declared and declared[1].lower().replace('_', '-') not in ('utf-8', 'utf8'):
        raise FileRefused('Word document declares a DTD, an entity or another encoding')
    lines, current = [], []
    try:
        for _, element in ElementTree.iterparse(io.BytesIO(xml), events=('end',)):
            if element.tag == _WORD + 't':
                current.append(element.text or '')
            elif element.tag == _WORD + 'p':
                lines.append(''.join(current))
                current = []
                element.clear()
    except ElementTree.ParseError:
        raise FileRefused('malformed Word document') from None
    return '\n'.join(lines + ([''.join(current)] if current else []))


def extract(name, data):
    """The file's text, or FileRefused. data is at most MAX_FILE_BYTES (the caller refuses anything larger)."""
    if not isinstance(data, bytes) or len(data) > MAX_FILE_BYTES:
        raise FileRefused('oversized file')
    lowered = clean_name(name).lower()
    if lowered.endswith(TEXT_SUFFIXES):
        return _plain_text(data)
    if lowered.endswith(WORD_SUFFIX):
        return _word_text(data)
    raise FileRefused('unsupported file type')


def _windows(text):
    """Overlapping slices: the message-sized checks stay fast on a crafted 20,000 characters (some are quadratic)."""
    if len(text) <= SCREEN_WINDOW:
        yield text
        return
    for start in range(0, len(text) - SCREEN_OVERLAP, SCREEN_WINDOW - SCREEN_OVERLAP):
        yield text[start:start + SCREEN_WINDOW]


def screened(name, text):
    """True when the name or text may hold a credential or owner secret: the whole file is dropped, never redacted.

    The text is checked in overlapping windows; residual: a credential-bearing construct longer than the overlap that
    straddles a window edge. An inspection that exceeds the privacy module's own bounds also drops the file.
    """
    try:
        return any(contains_sensitive_material(value) or contains_known_secret(value)
                   for value in (name, *_windows(text)))
    except PrivacyRegistryUnavailable:
        return True


def attached_payload(files, error):
    """{'attached_file_text': [{name, text}]} for a model payload, or {}; error is the caller's refusal class."""
    if not files:
        return {}
    if not isinstance(files, (list, tuple)) or len(files) > MAX_FILES:
        raise error('Invalid attached file text.')
    clean, total = [], 0
    for item in files:
        if not isinstance(item, dict) or set(item) != {'name', 'text'} or not isinstance(item['text'], str):
            raise error('Invalid attached file text.')
        try:
            name = clean_name(item['name'])
        except FileRefused:
            raise error('Invalid attached file text.') from None
        total += len(item['text'])
        if total > MAX_TOTAL_CHARS or '\0' in item['text']:
            raise error('Attached file text is outside its limits.')
        if screened(name, item['text']):
            raise error('Attached file text contained possible credentials.')
        clean.append({'name': name, 'text': item['text']})
    return {'attached_file_text': clean}
