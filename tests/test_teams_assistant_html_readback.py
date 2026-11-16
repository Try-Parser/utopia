"""Observed Graph serializer behavior, with no requests or credentials."""
import hashlib
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.engine import text_body


class HtmlReadbackTests(unittest.TestCase):
    def test_server_serialization_and_preformatted_vectors(self):
        raw = (ROOT / 'apps/teams-assistant/formatting.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         '55bcba339bcae327368e3a26d1317cb6ea8a81cbdc98139ba3fd8c424885e0f4')
        vectors = json.loads(raw)
        for vector in vectors['vectors']:
            with self.subTest(html=vector['html']):
                self.assertEqual(text_body({'body': {'contentType': 'html',
                                                     'content': vector['html']}}), vector['text'])


if __name__ == '__main__':
    unittest.main()
