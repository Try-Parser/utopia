"""Related context preserves owner evidence and approved connected scope."""
import hashlib
import json
from pathlib import Path
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.knowledge import Source
from teams_assistant.work_context import linked_issue_keys, select_activity_context


class WorkContextContractTests(unittest.TestCase):
    def vectors(self):
        raw=(ROOT/'apps/teams-assistant/work-context.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), 'ab5f0f268d4ed918013166f3b8d181e9b43c9d2b4ded780bd65291aba6344255')
        return json.loads(raw)

    def test_linked_keys_come_only_from_genuine_reports_and_approved_projects(self):
        vectors=self.vectors()
        for case in vectors['linked_cases']:
            source=Source('example','Work: '+case['kind']+' 2026-10-30',case['text'],'',case['origin'])
            with self.subTest(case=case):
                self.assertEqual(linked_issue_keys([source],vectors['projects']),case['expected'])
        source=Source('many','Work: reported work 2026-10-30','ENG-1 ENG-2 ENG-3 ENG-4','','activity')
        self.assertEqual(linked_issue_keys([source],vectors['projects']),['ENG-1','ENG-2','ENG-3'])

    def test_context_reserves_ticket_room_without_displacing_both_owner_histories(self):
        def report(identity):
            return Source(identity,'Work: reported work 2026-10-30','Work activity','','activity')
        activity=[report('activity-codex'),report('activity-claude'),report('activity-extra'),
                  Source('activity-stage','Work: observed operation stage 2026-10-30','Command ended','','activity')]
        connected=[Source('jira-1','Ticket one','Current status','','jira'),
                   Source('jira-2','Ticket two','Current status','','jira')]
        self.assertEqual([s.id for s in select_activity_context(activity,connected)], self.vectors()['selection_order'])
        self.assertEqual([s.id for s in select_activity_context(activity,connected,limit=4)],
                         ['activity-codex','activity-claude','jira-1','jira-2'])


if __name__=='__main__':unittest.main()
