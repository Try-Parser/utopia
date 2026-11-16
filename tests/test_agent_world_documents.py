"""Bounded Office document extraction and both offline native transports."""
import base64
import importlib.util
import json
from pathlib import Path
import os
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
import test_agent_world_live as live_tests

fixture_spec=importlib.util.spec_from_file_location('document_files',Path(__file__).parent/'fixtures/document_files.py')
files=importlib.util.module_from_spec(fixture_spec);fixture_spec.loader.exec_module(files)
live=live_tests.live


class DocumentTests(unittest.TestCase):
    setUp=live_tests.LiveTests.setUp
    tearDown=live_tests.LiveTests.tearDown
    request=live_tests.LiveTests.request
    wait=live_tests.LiveTests.wait
    manager=live_tests.LiveTests.manager

    def test_office_text_and_formula_extraction(self):
        for kind in ('docx','xlsx','pptx'):
            with self.subTest(kind=kind):
                text=live.attachments.read_document(files.office(kind),kind)
                self.assertIn(files.MARKER,text)
                if kind=='xlsx':
                    self.assertIn('Sheet: Budget',text)
                    self.assertIn('A1:',text)
                    self.assertIn('formula =1+1; cached value 2',text)

    def test_presentation_order_uses_slide_relationships(self):
        raw=files.office('pptx',text='First numbered file, second slide',extra={
            'ppt/slides/slide2.xml':'<a:p xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:r><a:t>Actual first slide</a:t></a:r></a:p>',
            'ppt/presentation.xml':'<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><p:sldIdLst><p:sldId r:id="two"/><p:sldId r:id="one"/></p:sldIdLst></p:presentation>',
            'ppt/_rels/presentation.xml.rels':'<Relationships><Relationship Id="one" Target="slides/slide1.xml"/><Relationship Id="two" Target="slides/slide2.xml"/></Relationships>'})
        text=live.attachments.read_document(raw,'pptx')
        self.assertTrue(text.startswith('Slide 1\nActual first slide'))

    def test_document_inputs_reach_both_native_providers_and_remain_private(self):
        fixtures=Path(__file__).parent/'fixtures'
        for provider in ('codex','claude'):
            manager=live.LiveQueue(self.workspace,self.root/provider,provider_commands={provider:[sys.executable,str(fixtures/f'fake_{provider}.py')]},discover_providers=False)
            self.managers.append(manager)
            request=self.request('DOCUMENT_CHECK',provider=provider,attachments=[files.attachment(kind) for kind in ('docx','xlsx','pptx')])
            job=manager.submit(request)
            self.assertEqual(self.wait(manager,job['id'])['status'],'completed')
            self.assertEqual(len(manager.view()['jobs'][0]['attachmentSummary']),3)
            for output in (json.dumps(manager.view()),manager.history.read_text()):
                self.assertNotIn(files.MARKER,output)
                self.assertNotIn(request['attachments'][0]['data'],output)
            self.assertEqual(manager.submit(request)['id'],job['id'])
            manager.close()
            self.assertFalse(manager.attachment_payloads)

    def test_broken_encrypted_xml_macro_and_expansion_errors_are_safe(self):
        malformed=[(b'PK\x03\x04broken','docx'),
                   (files.office('docx',extra={'word/document.xml':'<!DOCTYPE x [<!ENTITY e SYSTEM "file:///PRIVATE">]><x>&e;</x>'}),'docx'),
                   (files.office('docx',extra={'word/vbaProject.bin':b'not code to run'}),'docx'),
                   (files.office('docx',extra={'word/embeddings/embedded.bin':b'data'}),'docx'),
                   (files.office('docx',extra={'huge.txt':'x'*(4*1024*1024+1)}),'docx'),
                   (files.office('docx',text='x'*65537),'docx'),
                   (files.office('docx',text=''),'docx'),
                   (files.office('pptx',text=''),'pptx'),
                   (files.office('xlsx',extra={'xl/_rels/workbook.xml.rels':'<Relationships><Relationship Id="rId1" Target="https://evil.example/document.xml"/></Relationships>'}),'xlsx')]
        for raw,kind in malformed:
            with self.subTest(kind=kind,size=len(raw)), self.assertRaises(live.attachments.DocumentReadError) as error:
                live.attachments.read_document(raw,kind)
            self.assertNotIn('PRIVATE',str(error.exception))

    def test_document_failure_is_visible_before_provider_launch(self):
        manager=self.manager()
        with patch.object(manager.providers,'command',side_effect=AssertionError('Provider must not be launched')):
            job=manager.submit(self.request(attachments=[files.attachment('docx',b'PK\x03\x04broken')]))
            result=self.wait(manager,job['id'])
        self.assertEqual(result['status'],'failed')
        self.assertIn('document could not be read',result['result'])
        self.assertIn('no AI request was made',result['activity'])

    def test_real_reader_deadline_and_missing_reader_recovery(self):
        if os.name=='nt': self.skipTest('Executable fixture is for the Docker POSIX test environment')
        slow=self.root/'slow-reader'
        slow.write_text('#!/usr/bin/env python3\nimport sys,time\nsys.stdin.buffer.read()\ntime.sleep(60)\n')
        slow.chmod(0o700)
        with patch.object(live.attachments,'reader_python',return_value=str(slow)):
            start=time.monotonic()
            with self.assertRaisesRegex(live.attachments.DocumentReadError,'took too long'):
                live.attachments.read_document(files.office('docx'),'docx')
            self.assertLess(time.monotonic()-start,9)
        with patch.object(live.attachments,'reader_python',return_value=str(self.root/'missing-reader')):
            with self.assertRaisesRegex(live.attachments.DocumentReadError,'unavailable'):
                live.attachments.read_document(files.office('docx'),'docx')

    def test_mime_extension_and_binary_validation(self):
        for kind in ('docx','xlsx','pptx','pdf'):
            item=files.attachment(kind)
            self.assertEqual(live.attachments.validate([item])[1][0]['type'],files.MIMES[kind])
            for changed in ({**item,'name':'wrong.txt'},{**item,'data':base64.b64encode(b'wrong data').decode()}):
                with self.assertRaises(ValueError): live.attachments.validate([changed])


if __name__=='__main__': unittest.main()
