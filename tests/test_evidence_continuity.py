"""Shared continuity decisions distinguish absence from missing required proof."""
import hashlib
import json
from pathlib import Path
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.evidence_continuity import parent_evidence,memory_evidence


class ContinuityVectors(unittest.TestCase):
    def test_all_twenty_one_shared_vectors_and_checksum(self):
        path=ROOT/'apps/teams-assistant/evidence-continuity.contract.json'
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),
                         'eb97fa2a2ac0750747c26f870a9d37d5f70629873e966851dba1679d06e5aef7')
        contract=json.loads(path.read_text());self.assertEqual(len(contract['parent_vectors']),6)
        self.assertEqual(len(contract['memory_vectors']),15)
        for vector in contract['parent_vectors']:
            with self.subTest(vector=vector['id']):self.assertEqual(parent_evidence(**vector['facts']),vector['state'])
        for vector in contract['memory_vectors']:
            with self.subTest(vector=vector['id']):self.assertEqual(
                memory_evidence(vector['registry'],vector['pending'],vector['witness']),vector['state'])


if __name__=='__main__':unittest.main()
