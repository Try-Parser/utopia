"""Owner-scoped Atlassian writes: only the owner's own row/section changes, nothing is removed."""
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
import urllib.parse
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.action_state import ActionSession, ActionStateError
from teams_assistant.atlassian_actions import (AtlassianActionError, AtlassianActions, ConflictError, Requester,
                                               _Document, owner_procedures, receipt_fields, receipt_supports,
                                               teams_message_link, to_adf, to_storage)
from teams_assistant.capabilities import tools_for, DEFAULT_TOOLS
from teams_assistant.investigation import Investigation
from teams_assistant.knowledge import Knowledge, Source

BASE = 'https://example.atlassian.net'
OWNER = '557058:owner-account'
MORGAN = '557058:morgan-account'
JQL = 'https://example.atlassian.net/issues/?jql=Sprint%20%3D%20%2221%22%20AND%20assignee%3DOWNER'


def mention(account):
    return f'<p> <ac:link><ri:user ri:account-id="{account}" /></ac:link> </p>'


def task(text):
    return (f'<ac:task-list ac:task-list-id="t"><ac:task><ac:task-id>1</ac:task-id><ac:task-status>incomplete</ac:task-status>'
            f'<ac:task-body>{text}</ac:task-body></ac:task></ac:task-list>')


HEADER = ('<tr><th><p><strong>Team</strong></p></th><th><p><strong>Member</strong></p></th><th><p>Delivered</p></th>'
          '<th><p>Contribution</p></th><th><p>Reflection (Optional)</p></th><th><p>Kudos (Optional)</p></th>'
          '<th><p>Problems Encountered, Improvement Suggestions</p></th><th><p>Action Points</p></th></tr>')
OWNER_ROW = ('<tr ac:local-id="r1"><td><p>T2</p></td><td>' + mention(OWNER) + '</td>'
             f'<td><p><strong>Deliverables:</strong> <br /><a href="{JQL}">{JQL}</a></p></td>'
             '<td><p>Reviewed PRs</p></td><td><p /></td><td><p /></td><td><p /></td><td>' + task('') + '</td></tr>')
MORGAN_ROW = ('<tr ac:local-id="r2"><td><p>T2</p></td><td>' + mention(MORGAN) + '</td>'
              '<td><p>Prod overlap support</p></td><td><p /></td><td><p /></td><td><p>Thanks team &amp; QA</p></td>'
              '<td><p /></td><td>' + task('Keep DSM') + '</td></tr>')
RETRO = ('<ac:structured-macro ac:name="info"><ac:rich-text-body><p>Fill in your row before the meeting.</p></ac:rich-text-body></ac:structured-macro>'
         '<table data-layout="default"><colgroup><col /><col /></colgroup><tbody>' + HEADER + OWNER_ROW + MORGAN_ROW + '</tbody></table>'
         '<h2>Alex Rivera</h2><p>Owner notes.</p><h2>Morgan Blake</h2><p>Morgan text.</p>'
         '<h2>Kudos to Alex Rivera</h2><p>Thanks!</p>')


class FakeAtlassian:
    """In-memory Confluence/Jira; records every write, performs no network calls."""
    def __init__(self, storage=RETRO, *, creator=MORGAN, version=11):
        self.pages = {'5087854607': {'storage': storage, 'version': version, 'creator': creator, 'title': 'Retro Nov 3',
                                     'space': 'TV', 'operations': [('update', 'page'), ('create', 'page')]}}
        self.writes, self.comments = [], []
        self.on_put = None
        self.put_status = 200

    def get(self, url, headers, max_bytes):
        assert headers['Authorization'] == 'Basic fixture'
        parts = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qs(parts.query)
        if parts.path == '/wiki/rest/api/user/current':
            return {'accountId': OWNER, 'displayName': 'Alex Rivera'}
        if parts.path == '/wiki/rest/api/user':
            return {'displayName': {OWNER: 'Alex Rivera', MORGAN: 'Morgan Blake'}.get(query['accountId'][0], 'Someone')}
        if parts.path.startswith('/wiki/rest/api/content/'):
            identifier = parts.path.rsplit('/', 1)[-1]
            page = self.pages[identifier]
            return {'id': identifier, 'type': 'page', 'status': 'current', 'title': page['title'],
                    'space': {'key': page['space']}, 'version': {'number': page['version']},
                    'history': {'createdBy': {'accountId': page['creator']}},
                    'operations': [{'operation': a, 'targetType': b} for a, b in page['operations']],
                    'body': {'storage': {'value': page['storage'], 'representation': 'storage'}}}
        if parts.path.startswith('/rest/api/3/issue/'):
            key = parts.path.rsplit('/', 1)[-1]
            return {'key': key, 'fields': {'summary': 'Copilot follow-up'}}
        raise ValueError('unexpected GET ' + parts.path)

    def write(self, method, url, headers, payload, max_bytes):
        assert headers['Content-Type'] == 'application/json'
        path = urllib.parse.urlsplit(url).path
        self.writes.append((method, path, payload))
        if method == 'PUT':
            identifier = path.rsplit('/', 1)[-1]
            page = self.pages[identifier]
            if self.put_status != 200:
                return self.put_status, {}
            if payload['version']['number'] != page['version'] + 1:
                return 409, {}
            page['storage'] = payload['body']['storage']['value']
            page['version'] = payload['version']['number']
            if self.on_put:
                self.on_put(page)
            return 200, {'id': identifier, 'version': {'number': page['version']}}
        if path == '/wiki/rest/api/content':
            self.pages['99'] = {'storage': payload['body']['storage']['value'], 'version': 1, 'creator': OWNER,
                                'title': payload['title'], 'space': payload['space']['key'], 'operations': []}
            return 200, {'id': '99', 'version': {'number': 1}}
        if path.endswith('/comment'):
            self.comments.append(payload)
            return 201, {'id': '1234'}
        raise ValueError('unexpected write ' + path)


class AtlassianFixture(unittest.TestCase):
    def setUp(self):
        self.private = tempfile.TemporaryDirectory()
        self.addCleanup(self.private.cleanup)
        self.remote = FakeAtlassian()
        self.session = ActionSession(Path(self.private.name), 'teams-message-1')

    def knowledge(self, **atlassian):
        knowledge = Knowledge({'atlassian': {'base_url': BASE, 'env_file': 'unused', 'projects': ['ENG'], 'spaces': ['TV'], **atlassian}},
                              transport=self.remote.get)
        knowledge._credentials = lambda: (BASE, {'Authorization': 'Basic fixture', 'Accept': 'application/json'})
        return knowledge

    def actions(self, *, requester=None, **atlassian):
        requester = requester if requester is not None else Requester('Sam Patel', 'https://teams.microsoft.com/l/message/19%3Achat/171')
        return AtlassianActions(self.knowledge(**atlassian), session=self.session, requester=requester, writer=self.remote.write)

    def page(self):
        return self.remote.pages['5087854607']

    def rows(self, storage):
        document = _Document(storage)
        return [storage[row.start:row.end] for row in document.rows(document.tables[0])]


class StructureTests(AtlassianFixture):
    def test_view_marks_owner_row_seeded_cells_empty_cells_and_owner_only_columns(self):
        source = self.actions().read_page(BASE + '/wiki/spaces/TV/pages/5087854607/Retro')
        view = json.loads(source.text.split('\n', 1)[1])
        self.assertEqual(view['page']['version'], 11)
        self.assertFalse(view['page']['owner_created'])
        rows = view['tables'][0]['rows']
        self.assertEqual([row['owner_row'] for row in rows], [False, True, False])
        self.assertEqual([row['editable'] for row in rows], [False, True, False])
        owner = rows[1]['cells']
        self.assertEqual(owner[1]['mentions'], ['Alex Rivera'])
        self.assertEqual(owner[2]['seeded'], ['link'])
        self.assertTrue(owner[4]['empty'])
        self.assertTrue(owner[6]['owner_only_column'] and owner[7]['owner_only_column'])
        self.assertEqual(owner[7]['seeded'], ['task'])
        self.assertNotIn('incomplete', owner[7]['text'])
        self.assertTrue(rows[2]['cells'][3]['empty'])
        self.assertEqual([item['owner_section'] for item in view['headings']], [True, False, False])
        self.assertEqual(self.remote.writes, [])

    def test_malformed_storage_fails_closed(self):
        for storage in ('<p>open', '<p></td>', '<p>a < b</p>'):
            with self.assertRaises(AtlassianActionError):
                _Document(storage)


class OwnerOnlyRuleTests(AtlassianFixture):
    def update(self, *operations, base_version=11, **options):
        return self.actions(**options).update_page('5087854607', base_version, list(operations))

    def test_fills_owner_empty_cell_and_every_other_row_stays_byte_identical(self):
        before = self.rows(self.page()['storage'])
        receipt = self.update({'op': 'set_table_cell', 'table_index': 0, 'row_index': 1, 'col_index': 4,
                               'content': 'Learned to split large releases.'})
        after = self.rows(self.page()['storage'])
        self.assertEqual(after[0], before[0])
        self.assertEqual(after[2], before[2])
        self.assertIn('Learned to split large releases.', after[1])
        self.assertEqual(self.page()['version'], 12)
        method, _path, payload = self.remote.writes[0]
        self.assertEqual(method, 'PUT')
        self.assertEqual(payload['version']['message'],
                         'Requested by Sam Patel via Teams (https://teams.microsoft.com/l/message/19%3Achat/171)')
        fields = receipt_fields(receipt)
        self.assertEqual(fields['kind'], 'confluence_update')
        self.assertEqual(fields['target'], 'confluence page 5087854607')
        self.assertEqual(fields['version'], '12')
        self.assertEqual(fields['verified'], 'rows_identical')
        self.assertTrue(fields['attribution'].startswith('Requested by Sam Patel'))
        self.assertEqual([item.id for item in self.session.receipts], [receipt.id])
        self.assertEqual(receipt.url, BASE + '/wiki/spaces/TV/pages/5087854607')
        # Outside the owner row, the page is byte-identical.
        self.assertEqual(self.page()['storage'].replace(after[1], ''), RETRO.replace(before[1], ''))

    def test_other_members_rows_are_refused_even_when_empty(self):
        for column in (3, 4):
            with self.assertRaisesRegex(AtlassianActionError, "not the owner's row"):
                self.update({'op': 'set_table_cell', 'table_index': 0, 'row_index': 2, 'col_index': column, 'content': 'x'})
            with self.assertRaisesRegex(AtlassianActionError, "not the owner's row"):
                self.update({'op': 'append_to_cell', 'table_index': 0, 'row_index': 2, 'col_index': column, 'content': 'x'})
        with self.assertRaises(AtlassianActionError):
            self.update({'op': 'set_table_cell', 'table_index': 0, 'row_index': 0, 'col_index': 4, 'content': 'header'})
        with self.assertRaises(AtlassianActionError):
            self.update({'op': 'insert_table_row', 'table_index': 0, 'after_row': 1, 'cells': ['T2', 'me']})
        for heading in (1, 2):
            with self.assertRaisesRegex(AtlassianActionError, "not the owner's"):
                self.update({'op': 'append_section', 'after_heading': heading, 'content': 'x'})
        self.assertEqual(self.remote.writes, [])
        self.assertEqual(self.page()['storage'], RETRO)

    def test_requester_row_is_not_editable_by_name_alone(self):
        requester = Requester('Morgan Blake', '')
        with self.assertRaises(AtlassianActionError):
            self.update({'op': 'set_table_cell', 'table_index': 0, 'row_index': 2, 'col_index': 3, 'content': 'x'}, requester=requester)
        self.assertEqual(self.remote.writes, [])

    def test_seeded_jql_links_and_task_macros_are_kept_by_appending(self):
        with self.assertRaisesRegex(AtlassianActionError, 'append_to_cell'):
            self.update({'op': 'set_table_cell', 'table_index': 0, 'row_index': 1, 'col_index': 2, 'content': 'Replaced'})
        self.update({'op': 'append_to_cell', 'table_index': 0, 'row_index': 1, 'col_index': 2,
                     'content': '**Other deliverables:**\n- Shared settings page (ENG-1189)'})
        storage = self.page()['storage']
        self.assertIn(f'<a href="{JQL}">{JQL}</a>', storage)
        self.assertIn('<strong>Deliverables:</strong>', storage)
        self.assertIn('<p><strong>Other deliverables:</strong></p><ul><li><p>Shared settings page (ENG-1189)</p></li></ul>', storage)
        self.assertEqual(storage.count('<ac:task-list'), 2)

    def test_owner_row_text_cell_may_be_replaced(self):
        self.update({'op': 'set_table_cell', 'table_index': 0, 'row_index': 1, 'col_index': 3, 'content': 'Reviewed 12 PRs'})
        row = self.rows(self.page()['storage'])[1]
        self.assertIn('Reviewed 12 PRs', row)
        self.assertNotIn('Reviewed PRs<', row)

    def test_problems_and_action_points_default_to_empty_unless_the_owner_supplies_them(self):
        for column in (6, 7):
            for op in ('set_table_cell', 'append_to_cell'):
                with self.assertRaisesRegex(AtlassianActionError, 'filled only by the owner'):
                    self.update({'op': op, 'table_index': 0, 'row_index': 1, 'col_index': column, 'content': 'Inferred guess'})
        self.assertEqual(self.remote.writes, [])
        self.update({'op': 'set_table_cell', 'table_index': 0, 'row_index': 1, 'col_index': 6, 'content': 'His own words'},
                    requester=Requester('Alex Rivera', '', is_owner=True))
        self.assertIn('His own words', self.page()['storage'])

    def test_retro_default_fill_of_four_columns_in_one_version(self):
        operations = [{'op': 'append_to_cell', 'table_index': 0, 'row_index': 1, 'col_index': 2, 'content': 'Shipped M5'},
                      {'op': 'append_to_cell', 'table_index': 0, 'row_index': 1, 'col_index': 3, 'content': 'Assessed tickets'},
                      {'op': 'set_table_cell', 'table_index': 0, 'row_index': 1, 'col_index': 4, 'content': 'Learned X'},
                      {'op': 'set_table_cell', 'table_index': 0, 'row_index': 1, 'col_index': 5, 'content': 'Thanks QA'}]
        receipt = self.update(*operations)
        self.assertEqual(len(self.remote.writes), 1)
        self.assertEqual(receipt_fields(receipt)['verified'], 'rows_identical')
        view = json.loads(self.actions().read_page('5087854607').text.split('\n', 1)[1])
        owner = view['tables'][0]['rows'][1]['cells']
        self.assertTrue(owner[6]['empty'])
        self.assertEqual(owner[7]['text'], '')

    def test_owner_section_append_only_changes_that_section(self):
        self.update({'op': 'append_section', 'after_heading': 0, 'content': 'Added note.'})
        storage = self.page()['storage']
        self.assertIn('<p>Owner notes.</p><p>Added note.</p><h2>Morgan Blake</h2><p>Morgan text.</p>', storage)

    def test_post_write_diff_alarms_when_another_row_is_not_byte_identical(self):
        self.remote.on_put = lambda page: page.update(storage=page['storage'].replace('Prod overlap support', 'Prod overlap'))
        with tempfile.TemporaryDirectory() as private:
            knowledge = self.knowledge()
            knowledge.action_state = Path(private)
            knowledge.atlassian_writer = self.remote.write
            knowledge.bind_requester('message-2', 'Sam Patel', '')
            broker = Investigation(knowledge)
            broker.bind_request('Please fill in the retro page', 'message-2')
            result = broker._call('update_confluence_page', {'page': '5087854607', 'base_version': 11, 'operations': [
                {'op': 'set_table_cell', 'table_index': 0, 'row_index': 1, 'col_index': 4, 'content': 'Learned'}]})
        payload = json.loads(result['content'][0]['text'])
        self.assertIn('alarm', payload)
        fields = receipt_fields(Source(**payload['sources'][0]))
        self.assertTrue(fields['verified'].startswith('ALARM'))
        self.assertIn('non-owner table row', fields['verified'])

    def test_removing_other_content_is_rejected_before_any_write(self):
        actions = self.actions()
        owner = actions.owner()
        before = _Document(RETRO)
        removed = _Document(RETRO.replace('<p>Thanks team &amp; QA</p>', '<p />'))
        self.assertTrue(actions._guard_shared(before, removed, owner, False))
        owner_page = actions._guard_shared(before, _Document(RETRO.replace('<p>Morgan text.</p>', '')), owner, True)
        self.assertEqual(owner_page, ['existing page content would be missing'])
        self.assertEqual(actions._guard_shared(before, before, owner, False), [])

    def test_owner_created_page_accepts_new_rows_and_keeps_existing_content(self):
        self.remote.pages['5087854607']['creator'] = OWNER
        self.update({'op': 'insert_table_row', 'table_index': 0, 'after_row': 2, 'cells': ['T2', 'Casey', 'Fixed <b>things</b>']})
        storage = self.page()['storage']
        self.assertIn('<tr><td><p>T2</p></td><td><p>Casey</p></td><td><p>Fixed &lt;b&gt;things&lt;/b&gt;</p></td><td><p></p></td>', storage)
        self.assertIn(MORGAN_ROW, storage)

    def test_owner_created_page_still_keeps_other_members_rows_and_named_sections_read_only(self):
        self.remote.pages['5087854607']['creator'] = OWNER
        for op in ('set_table_cell', 'append_to_cell'):
            with self.assertRaisesRegex(AtlassianActionError, "not the owner's row"):
                self.update({'op': op, 'table_index': 0, 'row_index': 2, 'col_index': 3, 'content': 'x'})
        with self.assertRaisesRegex(AtlassianActionError, "not the owner's"):
            self.update({'op': 'append_section', 'after_heading': 1, 'content': 'x'})
        self.assertEqual(self.remote.writes, [])
        view = json.loads(self.actions().read_page('5087854607').text.split('\n', 1)[1])
        self.assertEqual([row['editable'] for row in view['tables'][0]['rows']], [False, True, False])
        # Headings he authored on his own page (not exactly another person) are his sections.
        self.assertEqual([item['owner_section'] for item in view['headings']], [True, False, True])
        self.update({'op': 'append_section', 'after_heading': 2, 'content': 'More thanks.'})
        self.assertIn('<p>Thanks!</p><p>More thanks.</p>', self.page()['storage'])


class OwnerIdentityTests(AtlassianFixture):
    def table(self, header, member):
        return ('<table><tbody><tr><th><p>Team</p></th><th><p>' + header + '</p></th><th><p>Notes</p></th></tr>'
                '<tr><td><p>T2</p></td><td>' + member + '</td><td><p /></td></tr></tbody></table>')

    def owner_rows(self, storage):
        actions = self.actions()
        return list(actions._owner_rows(_Document(storage), actions.owner()))

    def test_member_cell_must_be_exactly_his_mention_or_full_name(self):
        self.assertEqual(self.owner_rows(self.table('Member', mention(OWNER))), [(0, 1)])
        self.assertEqual(self.owner_rows(self.table('Team Member', '<p>alex  rivera</p>')), [(0, 1)])
        for member in ('<p>Sam &amp; Alex Rivera</p>', '<p>' + mention(OWNER)[3:-4] + ' &amp; Sam</p>',
                       mention(OWNER) + mention(MORGAN), '<p>Alex</p>', '<p>Alex Rivera (QA)</p>', mention(MORGAN)):
            self.assertEqual(self.owner_rows(self.table('Member', member)), [], member)

    def test_owner_or_who_columns_are_not_member_columns(self):
        for header in ('Owner', 'Who', 'Assignee', 'Developer', 'Member notes'):
            self.assertEqual(self.owner_rows(self.table(header, mention(OWNER))), [], header)

    def test_heading_is_his_only_when_exactly_his_name_or_mention(self):
        actions = self.actions()
        owner = actions.owner()
        storage = ('<h2>Alex Rivera</h2><h2><ac:link><ri:user ri:account-id="' + OWNER + '" /></ac:link></h2>'
                   '<h2>Kudos to Alex Rivera</h2><h2>Alex Rivera and Sam</h2><h2>Alex</h2>')
        self.assertEqual(list(actions._owner_sections(_Document(storage), owner)), [0, 1])


class ConcurrencyTests(AtlassianFixture):
    def test_stale_base_version_writes_nothing(self):
        with self.assertRaisesRegex(ConflictError, 'version 11, not 10'):
            self.actions().update_page('5087854607', 10, [{'op': 'append_to_cell', 'table_index': 0, 'row_index': 1, 'col_index': 3, 'content': 'x'}])
        self.assertEqual(self.remote.writes, [])

    def test_http_409_is_reported_with_the_current_version_and_recorded_as_failed(self):
        self.remote.put_status = 409
        with self.assertRaisesRegex(ConflictError, 'version 11'):
            self.actions().update_page('5087854607', 11, [{'op': 'append_to_cell', 'table_index': 0, 'row_index': 1, 'col_index': 3, 'content': 'x'}])
        status = self.session.status()
        self.assertEqual((status['failed'], status['completed'], status['held']), (1, 0, 0))
        self.assertEqual(self.page()['storage'], RETRO)

    def test_unknown_outcome_is_held_and_never_replayed(self):
        def broken(*_args):
            raise OSError('connection reset')
        actions = AtlassianActions(self.knowledge(), session=self.session, requester=Requester('Sam', ''), writer=broken)
        with self.assertRaisesRegex(AtlassianActionError, 'outcome is unknown'):
            actions.update_page('5087854607', 11, [{'op': 'append_to_cell', 'table_index': 0, 'row_index': 1, 'col_index': 3, 'content': 'x'}])
        self.assertEqual(self.session.status()['held'], 1)
        with self.assertRaises(AtlassianActionError):
            actions.update_page('5087854607', 11, [{'op': 'append_to_cell', 'table_index': 0, 'row_index': 1, 'col_index': 3, 'content': 'x'}])


class ContentSafetyTests(AtlassianFixture):
    def test_storage_escapes_markup_and_allows_only_https_links(self):
        storage = to_storage('<script>alert(1)</script> </td></tr><tr><td>x\n'
                             '[click](javascript:alert(1)) [ok](https://example.com/a?b=1&c=2) **bold** http://plain.example\n\n'
                             '- item "quoted"\n1. first')
        self.assertNotIn('<script', storage)
        self.assertNotIn('</td>', storage)
        self.assertNotIn('href="javascript', storage)
        self.assertNotIn('href="http://', storage)
        self.assertIn('<a href="https://example.com/a?b=1&amp;c=2">ok</a>', storage)
        self.assertIn('<strong>bold</strong>', storage)
        self.assertIn('<ul><li><p>item &quot;quoted&quot;</p></li></ul><ol><li><p>first</p></li></ol>', storage)
        _Document(storage)
        self.assertEqual(to_adf('see https://example.com/x.', 'Requested by A via Teams')['content'][1]['content'][1],
                         {'type': 'text', 'text': 'https://example.com/x', 'marks': [{'type': 'link', 'attrs': {'href': 'https://example.com/x'}}]})

    def test_injected_cell_markup_cannot_escape_the_owner_cell(self):
        self.actions().update_page('5087854607', 11, [{'op': 'set_table_cell', 'table_index': 0, 'row_index': 1, 'col_index': 4,
                                                       'content': '</p></td></tr><tr><td><ac:structured-macro ac:name="html">'}])
        storage = self.page()['storage']
        self.assertEqual(len(self.rows(storage)), 3)
        self.assertNotIn('ac:name="html"', storage)

    def test_credentials_and_control_characters_are_refused_before_writing(self):
        for content in ('api_key = sk-' + 'abcdefghijklmnopqrstuvwxyz123456', 'password: hunter2hunter2', 'bad\x00byte', ''):
            with self.assertRaises(AtlassianActionError):
                self.actions().update_page('5087854607', 11, [{'op': 'set_table_cell', 'table_index': 0, 'row_index': 1,
                                                               'col_index': 4, 'content': content}])
            with self.assertRaises(AtlassianActionError):
                self.actions().add_jira_comment('ENG-1', content)
        self.assertEqual(self.remote.writes, [])

    def test_writes_require_a_trusted_requester_and_an_active_ledger(self):
        with self.assertRaisesRegex(AtlassianActionError, 'requester identity'):
            AtlassianActions(self.knowledge(), session=self.session, requester=None, writer=self.remote.write).add_jira_comment('ENG-1', 'hi')
        with self.assertRaisesRegex(AtlassianActionError, 'already attempted'):
            AtlassianActions(self.knowledge(), session=None, requester=Requester('Sam'), writer=self.remote.write).add_jira_comment('ENG-1', 'hi')
        self.assertEqual(self.remote.writes, [])

    def test_unsupported_operation_fields_and_foreign_hosts_are_refused(self):
        with self.assertRaisesRegex(AtlassianActionError, 'Unsupported fields'):
            self.actions().update_page('5087854607', 11, [{'op': 'append_section', 'after_heading': 0, 'content': 'x', 'raw': '<p/>'}])
        with self.assertRaisesRegex(AtlassianActionError, 'configured Atlassian site'):
            self.actions().read_page('https://evil.example/wiki/spaces/TV/pages/5087854607')


class JiraAndCreateTests(AtlassianFixture):
    def test_jira_comment_is_adf_with_attribution_first_and_a_receipt(self):
        receipt = self.actions().add_jira_comment('eng-123', 'QA passed on stage1.\n- see https://example.com/run')
        body = self.remote.comments[0]['body']
        self.assertEqual(body['content'][0]['content'][0]['text'].split(' (')[0], 'Requested by Sam Patel via Teams')
        self.assertEqual(body['content'][2]['type'], 'bulletList')
        fields = receipt_fields(receipt)
        self.assertEqual((fields['kind'], fields['target']), ('jira_comment', 'ENG-123'))
        self.assertEqual(receipt.url, BASE + '/browse/ENG-123?focusedCommentId=1234')

    def test_jira_project_allowlist(self):
        with self.assertRaisesRegex(AtlassianActionError, 'allowlist'):
            self.actions().add_jira_comment('HR-1', 'hello')
        self.assertEqual(self.remote.writes, [])

    def test_create_page_in_allowed_space_with_attribution(self):
        receipt = self.actions().create_page('TV', '5087854607', 'Retro notes', 'Agenda:\n- wins')
        method, path, payload = self.remote.writes[0]
        self.assertEqual((method, path), ('POST', '/wiki/rest/api/content'))
        self.assertEqual(payload['ancestors'], [{'id': '5087854607'}])
        self.assertTrue(payload['version']['message'].startswith('Requested by Sam Patel via Teams'))
        self.assertEqual(receipt_fields(receipt)['kind'], 'confluence_create')
        with self.assertRaisesRegex(AtlassianActionError, 'allowlist'):
            self.actions().create_page('HR', '5087854607', 'x', 'y')


class ReceiptTests(AtlassianFixture):
    def test_receipt_supports_only_matching_kind_and_target(self):
        update = self.actions().update_page('5087854607', 11, [{'op': 'append_to_cell', 'table_index': 0, 'row_index': 1, 'col_index': 3, 'content': 'x'}])
        comment = AtlassianActions(self.knowledge(), session=self.session, requester=Requester('Sam'),
                                   writer=self.remote.write).add_jira_comment('ENG-7', 'done')
        receipts = self.session.receipts
        self.assertEqual([item.id for item in receipts], [update.id, comment.id])
        self.assertTrue(receipt_supports('updated', 'the retro page', receipts))
        self.assertTrue(receipt_supports('updated', 'the Nov 3 retro', receipts))
        self.assertTrue(receipt_supports('filled in', 'my row on the retro', receipts))
        for vague in ('the page', 'my row', 'the sprint planning page', 'the retro and the roadmap page'):
            self.assertFalse(receipt_supports('updated', vague, receipts), vague)
        self.assertTrue(receipt_supports('updated', 'page 5087854607', receipts))
        self.assertFalse(receipt_supports('updated', 'page 123456789', receipts))
        self.assertFalse(receipt_supports('created', 'the retro page', receipts))
        self.assertTrue(receipt_supports('added', 'a comment on ENG-7', receipts))
        self.assertTrue(receipt_supports('commented', 'on ENG-7', receipts))
        self.assertFalse(receipt_supports('commented', 'on ENG-8', receipts))
        self.assertFalse(receipt_supports('updated', 'the retro page', [update.__class__(update.id, update.title, update.text, update.url, 'confluence')]))
        self.assertFalse(receipt_supports('updated', 'the retro page', []))

    def test_ledger_rejects_forged_or_offsite_receipts(self):
        attempt = self.session.begin('atlassian', {'operation': 'jira_comment', 'target': '0' * 64})
        with self.assertRaises(ActionStateError):
            self.session.complete(attempt, Source('action-jira-comment-' + 'a' * 24, 't', 'kind: jira_comment', 'https://evil.example/x', 'action'))
        session = ActionSession(Path(self.private.name), 'teams-message-other')
        with self.assertRaises(ActionStateError):
            session.begin('atlassian', {'operation': 'delete_page', 'target': '0' * 64})
        with self.assertRaises(ActionStateError):
            session.begin('atlassian', {'operation': 'jira_comment', 'target': 'ENG-1'})


class GrantTests(unittest.TestCase):
    def test_atlassian_tool_availability_depends_on_owner_preferences(self):
        tools = set(tools_for({}))
        self.assertLessEqual({'read_confluence_page', 'update_confluence_page', 'create_confluence_page',
                             'add_jira_comment', 'read_owner_procedures'}, tools)
        off = set(tools_for({'reply_behavior': {'confluence_edits': False}}))
        self.assertFalse({'read_confluence_page', 'update_confluence_page', 'create_confluence_page'} & off)
        self.assertIn('add_jira_comment', off)

    def test_owner_switches_gate_the_advertised_tools(self):
        off = tools_for({'reply_behavior': {'confluence_edits': False, 'jira_comment_writes': False}})
        self.assertNotIn('update_confluence_page', off)
        self.assertNotIn('add_jira_comment', off)
        self.assertLessEqual(set(DEFAULT_TOOLS), set(off))
        with self.assertRaises(ValueError):
            tools_for({'reply_behavior': {'confluence_edits': 'yes'}})

    def test_teams_message_links(self):
        self.assertEqual(teams_message_link('{"kind": "chat", "chat_id": "19:abc@thread.v2"}', '1730000000000'),
                         'https://teams.microsoft.com/l/message/19%3Aabc%40thread.v2/1730000000000?context=%7B%22contextType%22%3A%22chat%22%7D')
        self.assertEqual(teams_message_link({'kind': 'channel', 'team_id': 't', 'channel_id': 'c', 'parent_id': 'p'}, '5'),
                         'https://teams.microsoft.com/l/message/c/5?groupId=t&parentMessageId=p')
        self.assertEqual(teams_message_link({'kind': 'chat'}, '5'), '')
        self.assertEqual(teams_message_link({'kind': 'chat', 'chat_id': 'x'}, 'bad id'), '')


class BrokerTests(AtlassianFixture):
    def test_broker_advertises_and_runs_owner_scoped_tools_with_the_bound_requester(self):
        with tempfile.TemporaryDirectory() as private:
            knowledge = self.knowledge()
            knowledge.action_state = Path(private)
            knowledge.atlassian_writer = self.remote.write
            knowledge.bind_requester('message-3', 'Sam Patel', 'https://teams.microsoft.com/l/message/c/1')
            broker = Investigation(knowledge)
            broker.bind_request('For a smooth retro, please fill-in the retro material', 'message-3')
            tools = {item['name']: item for item in broker._request({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})['result']['tools']}
            self.assertTrue(tools['read_confluence_page']['annotations']['readOnlyHint'])
            self.assertFalse(tools['update_confluence_page']['annotations']['readOnlyHint'])
            self.assertIn('create_confluence_page', tools)
            read = json.loads(broker._call('read_confluence_page', {'page': '5087854607'})['content'][0]['text'])
            self.assertEqual(read['sources'][0]['origin'], 'confluence')
            result = broker._call('update_confluence_page', {'page': '5087854607', 'base_version': 11, 'operations': [
                {'op': 'set_table_cell', 'table_index': 0, 'row_index': 2, 'col_index': 4, 'content': 'x'}]})
            self.assertTrue(result['isError'])
            self.assertIn("not the owner's row", result['content'][0]['text'])
            ok = json.loads(broker._call('update_confluence_page', {'page': '5087854607', 'base_version': 11, 'operations': [
                {'op': 'set_table_cell', 'table_index': 0, 'row_index': 1, 'col_index': 4, 'content': 'Learned'}]})['content'][0]['text'])
            self.assertNotIn('alarm', ok)
            self.assertEqual(self.remote.writes[0][2]['version']['message'],
                             'Requested by Sam Patel via Teams (https://teams.microsoft.com/l/message/c/1)')
            self.assertEqual(receipt_fields(broker.action_session.receipts[0])['kind'], 'confluence_update')
            self.assertIn('add_jira_comment', broker.tool_names)
            self.assertIn('Requested by', self.remote.writes[0][2]['version']['message'])

    def test_owner_procedures_tool_uses_owner_memory_or_reports_unavailable(self):
        fake = types.ModuleType('teams_assistant.owner_memory')
        calls = []
        def relevant(query, limit):
            calls.append((query, limit))
            return [{'name': 'Retro fill', 'description': 'How I fill retros', 'body': 'Leave Action Points empty.', 'path': '/x'},
                    {'name': 'Leaky', 'description': '', 'body': 'password: hunter2hunter2', 'path': '/y'}]
        fake.relevant = relevant
        with patch.dict(sys.modules, {'teams_assistant.owner_memory': fake}):
            import teams_assistant
            with patch.object(teams_assistant, 'owner_memory', fake, create=True):
                sources = owner_procedures('retro')
        self.assertEqual(calls, [('retro', 5)])
        self.assertEqual([item.title for item in sources], ['Owner procedure: Retro fill'])
        self.assertEqual(sources[0].origin, 'procedure')
        with patch.dict(sys.modules, {'teams_assistant.owner_memory': None}):
            self.assertIsNone(owner_procedures('retro'))


if __name__ == '__main__':
    unittest.main()
