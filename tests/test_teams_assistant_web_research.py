"""Offline public research tests: every socket boundary is replaced by fixtures."""
import json
from pathlib import Path
import socket
import sys
import unittest
import urllib.parse
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import web_research as web


PUBLIC = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('93.184.216.34', 443))
PRIVATE = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('127.0.0.1', 443))


class Transport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, host, address, path, deadline, limit):
        self.calls.append((host, address, path, deadline, limit))
        if not self.responses:
            raise AssertionError('unexpected request')
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def page(text='<html><title>Docs</title><p>Public documentation</p></html>', kind='text/html; charset=utf-8'):
    return 200, {'Content-Type': kind}, text.encode()


class PublicWebTests(unittest.TestCase):
    def reader(self, transport, resolver=None):
        return web.PublicWeb(transport=transport, resolver=resolver or (lambda host, deadline: [PUBLIC]))

    def test_denied_url_vectors_never_call_network(self):
        contract = json.loads((Path(__file__).resolve().parents[1] / 'apps/teams-assistant/research-capabilities.contract.json').read_text())
        urls = contract['web_denied'] + ['https://localhost/', 'https://2130706433/',
            'https://example.com:444/', 'https://example.com/?access_token=PRIVATE_VALUE',
            'https://example.com/?%61ccess_token=PRIVATE_VALUE', 'https://example.com/a\r\nX-Secret:evil',
            'https://example.com\\@127.0.0.1/', 'https://example.com/?email=person%40example.com']
        transport = Transport()
        resolver_calls = []
        reader = self.reader(transport, lambda *args: resolver_calls.append(args) or [PUBLIC])
        for url in urls:
            self.assertEqual(reader.read(url), [], url)
            self.assertEqual(reader.status()['state'], 'unavailable')
        self.assertEqual(transport.calls, [])
        self.assertEqual(resolver_calls, [])

    def test_all_dns_answers_must_be_public_before_fetch(self):
        for rows in ([PRIVATE], [PUBLIC, PRIVATE], [],
                     [(socket.AF_INET6, socket.SOCK_STREAM, 6, '', ('::ffff:127.0.0.1', 443, 0, 0))],
                     [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('224.0.0.1', 443))],
                     [(socket.AF_INET6, socket.SOCK_STREAM, 6, '', ('ff0e::1', 443, 0, 0))],
                     [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('169.254.169.254', 443))]):
            transport = Transport()
            reader = self.reader(transport, lambda *args: rows)
            self.assertEqual(reader.read('https://docs.example.com/'), [])
            self.assertFalse(transport.calls)

    def test_encoded_private_paths_and_credentials_never_resolve_or_send(self):
        payloads = ['api_key=PRIVATE_PATH_CANARY', 'access_token=PRIVATE_PATH_CANARY',
                    'Bearer ABCDEFGHIJKLMNOPQRSTUVWXYZ', '/Users/Owner/private.txt',  # ai-department-allow: user-path (synthetic denial fixture)
                    '/home/owner/work.txt', '/.env', '/.ssh/id_rsa',  # ai-department-allow: user-path (synthetic denial fixture)
                    'docs\r\nX-Secret: canary', 'docs\\private.txt']
        urls = []
        for payload in payloads:
            encoded = urllib.parse.quote(payload, safe='')
            urls.append('https://docs.example.com/' + encoded)
            urls.append('https://docs.example.com/' + urllib.parse.quote(encoded, safe=''))
        urls.extend('https://docs.example.com/' + path for path in ('bad%', 'bad%2', 'bad%GG', '%FF', '%252525252561pi_key=PRIVATE_PATH_CANARY'))
        transport = Transport()
        resolved = []
        reader = self.reader(transport, lambda *args: resolved.append(args) or [PUBLIC])
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(reader.read(url), [])
        self.assertFalse(transport.calls)
        self.assertFalse(resolved)

    def test_encoded_sensitive_redirect_is_rejected_before_second_resolution(self):
        location = 'https://other.example.com/' + urllib.parse.quote('api_key=PRIVATE_PATH_CANARY', safe='')
        transport = Transport((302, {'location': location}, b''))
        resolved = []
        reader = self.reader(transport, lambda host, deadline: resolved.append(host) or [PUBLIC])
        self.assertEqual(reader.read('https://docs.example.com/start'), [])
        self.assertEqual(resolved, ['docs.example.com'])
        self.assertEqual(len(transport.calls), 1)

    def test_benign_encoded_path_is_validated_without_double_decoding_on_wire(self):
        transport = Transport(page())
        reader = self.reader(transport)
        self.assertEqual(len(reader.read('https://docs.example.com/guide%2520name')), 1)
        self.assertEqual(transport.calls[0][2], '/guide%2520name')

    def test_nested_query_keys_values_and_full_query_never_resolve_or_send(self):
        transport = Transport()
        resolved = []
        reader = self.reader(transport, lambda *args: resolved.append(args) or [PUBLIC])
        assignment = 'api_key=PRIVATE_FIXTURE_CANARY'
        key = ''.join('%' + format(byte, '02X') for byte in b'access_token')
        full = 'q=public&access_token=PRIVATE_FIXTURE_CANARY'
        for depth in range(1, 6):
            assignment = urllib.parse.quote(assignment, safe='')
            full = urllib.parse.quote(full, safe='')
            if depth > 1:
                key = urllib.parse.quote(key, safe='')
            for query in ('q=' + assignment, key + '=PRIVATE_FIXTURE_CANARY', full):
                with self.subTest(depth=depth, query=query):
                    self.assertEqual(reader.read('https://docs.example.com/?' + query), [])
            self.assertEqual(reader.search(assignment), [])
        for query in ('q=bad%', 'q=bad%2', 'q=bad%GG', 'q=%FF', 'q=hello%250D%250Aworld', '%2509q=public'):
            self.assertEqual(reader.read('https://docs.example.com/?' + query), [])
        self.assertFalse(transport.calls)
        self.assertFalse(resolved)

    def test_nested_query_redirects_are_denied_before_second_resolution(self):
        assignment = 'api_key=PRIVATE_FIXTURE_CANARY'
        for depth in range(1, 6):
            assignment = urllib.parse.quote(assignment, safe='')
            transport = Transport((302, {'location': 'https://other.example.com/?q=' + assignment}, b''))
            resolved = []
            reader = self.reader(transport, lambda host, deadline: resolved.append(host) or [PUBLIC])
            with self.subTest(depth=depth):
                self.assertEqual(reader.read('https://docs.example.com/start'), [])
                self.assertEqual(resolved, ['docs.example.com'])
                self.assertEqual(len(transport.calls), 1)

    def test_actual_broker_nested_query_denial_and_safe_query_wire_semantics(self):
        from teams_assistant.investigation import Investigation
        from teams_assistant.knowledge import Knowledge
        transport = Transport()
        resolved = []
        broker = Investigation(Knowledge({'reply_behavior': {'web_research': True}}))
        broker._web = self.reader(transport, lambda *args: resolved.append(args) or [PUBLIC])
        result = broker._call('read_web_page', {'url': 'https://docs.example.com/?q=api_key%253DPRIVATE_FIXTURE_CANARY'})
        self.assertFalse(result['isError'])
        payload = json.loads(result['content'][0]['text'])
        self.assertEqual(payload['sources'], [])
        self.assertEqual(payload['availability']['web']['state'], 'unavailable')
        self.assertFalse(transport.calls)
        self.assertFalse(resolved)
        transport = Transport(page())
        reader = self.reader(transport)
        self.assertEqual(len(reader.read('https://docs.example.com/?q=Python%2520guide&lang=en')), 1)
        self.assertEqual(transport.calls[0][2], '/?q=Python%2520guide&lang=en')

    def test_transport_receives_pinned_address_not_a_reresolved_destination(self):
        transport = Transport(page())
        reader = self.reader(transport)
        sources = reader.read('https://docs.example.com/guide#section')
        self.assertEqual(len(sources), 1)
        self.assertEqual(transport.calls[0][0:3], ('docs.example.com', PUBLIC, '/guide'))
        self.assertEqual(transport.calls[0][4], web.MAX_BYTES)
        self.assertEqual(sources[0].url, 'https://docs.example.com/guide')
        self.assertEqual(sources[0].origin, 'web')
        self.assertIn('Public documentation', sources[0].text)
        self.assertFalse(reader.status()['authenticated_pages'])

    def test_redirects_revalidate_target_and_dns_every_time(self):
        for location in ('https://127.0.0.1/metadata', 'http://docs.example.com/', 'https://user:password@docs.example.com/'):  # ai-department-allow: email (synthetic denial fixture)
            transport = Transport((302, {'Location': location}, b''))
            reader = self.reader(transport)
            self.assertEqual(reader.read('https://docs.example.com/start'), [])
            self.assertEqual(len(transport.calls), 1)
        transport = Transport((302, {'location': 'https://rebound.example.com/metadata'}, b''))
        reader = self.reader(transport, lambda host, deadline: [PRIVATE if host.startswith('rebound') else PUBLIC])
        self.assertEqual(reader.read('https://docs.example.com/start'), [])
        self.assertEqual(len(transport.calls), 1)

    def test_relative_redirect_has_new_resolution_and_final_citation(self):
        calls = []
        transport = Transport((301, {'Location': '/new'}, b''), page())
        reader = self.reader(transport, lambda host, deadline: calls.append(host) or [PUBLIC])
        result = reader.read('https://docs.example.com/old')
        self.assertEqual(calls, ['docs.example.com', 'docs.example.com'])
        self.assertEqual(result[0].url, 'https://docs.example.com/new')

    def test_redirect_limit_and_status_and_body_bounds(self):
        transport = Transport(*[(302, {'location': '/again'}, b'') for _ in range(web.MAX_REDIRECTS + 1)])
        reader = self.reader(transport)
        self.assertEqual(reader.read('https://docs.example.com/'), [])
        self.assertEqual(len(transport.calls), web.MAX_REDIRECTS + 1)
        for result in ((403, {}, b'challenge'), (200, {'content-type': 'image/png'}, b'PNG'),
                       (200, {'content-type': 'text/html', 'content-encoding': 'gzip'}, b'compressed'),
                       (200, {'content-type': 'text/html'}, b'x' * (web.MAX_BYTES + 1)),
                       ('200', {}, b'text'), OSError('PRIVATE_NETWORK_CANARY')):
            reader = self.reader(Transport(result))
            self.assertEqual(reader.read('https://docs.example.com/'), [])
            self.assertEqual(reader.status()['state'], 'unavailable')
            self.assertNotIn('PRIVATE_NETWORK_CANARY', repr(reader.status()))

    def test_page_skips_scripts_forms_and_redacts_sensitive_material(self):
        transport = Transport(page('<title>Public docs</title><script>BAD_SCRIPT</script><style>BAD_STYLE</style>'
            '<form>BAD_FORM</form><p>Visible release guidance</p><p>api_key = PRIVATE_SECRET</p>'))
        reader = self.reader(transport)
        source = reader.read('https://docs.example.com/')[0]
        self.assertEqual(source.title, 'Public docs')
        self.assertIn('Visible release guidance', source.text)
        self.assertNotIn('PRIVATE_SECRET', repr(source))
        for term in ('BAD_SCRIPT', 'BAD_STYLE', 'BAD_FORM'):
            self.assertNotIn(term, source.text)

    def test_plain_text_is_bounded_and_marks_partial(self):
        reader = self.reader(Transport(page('Documentation ' * 2000, 'text/plain')))
        source = reader.read('https://docs.example.com/')[0]
        self.assertLess(len(source.text), web.MAX_TEXT + 150)
        self.assertTrue(reader.status()['partial'])

    def test_public_rss_search_returns_registered_style_sources_no_page_claim(self):
        body = b'<rss><channel><item><title>Documentation</title><link>https://docs.example.com/guide</link><description>&lt;b&gt;Useful docs&lt;/b&gt;</description></item></channel></rss>'
        transport = Transport((200, {'content-type': 'application/rss+xml'}, body))
        reader = self.reader(transport)
        result = reader.search('Python asyncio documentation')
        self.assertEqual(len(result), 1)
        self.assertEqual(transport.calls[0][0], 'www.bing.com')
        self.assertIn('q=Python+asyncio+documentation', transport.calls[0][2])
        self.assertIn('format=rss', transport.calls[0][2])
        self.assertEqual(result[0].url, 'https://docs.example.com/guide')
        self.assertIn('target page not yet read', result[0].text)
        self.assertIn('Useful docs', result[0].text)
        self.assertFalse(reader.status()['partial'])

    def test_search_private_query_never_leaves_machine(self):
        transport = Transport()
        reader = self.reader(transport)
        for query in ('api_key=PRIVATE_SECRET', r'C:\Users\Owner\work',  # ai-department-allow: user-path (synthetic denial fixture)
                      'person@example.com', 'Bearer ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'x' * 501):  # ai-department-allow: email (synthetic denial fixture)
            self.assertEqual(reader.search(query), [])
        self.assertFalse(transport.calls)

    def test_work_authentication_topic_can_reach_public_documentation_search(self):
        transport = Transport((200, {'content-type': 'text/xml'}, b'<rss><channel></channel></rss>'))
        reader = self.reader(transport)
        self.assertEqual(reader.search('How to use saved credentials for staging tests'), [])
        self.assertEqual(len(transport.calls), 1)

    def test_bad_xml_or_challenge_is_not_search_evidence(self):
        for kind, body in (('text/html', b'<html>Sign in / CAPTCHA</html>'),
                           ('application/xml', b'<!DOCTYPE rss [<!ENTITY x "private">]><rss>&x;</rss>'),
                           ('application/xml', '<!DOCTYPE rss [<!ENTITY x "private">]><rss>&x;</rss>'.encode('utf-16')),
                           ('application/xml', b'<html><body>challenge</body></html>'),
                           ('application/xml', b'<rss>')):
            reader = self.reader(Transport((200, {'content-type': kind}, body)))
            self.assertEqual(reader.search('Public documentation'), [])
            self.assertEqual(reader.status()['state'], 'unavailable')

    def test_search_skips_unsafe_links_marks_partial_and_limits_results(self):
        items = '<item><title>Unsafe</title><link>https://127.0.0.1/</link></item>'
        items += ''.join('<item><title>Doc</title><link>https://docs.example.com/' + str(i) + '</link><description>Relevant</description></item>' for i in range(9))
        reader = self.reader(Transport((200, {'content-type': 'text/xml'}, ('<rss><channel>' + items + '</channel></rss>').encode())))
        results = reader.search('Public docs')
        self.assertEqual(len(results), web.MAX_RESULTS)
        self.assertTrue(reader.status()['partial'])
        self.assertTrue(all('127.0.0.1' not in result.url for result in results))

    def test_same_url_different_page_and_search_content_has_distinct_snapshot_ids(self):
        transport = Transport(page('<p>Version one</p>'), page('<p>Version two</p>'), page('<p>Version two</p>'))
        reader = self.reader(transport)
        first = reader.read('https://docs.example.com/version')[0]
        second = reader.read('https://docs.example.com/version')[0]
        same = reader.read('https://docs.example.com/version')[0]
        self.assertNotEqual(first.id, second.id)
        self.assertEqual(second.id, same.id)
        self.assertEqual(first.url, second.url)
        def rss(snippet):
            return 200, {'content-type': 'text/xml'}, ('<rss><channel><item><title>Docs</title><link>https://docs.example.com/version</link><description>' + snippet + '</description></item></channel></rss>').encode()
        reader = self.reader(Transport(rss('First indexed text'), rss('Second indexed text')))
        self.assertNotEqual(reader.search('public docs')[0].id, reader.search('public docs')[0].id)

    def test_actual_broker_reread_retains_both_versions_and_enforces_registry_budget(self):
        from teams_assistant.investigation import Investigation, MAX_REGISTERED
        from teams_assistant.knowledge import Knowledge
        knowledge = Knowledge({'reply_behavior': {'web_research': True}})
        broker = Investigation(knowledge)
        broker._web = self.reader(Transport(*(page('<p>Version ' + str(index) + '</p>') for index in range(MAX_REGISTERED + 1))))
        returned = []
        for index in range(MAX_REGISTERED + 1):
            result = broker._call('read_web_page', {'url': 'https://docs.example.com/changing'})
            self.assertFalse(result['isError'])
            payload = json.loads(result['content'][0]['text'])
            if index < MAX_REGISTERED:
                self.assertEqual(len(payload['sources']), 1)
                self.assertIn('Version ' + str(index), payload['sources'][0]['text'])
                returned.append(payload['sources'][0])
            else:
                self.assertEqual(payload['sources'], [])
                self.assertTrue(payload['partial'])
        self.assertEqual(len(broker.sources), MAX_REGISTERED)
        self.assertEqual(len({source.id for source in broker.sources}), MAX_REGISTERED)
        self.assertEqual(broker.sources[0].id, returned[0]['id'])
        self.assertIn('Version 0', broker.sources[0].text)
        self.assertIn('Version 1', broker.sources[1].text)

    def test_deadline_checked_after_resolver_before_network(self):
        transport = Transport()
        with patch.object(web.time, 'monotonic', side_effect=[1, 100]):
            reader = self.reader(transport)
            self.assertEqual(reader.read('https://docs.example.com/'), [])
        self.assertFalse(transport.calls)

    def test_default_transport_connects_numeric_socket_but_checks_tls_hostname(self):
        from unittest.mock import Mock
        raw = Mock()
        secure = Mock()
        context = Mock()
        context.wrap_socket.return_value = secure
        with patch.object(web.ssl, 'create_default_context', return_value=context), patch.object(web.socket, 'socket', return_value=raw):
            conn = web._PinnedConnection('docs.example.com', PUBLIC, web.time.monotonic() + 10)
            conn.connect()
            raw.connect.assert_called_once_with(PUBLIC[4])
            context.wrap_socket.assert_called_once_with(raw, server_hostname='docs.example.com')
            conn.close()
            secure.close.assert_called_once()

    def test_connection_close_response_keeps_real_socket_file_until_body_consumed(self):
        # Actual socket reference accounting is essential here; a mock socket
        # cannot reproduce HTTPConnection closing before HTTPResponse.read().
        for _ in range(25):
            client, server = socket.socketpair()
            connection = web.http.client.HTTPConnection('fixture.example')
            response = None
            try:
                connection.sock = web._DeadlineSocket(client, web.time.monotonic() + 5)
                connection.request('GET', '/')
                server.recv(4096)
                server.sendall(b'HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 11\r\n\r\npublic body')
                server.close()
                response = connection.getresponse()
                self.assertTrue(response.will_close)
                self.assertIsNone(connection.sock)
                self.assertNotEqual(client.fileno(), -1)
                self.assertEqual(response.read(), b'public body')
                response.close()
                self.assertEqual(client.fileno(), -1)
            finally:
                if response is not None:
                    response.close()
                connection.close()
                client.close()
                server.close()


if __name__ == '__main__':
    unittest.main()
