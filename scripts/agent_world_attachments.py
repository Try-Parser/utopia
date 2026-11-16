"""Bounded user-selected chat files. No upload store or arbitrary path access."""
import base64
import binascii
import hashlib
import json
from functools import lru_cache
import os
from pathlib import Path, PurePath
import struct
import subprocess
import sys

MAX_FILES = 4
MAX_TOTAL = 2 * 1024 * 1024
MAX_IMAGE = 1024 * 1024
MAX_TEXT = 64 * 1024
MAX_BODY = 3 * 1024 * 1024
TEXT_EXTENSIONS = {'.txt', '.md', '.csv', '.json', '.log', '.py', '.js', '.ts', '.jsx', '.tsx',
                   '.css', '.html', '.xml', '.yaml', '.yml', '.toml', '.sql', '.sh', '.ps1',
                   '.java', '.go', '.rs', '.c', '.h', '.cpp', '.cs', '.rb', '.php'}
DOCUMENT_TYPES = {'pdf':'application/pdf', 'docx':'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                  'xlsx':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                  'pptx':'application/vnd.openxmlformats-officedocument.presentationml.presentation'}
TEXT_EXTENSIONS.update({'.ini','.cfg','.conf','.env','.rst','.tex','.vue','.svelte','.kt','.swift','.bat','.r','.ipynb','.svg'})
ALL_TYPES = ('image/png', 'image/jpeg', 'text/plain', *DOCUMENT_TYPES.values())


class DocumentReadError(ValueError):
    pass


def reader_python():
    configured=os.environ.get('AGENT_WORLD_DOCUMENT_PYTHON')
    if configured:
        return configured
    private=Path.home()/'.agent-world'/'document-reader-v1'/('Scripts/python.exe' if os.name=='nt' else 'bin/python')
    return str(private) if private.is_file() else sys.executable


def read_document(raw, kind, *, probe=False):
    # No shell, document paths, inherited model credentials, or office applications.
    env={key:value for key,value in os.environ.items() if key.upper() in ('SYSTEMROOT','WINDIR','PATH','TEMP','TMP','LANG')}
    options={'input':raw,'stdout':subprocess.PIPE,'stderr':subprocess.DEVNULL,'timeout':6,'env':env}
    if os.name=='nt': options['creationflags']=subprocess.CREATE_NO_WINDOW
    try:
        result=subprocess.run([reader_python(),'-I',str(Path(__file__).with_name('agent_world_documents.py')),'--probe' if probe else kind],**options)
        if result.returncode or len(result.stdout)>MAX_TEXT*6+1024:
            raise ValueError()
        data=json.loads(result.stdout)
        if probe: return isinstance(data,dict) and data.get('pdf') is True
        if not isinstance(data,dict): raise ValueError()
        if set(data)=={'error'} and isinstance(data['error'],str) and len(data['error'])<=300:
            raise DocumentReadError(data['error'])
        if set(data)!={'text'} or not isinstance(data['text'],str) or not data['text'].strip() or len(data['text'].encode('utf-8'))>MAX_TEXT:
            raise ValueError()
        return data['text']
    except subprocess.TimeoutExpired:
        raise DocumentReadError('Document reading took too long. Attach a smaller section.') from None
    except DocumentReadError:
        raise
    except (OSError, json.JSONDecodeError, UnicodeError):
        if probe: return False
        raise DocumentReadError('The document reader is unavailable. Try a text copy or screenshot.') from None
    except ValueError:
        if probe: return False
        raise DocumentReadError('The document reader stopped or exceeded its limits. Try a smaller text copy or screenshot.') from None


@lru_cache(maxsize=1)
def document_formats():
    try:
        pdf_ready=read_document(b'', '', probe=True)
    except ValueError:
        pdf_ready=False
    return ['docx','xlsx','pptx', *(['pdf'] if pdf_ready else [])]


def image_size(raw, mime):
    if mime == 'image/png':
        if len(raw) < 45 or raw[:16] != b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR' or raw[-12:] != b'\x00\x00\x00\x00IEND\xaeB`\x82':
            raise ValueError('Invalid PNG image')
        return struct.unpack('>II', raw[16:24])
    if not raw.startswith(b'\xff\xd8') or not raw.endswith(b'\xff\xd9'):
        raise ValueError('Invalid JPEG image')
    offset = 2
    while offset + 4 <= len(raw):
        if raw[offset] != 255:
            break
        while offset < len(raw) and raw[offset] == 255:
            offset += 1
        if offset >= len(raw):
            break
        marker = raw[offset]
        offset += 1
        if marker in (0xd8, 0xd9) or 0xd0 <= marker <= 0xd7:
            continue
        size = int.from_bytes(raw[offset:offset + 2], 'big')
        if size < 2 or offset + size > len(raw):
            break
        if marker in (0xc0, 0xc1, 0xc2) and size >= 8:
            height, width = struct.unpack('>HH', raw[offset + 3:offset + 7])
            return width, height
        offset += size
    raise ValueError('Unsupported JPEG image')


def valid_name(name):
    return (isinstance(name, str) and 0 < len(name) <= 120 and name.strip() == name
            and name not in ('.', '..') and not any(c in '/\\:' or ord(c) < 32 or ord(c) == 127 for c in name))


def validate(items):
    if not isinstance(items, list) or len(items) > MAX_FILES:
        raise ValueError('Attach up to 4 files')
    clean, summary, total = [], [], 0
    for item in items:
        if not isinstance(item, dict) or set(item) != {'name', 'type', 'data'} or not valid_name(item['name']):
            raise ValueError('Invalid attachment name or fields')
        mime, encoded = item['type'], item['data']
        if mime not in ALL_TYPES or not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_IMAGE + 2) // 3):
            raise ValueError('Use images, PDF/DOCX/XLSX/PPTX documents, or UTF-8 text/code files')
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise ValueError('Invalid attachment encoding') from None
        if base64.b64encode(raw).decode('ascii') != encoded or not raw:
            raise ValueError('Invalid or empty attachment')
        limit = MAX_TEXT if mime == 'text/plain' else MAX_IMAGE
        if len(raw) > limit:
            raise ValueError('Images/documents must be at most 1 MiB; text/code files at most 64 KiB')
        if mime == 'text/plain':
            if PurePath(item['name']).suffix.lower() not in TEXT_EXTENSIONS:
                raise ValueError('Unsupported text/code file extension')
            try:
                text = raw.decode('utf-8-sig')
            except UnicodeDecodeError:
                raise ValueError('Text/code files must use UTF-8') from None
            if any(ord(c) < 32 and c not in '\t\r\n' for c in text):
                raise ValueError('Binary files cannot be attached as text')
        elif mime in DOCUMENT_TYPES.values():
            kind=next(key for key,value in DOCUMENT_TYPES.items() if value==mime)
            if PurePath(item['name']).suffix.lower()!='.'+kind:
                raise ValueError('Document name and format do not match')
            if kind=='pdf' and not raw.startswith(b'%PDF-') or kind!='pdf' and not raw.startswith(b'PK\x03\x04'):
                raise ValueError('Invalid document format')
        else:
            width, height = image_size(raw, mime)
            if not (0 < width <= 8192 and 0 < height <= 8192 and width * height <= 16000000):
                raise ValueError('Image dimensions exceed the supported limit')
        total += len(raw)
        if total > MAX_TOTAL:
            raise ValueError('Attachments must total at most 2 MiB')
        clean.append(dict(item))
        summary.append({'name': item['name'], 'type': mime, 'size': len(raw)})
    digest = hashlib.sha256(json.dumps(clean, ensure_ascii=True, separators=(',', ':'), sort_keys=True).encode()).hexdigest() if clean else ''
    return clean, summary, digest


def saved_summary(items, digest):
    """Validate persisted metadata without accepting content or filesystem paths."""
    if not isinstance(items, list) or len(items) > MAX_FILES or not isinstance(digest, str):
        raise ValueError('Invalid saved attachments')
    if (bool(items) != bool(digest) or digest and (len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest))):
        raise ValueError('Invalid saved attachment digest')
    for item in items:
        if (not isinstance(item, dict) or set(item) != {'name', 'type', 'size'} or not valid_name(item['name'])
                or item['type'] not in ALL_TYPES or type(item['size']) is not int
                or not 0 < item['size'] <= (MAX_TEXT if item['type'] == 'text/plain' else MAX_IMAGE)):
            raise ValueError('Invalid saved attachment metadata')
    if sum(i['size'] for i in items) > MAX_TOTAL:
        raise ValueError('Invalid saved attachment size')
    return items, digest
