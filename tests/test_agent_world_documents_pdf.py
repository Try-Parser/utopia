"""Required optional-reader lane: run with the pinned PDF extra installed."""
import io
import sys
from pathlib import Path
import unittest
from test_agent_world_documents import files, live
import test_agent_world_live as live_tests


@unittest.skipUnless(live.attachments.document_formats() and 'pdf' in live.attachments.document_formats(), 'Optional PDF reader not installed; required extra lane installs it')
class PdfTests(unittest.TestCase):
    setUp=live_tests.LiveTests.setUp
    tearDown=live_tests.LiveTests.tearDown
    request=live_tests.LiveTests.request
    wait=live_tests.LiveTests.wait

    def test_genuine_pdf_text_reaches_both_native_providers(self):
        self.assertIn(files.MARKER,live.attachments.read_document(files.pdf(),'pdf'))
        fixtures=Path(__file__).parent/'fixtures'
        for provider in ('codex','claude'):
            manager=live.LiveQueue(self.workspace,self.root/provider,provider_commands={provider:[sys.executable,str(fixtures/f'fake_{provider}.py')]},discover_providers=False)
            self.managers.append(manager)
            job=manager.submit(self.request('DOCUMENT_CHECK',provider=provider,attachments=[files.attachment('pdf')]))
            self.assertEqual(self.wait(manager,job['id'])['status'],'completed')
            self.assertNotIn(files.MARKER,manager.history.read_text())

    def test_corrupt_encrypted_empty_and_excess_page_pdf_errors(self):
        from pypdf import PdfReader,PdfWriter
        blank=PdfWriter();blank.add_blank_page(width=100,height=100)
        many=PdfWriter()
        for _ in range(31): many.add_blank_page(width=100,height=100)
        encrypted=PdfWriter();encrypted.append(PdfReader(io.BytesIO(files.pdf())));encrypted.encrypt('synthetic-password')
        inputs=[(b'%PDF-1.4 broken','could not be read')]
        for writer,expected in ((blank,'scanned PDF'),(many,'30 pages'),(encrypted,'Password-protected')):
            buffer=io.BytesIO();writer.write(buffer);inputs.append((buffer.getvalue(),expected))
        for raw,expected in inputs:
            with self.subTest(expected=expected),self.assertRaisesRegex(live.attachments.DocumentReadError,expected):
                live.attachments.read_document(raw,'pdf')


if __name__=='__main__': unittest.main()
