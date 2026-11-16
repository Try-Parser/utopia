"""Synthetic Jira comment contracts; no credentials or live network required."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.knowledge import Knowledge, _jira_references


BASE = 'https://example.atlassian.net'


def issue(key='ENG-123', project='ENG'):
    return {'key': key, 'fields': {'project': {'key': project}, 'summary': 'Synthetic recovery',
        'status': {'name': 'In QA'}, 'updated': '2026-01-01T00:00:00Z',
        'description': 'Issue requirements are not the requested comment.'}}


def comment(identifier='456', text='A concrete runtime configuration finding.'):
    return {'id': identifier, 'body': {'type': 'doc', 'content': [
        {'type': 'paragraph', 'content': [{'type': 'text', 'text': text}]}]},
        'author': {'displayName': 'Fixture Reviewer', 'emailAddress': 'do-not-return@example.invalid'},  # ai-department-allow: email (synthetic PII omission fixture)
        'created': '2026-01-01T12:00:00Z', 'updated': '2026-01-01T13:00:00Z',
        'self': 'https://foreign.invalid/never-follow'}


class JiraCommentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = Path(self.temp.name) / 'private.env'
        env.write_text('ATLASSIAN_SITE=' + BASE + '\nATLASSIAN_EMAIL=fixture@example.invalid\nATLASSIAN_TOKEN=PRIVATE_FIXTURE_VALUE\n')  # ai-department-allow: email (synthetic connector fixture)
        self.config = {'atlassian': {'base_url': BASE, 'env_file': str(env), 'projects': ['ENG'], 'spaces': []}}
        self.calls = []

    def client(self, handler):
        def transport(url, headers, limit):
            self.calls.append((url, headers, limit))
            return handler(urllib.parse.urlsplit(url))
        return Knowledge(self.config, transport=transport)

    def test_exact_focused_comment_is_distinct_attributed_evidence(self):
        client = self.client(lambda url: comment() if url.path.endswith('/comment/456') else issue())
        sources = client.search_connected('Review ' + BASE + '/browse/ENG-123?focusedCommentId=456')
        selected = sources[0]
        self.assertEqual(selected.id, 'jira-comment-ENG-123-456')
        self.assertIn('runtime configuration finding', selected.text)
        self.assertIn('Fixture Reviewer', selected.text)
        self.assertIn('2026-01-01T13:00:00Z', selected.text)
        self.assertNotIn('do-not-return', selected.text)
        self.assertEqual(selected.url, BASE + '/browse/ENG-123?focusedCommentId=456')
        self.assertTrue(any(url.startswith(BASE + '/rest/api/3/issue/ENG-123/comment/456?') for url, _, _ in self.calls))
        self.assertTrue(all(urllib.parse.urlsplit(url).netloc == 'example.atlassian.net' for url, _, _ in self.calls))
        self.assertNotIn('PRIVATE_FIXTURE_VALUE', repr(sources) + repr(client.status()))
        self.assertFalse(client.status()['jira']['partial'])

    def test_two_links_keep_both_requested_comments_with_three_source_budget(self):
        def respond(url):
            if '/comment/' in url.path:
                return comment(url.path.rsplit('/', 1)[1])
            return issue(url.path.rsplit('/', 1)[1])
        client = self.client(respond)
        sources = client.search_connected('Check inputs ' + BASE + '/browse/ENG-123?focusedCommentId=456 '
            + BASE + '/browse/ENG-124?focusedCommentId=457')
        self.assertEqual([row.id for row in sources[:2]], ['jira-comment-ENG-123-456', 'jira-comment-ENG-124-457'])
        self.assertEqual(len(sources), 3)

    def test_comment_failure_preserves_issue_and_other_requested_comment(self):
        def respond(url):
            if url.path.endswith('/comment/456'):
                raise urllib.error.HTTPError(url.geturl(), 403, 'private diagnostic', {}, None)
            return comment('457') if '/comment/' in url.path else issue(url.path.rsplit('/', 1)[1])
        client = self.client(respond)
        sources = client.search_connected(BASE + '/browse/ENG-123?focusedCommentId=456 '
            + BASE + '/browse/ENG-124?focusedCommentId=457')
        self.assertIn('jira-comment-ENG-124-457', {row.id for row in sources})
        self.assertNotIn('jira-comment-ENG-123-456', {row.id for row in sources})
        status = client.status()['jira']
        self.assertEqual(status['state'], 'degraded')
        self.assertTrue(status['partial'])
        self.assertEqual(status['comments'][0]['state'], 'unavailable')
        self.assertNotIn('private diagnostic', json.dumps(status))

    def test_issue_failure_does_not_discard_other_issues(self):
        def respond(url):
            if url.path.endswith('/ENG-123'):
                raise OSError('synthetic unavailable')
            return comment('457') if '/comment/' in url.path else issue('ENG-124')
        client = self.client(respond)
        sources = client.search_connected(BASE + '/browse/ENG-123?focusedCommentId=456 '
            + BASE + '/browse/ENG-124?focusedCommentId=457')
        self.assertIn('jira-comment-ENG-124-457', {row.id for row in sources})
        self.assertTrue(any(row.get('comment') == '456' and row['reason'] == 'issue_unavailable'
            for row in client.status()['jira']['comments']))

    def test_foreign_origin_credentials_project_and_malformed_selectors_never_fetch(self):
        cases = [
            'https://foreign.atlassian.net/browse/ENG-123?focusedCommentId=456',
            'https://name:pass@example.atlassian.net/browse/ENG-123?focusedCommentId=456',  # ai-department-allow: email (synthetic redaction fixture)
            BASE + '/browse/OTHER-123?focusedCommentId=456',
            BASE + '/browse/ENG-123?focusedCommentId=../456',
            BASE + '/browse/ENG-123?focusedCommentId=456&focusedCommentId=457',
            BASE + '/browse/ENG-123?focusedCommentId=456#fragment',
        ]
        for value in cases:
            with self.subTest(value=value):
                client = self.client(lambda url: self.fail('Rejected selector made a remote request'))
                sources = client._jira(value, ['review'], BASE, {})
                self.assertEqual(sources, [])
                self.assertTrue(client.status()['jira']['partial'])
        self.assertEqual(self.calls, [])

    def test_verified_issue_project_is_required_before_comments(self):
        client = self.client(lambda url: issue(project='OTHER'))
        self.assertEqual(client.search_connected(BASE + '/browse/ENG-123?focusedCommentId=456'), [])
        self.assertFalse(any('/comment/' in url for url, _, _ in self.calls))

    def test_wrong_comment_identity_is_not_accepted(self):
        client = self.client(lambda url: comment('999') if '/comment/' in url.path else issue())
        sources = client.search_connected(BASE + '/browse/ENG-123?focusedCommentId=456')
        self.assertEqual([row.id for row in sources], ['jira-ENG-123'])
        self.assertEqual(client.status()['jira']['comments'][0]['state'], 'unavailable')

    def test_plain_issue_lookup_does_not_request_comments(self):
        client = self.client(lambda url: issue())
        self.assertEqual([row.id for row in client.search_connected('What is ENG-123 status?')], ['jira-ENG-123'])
        self.assertEqual(len(self.calls), 1)

    def test_related_parent_child_dependencies_and_components_are_scoped_metadata(self):
        row = issue()
        def related(key, summary):
            return {'key': key, 'self': 'https://foreign.invalid/do-not-follow',
                'fields': {'summary': summary, 'status': {'name': 'Blocked'}}}
        row['fields'].update(parent=related('ENG-120', 'Parent delivery'),
            subtasks=[related('ENG-124', 'Child implementation'), related('OTHER-1', 'FOREIGN_CANARY')],
            issuelinks=[{'type': {'name': 'Blocks', 'inward': 'is blocked by', 'outward': 'blocks'},
                'inwardIssue': related('ENG-121', 'Required dependency'),
                'outwardIssue': related('ENG-125', 'Dependent feature')}],
            components=[{'name': 'WEB API'}], description='Long requirements. ' * 500)
        client = self.client(lambda url: row)
        source = client.search_connected('Explain ENG-123')[0]
        for expected in ('parent: ENG-120', 'child: ENG-124', 'inward is blocked by: ENG-121',
                'outward blocks: ENG-125', 'Components: WEB API'):
            self.assertIn(expected, source.text)
        self.assertNotIn('OTHER-1', source.text)
        self.assertNotIn('FOREIGN_CANARY', source.text)
        self.assertNotIn('foreign.invalid', source.text)
        self.assertIn('Issue description truncated', source.text)
        self.assertEqual(len(self.calls), 1)
        fields = urllib.parse.parse_qs(urllib.parse.urlsplit(self.calls[0][0]).query)['fields'][0]
        self.assertTrue(all(name in fields.split(',') for name in ('subtasks', 'issuelinks', 'parent', 'components')))
        self.assertTrue(client.status()['jira']['issues'][0]['relations_partial'])

    def test_relation_limit_is_explicit_and_keeps_metadata_before_description(self):
        row = issue()
        row['fields']['subtasks'] = [{'key': 'ENG-' + str(i), 'fields': {'summary': 'Child ' + str(i)}} for i in range(200, 220)]
        client = self.client(lambda url: row)
        source = client.search_connected('Explain ENG-123')[0]
        receipt = client.status()['jira']['issues'][0]
        self.assertEqual(receipt['relations'], 15)
        self.assertTrue(receipt['relations_partial'])
        self.assertIn('child: ENG-214', source.text)
        self.assertNotIn('child: ENG-215', source.text)
        self.assertIn('Additional relation/component metadata omitted', source.text)

    def test_thread_follows_numeric_offsets_newest_first_not_remote_links(self):
        def respond(url):
            if url.path.endswith('/comment'):
                params = urllib.parse.parse_qs(url.query)
                self.assertEqual(params['orderBy'], ['-created'])
                start = int(params['startAt'][0])
                return {'startAt': start, 'total': 12, 'comments': [comment(str(i + 1), 'Short finding')
                    for i in range(start, min(start + 10, 12))], 'nextPage': 'https://foreign.invalid'}
            return issue()
        client = self.client(respond)
        sources = client.search_connected('Read comments for ENG-123 discovery')
        self.assertEqual(sources[0].id, 'jira-comments-ENG-123')
        self.assertIn('Retrieved 12 of 12', sources[0].text)
        self.assertIn('Complete currently visible', sources[0].text)
        receipt = client.status()['jira']['comments'][0]
        self.assertEqual(receipt['pages'], 2)
        self.assertFalse(receipt['partial'])
        self.assertTrue(all(url.startswith(BASE + '/') for url, _, _ in self.calls))

    def test_thread_page_limit_and_truncation_are_explicit(self):
        def respond(url):
            if url.path.endswith('/comment'):
                start = int(urllib.parse.parse_qs(url.query)['startAt'][0])
                return {'startAt': start, 'total': 100, 'comments': [comment(str(i + 1), 'Small finding')
                    for i in range(start, start + 10)]}
            return issue()
        client = self.client(respond)
        sources = client.search_connected('Read ENG-123 comment thread')
        receipt = client.status()['jira']['comments'][0]
        self.assertEqual(receipt['pages'], 3)
        self.assertEqual(receipt['returned'], 30)
        self.assertTrue(receipt['partial'])
        self.assertIn('Partial recent-comment window', sources[0].text)

    def test_failed_later_thread_page_keeps_evidence_with_explicit_gap(self):
        def respond(url):
            if url.path.endswith('/comment'):
                start = int(urllib.parse.parse_qs(url.query)['startAt'][0])
                if start:
                    raise OSError('offline')
                return {'startAt': 0, 'total': 12, 'comments': [comment(str(i + 1)) for i in range(10)]}
            return issue()
        client = self.client(respond)
        sources = client.search_connected('Read ENG-123 comments')
        self.assertEqual(sources[0].id, 'jira-comments-ENG-123')
        self.assertTrue(client.status()['jira']['partial'])
        self.assertEqual(client.status()['jira']['comments'][0]['state'], 'unavailable')

    def test_long_or_structurally_bounded_comment_never_claims_complete_body(self):
        for body in ('x' * 10000, {'type': 'doc', 'content': [
                {'type': 'paragraph', 'content': [{'type': 'text', 'text': 'short'}]}] * 201}):
            with self.subTest(body_type=type(body).__name__):
                row = comment()
                row['body'] = body
                client = self.client(lambda url: row if '/comment/' in url.path else issue())
                sources = client.search_connected(BASE + '/browse/ENG-123?focusedCommentId=456')
                self.assertIn('Comment text truncated', sources[0].text)
                self.assertTrue(client.status()['jira']['comments'][0]['partial'])

    def test_shared_selector_vectors(self):
        path = Path(__file__).resolve().parents[1] / 'apps/teams-assistant/research-capabilities.contract.json'
        for vector in json.loads(path.read_text())['jira']:
            keys, comments, rejected, _ = _jira_references(vector['url'], BASE, ['ENG'])
            if 'comment' in vector:
                self.assertEqual(comments, [(vector['issue'], vector['comment'])])
            else:
                self.assertEqual(comments, [])
                self.assertTrue(rejected)


if __name__ == '__main__':
    unittest.main()
