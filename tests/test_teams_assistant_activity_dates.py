"""Calendar intent and follow-up provenance for local work history."""
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sys
import unittest
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.activity_dates import resolve_day,validate_day

class ActivityDateTests(unittest.TestCase):
    def vectors(self):
        raw=(ROOT/'apps/teams-assistant/activity-dates.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), '3e70ac29ec4ee2bd1555882b61cc8d9e857965171dcd8689a8cc54b50582d989')
        return json.loads(raw)
    def test_calendar_and_same_sender_followup_vectors(self):
        v=self.vectors();now=datetime.fromisoformat(v['clock'])
        for item in v['cases']:
            with self.subTest(item=item):
                self.assertEqual(resolve_day(item['question'],now,history=item.get('history',())),item['expected'])
    def test_bad_future_days_rejected_and_explicit_day_validated(self):
        v=self.vectors();now=datetime.fromisoformat(v['clock'])
        for day in v['invalid_days']:
            with self.subTest(day=day),self.assertRaises(ValueError):validate_day(day,now)
        self.assertEqual(resolve_day('generic history',now,explicit='2026-10-29'),'2026-10-29')
    def test_assistant_cannot_pin_date_and_current_question_clears_old_context(self):
        now=datetime.fromisoformat(self.vectors()['clock'])
        self.assertIsNone(resolve_day('Can you access session history?',now,history=[{'role':'assistant','content':'Yesterday was unavailable'}]))
        self.assertIsNone(resolve_day('What is the current status?',now,history=[{'role':'user','content':'DSM yesterday please'}]))

if __name__=='__main__':unittest.main()
