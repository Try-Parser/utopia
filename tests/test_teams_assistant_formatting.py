"""Readable reply formatting and exact Graph HTML readback, without network calls."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.formatting import canonical_reply, display_name, teams_html, trusted_link
from teams_assistant.engine import text_body
from teams_assistant.graph import GraphClient


class FormattingTests(unittest.TestCase):
    def test_markdown_headings_lists_code_and_citations_become_readable(self):
        value='# Update\n**Done** [activity:one]\n- `billing()` verified\n* __Next__: review\n```sql\nSELECT 1;\n```\n[Ticket](https://example.atlassian.net/browse/DEMO-1)'
        result=canonical_reply(value,['activity:one'])
        self.assertEqual(result,'Update\nDone\n• billing() verified\n• Next: review\nSELECT 1;\nTicket (https://example.atlassian.net/browse/DEMO-1)')

    def test_multiline_html_is_escaped_and_readback_matches_canonical_storage(self):
        canonical=canonical_reply('**Hello**\n\n- Compare a < b && c > d\n- `<script>alert("x")</script>`\n1. Preserve underscores_in_names')
        calls=[]
        class OAuth:
            def access_token(self):return 'synthetic'
        def transport(method,url,**kwargs):
            calls.append(json.loads(kwargs['body']))
            return 201,{},b'{"id":"sent"}'
        GraphClient(OAuth(),transport).send_chat('same-chat',canonical)
        body=calls[0]['body']
        self.assertEqual(body['contentType'],'html')
        self.assertNotIn('<script>',body['content'])
        self.assertIn('&lt;script&gt;',body['content'])
        self.assertEqual(text_body({'body':body}),canonical)

    def test_names_and_links_are_bounded_display_metadata(self):
        self.assertEqual(display_name('  Al\nex\x00  Engineer  '),'Alex Engineer')
        self.assertEqual(display_name(None),'')
        self.assertEqual(len(display_name('x'*200)),120)
        credential_url='https://user:password'+'@'+'example.com'
        for value in ('javascript:alert(1)','http://example.com',credential_url,'https://example.com/\nprivate'):
            self.assertEqual(trusted_link(value),'')
        self.assertEqual(trusted_link('https://example.com/ticket/1'),'https://example.com/ticket/1')

    def test_inline_code_identifiers_do_not_lose_underscores_to_markdown_cleanup(self):
        self.assertEqual(canonical_reply('Use `__init__` and **normal emphasis**.'),'Use __init__ and normal emphasis.')

    def test_fenced_code_keeps_indentation_literal_spaces_and_trailing_newline(self):
        literal='if ready:\n    print("a  b")\n\tprint(" c ")\n'
        canonical=canonical_reply('```python\n'+literal+'```')
        self.assertEqual(canonical,literal)
        compile(canonical.replace('\t','    '),'<synthetic-reply>','exec')
        body={'contentType':'html','content':teams_html(canonical)}
        self.assertIn('<pre>',body['content'])
        self.assertEqual(text_body({'body':body}),canonical)

    def test_inline_code_preserves_literal_whitespace_in_storage_and_html_readback(self):
        canonical=canonical_reply('Use `print("a  b")` and `\t  __init__  `.')
        self.assertEqual(canonical,'Use print("a  b") and \t  __init__  .')
        self.assertEqual(text_body({'body':{'contentType':'html','content':teams_html(canonical)}}),canonical)

    def test_unindented_fenced_code_trailing_newline_survives_readback(self):
        canonical=canonical_reply('```sql\nSELECT 1;\n```')
        self.assertEqual(canonical,'SELECT 1;\n')
        self.assertEqual(text_body({'body':{'contentType':'html','content':teams_html(canonical)}}),canonical)


if __name__=='__main__':unittest.main()
