"""One-shot, bounded document text reader. Never runs Office or document code."""
import io
import json
import os
import re
import sys
import zipfile
import xml.etree.ElementTree as ET

MAX_INPUT = 1024 * 1024
MAX_TEXT = 65536
MAX_EXPANDED = 4 * 1024 * 1024
MAX_XML = 1024 * 1024
MIN_PDF_VERSION = (6, 21, 1)
NS = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main',
      'a': 'http://schemas.openxmlformats.org/drawingml/2006/main',
      's': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main',
      'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'}


class DocumentError(ValueError):
    pass


def limits():
    """Bound the untrusted parser in its own process on both supported OS families."""
    if os.name != 'nt':
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024,) * 2)
        resource.setrlimit(resource.RLIMIT_CPU, (4, 4))
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
        return
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [('process_time',ctypes.c_longlong),('job_time',ctypes.c_longlong),('flags',wintypes.DWORD),
                    ('minimum',ctypes.c_size_t),('maximum',ctypes.c_size_t),('active',wintypes.DWORD),
                    ('affinity',ctypes.c_size_t),('priority',wintypes.DWORD),('scheduling',wintypes.DWORD)]
    class Io(ctypes.Structure):
        _fields_ = [(name,ctypes.c_ulonglong) for name in ('read_ops','write_ops','other_ops','read_bytes','write_bytes','other_bytes')]
    class Extended(ctypes.Structure):
        _fields_ = [('basic',Basic),('io',Io),('process_memory',ctypes.c_size_t),('job_memory',ctypes.c_size_t),
                    ('peak_process_memory',ctypes.c_size_t),('peak_job_memory',ctypes.c_size_t)]
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.CreateJobObjectW.argtypes=[ctypes.c_void_p,wintypes.LPCWSTR];kernel.CreateJobObjectW.restype=wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes=[wintypes.HANDLE,ctypes.c_int,ctypes.c_void_p,wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes=[wintypes.HANDLE,wintypes.HANDLE]
    kernel.GetCurrentProcess.restype=wintypes.HANDLE
    handle=kernel.CreateJobObjectW(None,None)
    info=Extended();info.basic.flags=0x100 | 0x2;info.basic.process_time=4*10000000;info.process_memory=512*1024*1024
    if not handle or not kernel.SetInformationJobObject(handle,9,ctypes.byref(info),ctypes.sizeof(info)) or not kernel.AssignProcessToJobObject(handle,kernel.GetCurrentProcess()):
        raise DocumentError('Document reader resource limits are unavailable on this computer.')
    # Retain the job handle until process exit; closing it does not kill the reader.


def pdf_available():
    try:
        from importlib.metadata import version
        parts=tuple(int(part) for part in version('pypdf').split('.')[:3])
        return parts >= MIN_PDF_VERSION
    except Exception:
        return False


def bounded_text(text):
    if len(text.encode('utf-8')) > MAX_TEXT:
        raise DocumentError('This document contains too much text. Attach a shorter section (up to 64 KiB of extracted text).')
    if not text.strip():
        raise DocumentError('No readable text was found. For a scan or image-only document, attach screenshots or an OCR text version.')
    return text


def pdf(raw):
    if not pdf_available():
        raise DocumentError('PDF reading needs the optional document reader setup. Ask the person who set up Utopia.')
    from pypdf import PdfReader
    reader=PdfReader(io.BytesIO(raw),strict=True)
    if reader.is_encrypted:
        raise DocumentError('Password-protected PDFs cannot be read. Attach an unlocked copy.')
    if len(reader.pages)>30:
        raise DocumentError('Attach a PDF with at most 30 pages, or a shorter section.')
    parts=[];has_text=False
    for number,page in enumerate(reader.pages,1):
        text=page.extract_text();has_text=has_text or bool(text.strip())
        parts.append(f'Page {number}\n{text}')
        if sum(len(part.encode('utf-8')) for part in parts)>MAX_TEXT:
            raise DocumentError('This PDF contains too much text. Attach a shorter section.')
    # Page labels alone do not constitute extracted document content.
    if not has_text:
        raise DocumentError('No readable text was found. For a scanned PDF, attach screenshots or an OCR text version.')
    return bounded_text('\n\n'.join(parts))


def office(raw,kind):
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries=archive.infolist()
        if len(entries)>256 or sum(item.file_size for item in entries)>MAX_EXPANDED:
            raise DocumentError('This document expands beyond the supported limit. Attach a smaller section.')
        names=[item.filename for item in entries]
        if len(set(names))!=len(names) or any(item.flag_bits&1 or item.compress_type not in (zipfile.ZIP_STORED,zipfile.ZIP_DEFLATED) for item in entries):
            raise DocumentError('Encrypted or unsupported document archive.')
        if any('vbaproject' in name.lower() or '/embeddings/' in name.lower() for name in names):
            raise DocumentError('Embedded programs are not supported. Export a plain document or PDF.')
        def xml(name):
            info=archive.getinfo(name)
            if info.file_size>MAX_XML:
                raise DocumentError('This document section is too large to read.')
            with archive.open(info) as stream:
                data=stream.read(MAX_XML+1)
            if len(data)>MAX_XML:
                raise DocumentError('This document section is too large to read.')
            text=data.decode('utf-8-sig')
            if '<!DOCTYPE' in text.upper() or '<!ENTITY' in text.upper():
                raise DocumentError('Document XML declarations are unsupported.')
            return ET.fromstring(text)
        if '[Content_Types].xml' not in names:
            raise DocumentError('Not a supported Office document. Use DOCX, XLSX or PPTX.')
        parts=[]
        if kind=='docx':
            document=xml('word/document.xml')
            for paragraph in document.findall('.//w:p',NS):
                parts.append(''.join(node.text or '' for node in paragraph.findall('.//w:t',NS)))
        elif kind=='pptx':
            presentation=xml('ppt/presentation.xml')
            relations=xml('ppt/_rels/presentation.xml.rels')
            targets={node.attrib.get('Id'):node.attrib.get('Target','') for node in relations}
            slides=[]
            for node in presentation.findall('.//{http://schemas.openxmlformats.org/presentationml/2006/main}sldId'):
                target=targets.get(node.attrib.get('{'+NS['r']+'}id'))
                if not target or not re.fullmatch(r'(?:/ppt/)?slides/slide[0-9]+\.xml',target):
                    raise DocumentError('Unsupported presentation slide reference.')
                slides.append(target.lstrip('/') if target.startswith('/ppt/') else 'ppt/'+target)
            if not slides or len(slides)>50:
                raise DocumentError('Attach a presentation with 1–50 slides.')
            has_text=False
            for index,name in enumerate(slides,1):
                text='\n'.join(node.text or '' for node in xml(name).findall('.//a:t',NS));has_text=has_text or bool(text.strip())
                parts.append(f'Slide {index}\n'+text)
            if not has_text: return bounded_text('')
        else:
            workbook=xml('xl/workbook.xml')
            relationships=xml('xl/_rels/workbook.xml.rels')
            targets={node.attrib.get('Id'):node.attrib.get('Target','') for node in relationships}
            shared=[]
            if 'xl/sharedStrings.xml' in names:
                shared=[''.join(node.text or '' for node in item.findall('.//s:t',NS)) for item in xml('xl/sharedStrings.xml').findall('s:si',NS)]
            sheets=workbook.findall('s:sheets/s:sheet',NS)
            if not sheets or len(sheets)>20:
                raise DocumentError('Attach a workbook with 1–20 sheets.')
            cells=0;has_values=False
            for sheet in sheets:
                target=targets.get(sheet.attrib.get('{'+NS['r']+'}id'))
                if not target or not re.fullmatch(r'(?:/xl/)?worksheets/sheet[0-9]+\.xml',target):
                    raise DocumentError('Unsupported spreadsheet worksheet reference.')
                name=target.lstrip('/') if target.startswith('/xl/') else 'xl/'+target
                parts.append('Sheet: '+sheet.attrib.get('name','Untitled'))
                for row in xml(name).findall('.//s:sheetData/s:row',NS):
                    values=[]
                    for cell in row.findall('s:c',NS):
                        cells+=1
                        if cells>10000:
                            raise DocumentError('This workbook has too many cells. Attach a smaller table.')
                        value=cell.findtext('s:v','',NS);style=cell.attrib.get('t')
                        if style=='s':
                            if not value.isdigit() or int(value)>=len(shared): raise DocumentError('Invalid spreadsheet text reference.')
                            value=shared[int(value)]
                        elif style=='inlineStr': value=''.join(node.text or '' for node in cell.findall('.//s:t',NS))
                        formula=cell.findtext('s:f',None,NS)
                        has_values=has_values or bool(value.strip()) or formula is not None
                        values.append(f"{cell.attrib.get('r','?')}: "+(f'formula ={formula}; cached value {value or "unavailable"}' if formula is not None else value))
                    parts.append(' | '.join(values))
            if not has_values: return bounded_text('')
        return bounded_text('\n'.join(parts))


def main():
    try:
        limits()
        if sys.argv[1:] == ['--probe']:
            print(json.dumps({'pdf':pdf_available()}));return
        kind=sys.argv[1] if len(sys.argv)==2 else ''
        raw=sys.stdin.buffer.read(MAX_INPUT+1)
        if not raw or len(raw)>MAX_INPUT or kind not in ('pdf','docx','xlsx','pptx'):
            raise DocumentError('Invalid or oversized document.')
        text=pdf(raw) if kind=='pdf' else office(raw,kind)
        print(json.dumps({'text':text},ensure_ascii=True))
    except DocumentError as error:
        print(json.dumps({'error':str(error)},ensure_ascii=True))
    except Exception:
        print(json.dumps({'error':'This document could not be read. It may be damaged, encrypted, or in an unsupported format.'}))


if __name__=='__main__': main()
