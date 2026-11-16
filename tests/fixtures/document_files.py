"""Synthetic, minimal OpenXML/PDF fixtures; no user documents."""
import base64
import io
import zipfile

MIMES={'docx':'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
       'xlsx':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
       'pptx':'application/vnd.openxmlformats-officedocument.presentationml.presentation', 'pdf':'application/pdf'}
MARKER='PRIVATE_DOCUMENT_MARKER'


def office(kind, *, text=MARKER, extra=None):
    files={'[Content_Types].xml':'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>'}
    if kind=='docx': files['word/document.xml']=f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>'
    elif kind=='pptx':
        files['ppt/slides/slide1.xml']=f'<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:sld>'
        files['ppt/presentation.xml']='<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst></p:presentation>'
        files['ppt/_rels/presentation.xml.rels']='<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="slides/slide1.xml"/></Relationships>'
    elif kind=='xlsx':
        ns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'
        files['xl/workbook.xml']=f'<workbook xmlns="{ns}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Budget" sheetId="1" r:id="rId1"/></sheets></workbook>'
        files['xl/_rels/workbook.xml.rels']='<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>'
        files['xl/sharedStrings.xml']=f'<sst xmlns="{ns}"><si><t>{text}</t></si></sst>'
        files['xl/worksheets/sheet1.xml']=f'<worksheet xmlns="{ns}"><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1"><f>1+1</f><v>2</v></c></row></sheetData></worksheet>'
    files.update(extra or {})
    output=io.BytesIO()
    with zipfile.ZipFile(output,'w',compression=zipfile.ZIP_DEFLATED) as archive:
        for name,value in files.items(): archive.writestr(name,value)
    return output.getvalue()


def pdf(text=MARKER):
    """Genuine single-page PDF with text, offsets and standard Helvetica font."""
    content=f'BT /F1 12 Tf 30 100 Td ({text}) Tj ET'.encode('ascii')
    objects=[b'<< /Type /Catalog /Pages 2 0 R >>', b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
             b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>',
             b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',b'<< /Length '+str(len(content)).encode()+b' >>\nstream\n'+content+b'\nendstream']
    raw=bytearray(b'%PDF-1.4\n');offsets=[]
    for number,obj in enumerate(objects,1):
        offsets.append(len(raw));raw.extend(str(number).encode()+b' 0 obj\n'+obj+b'\nendobj\n')
    xref=len(raw);raw.extend(b'xref\n0 6\n0000000000 65535 f \n')
    for offset in offsets: raw.extend(f'{offset:010} 00000 n \n'.encode())
    raw.extend(f'trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode())
    return bytes(raw)


def attachment(kind,raw=None):
    return {'name':'sample.'+kind,'type':MIMES[kind],'data':base64.b64encode(raw if raw is not None else pdf() if kind=='pdf' else office(kind)).decode()}
