"""W3: text of files a sender attaches, read only from the sender's own drive, bounded and transient (offline)."""
import base64
import io
import json
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace
import unittest
import urllib.parse
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import attachments
from teams_assistant.attachments import UNREAD_NOTE, FileAccess, read_attached
from teams_assistant.file_text import MAX_FILE_BYTES, MAX_TOTAL_CHARS, FileRefused, attached_payload, extract, screened
from teams_assistant.graph import BASE_SCOPES, FILE_SCOPES, GraphClient, OAuthClient, TokenVault
from test_teams_assistant_engine import TENANT, message

HOST = 'files.example.com'
DRIVE_URL = 'https://' + HOST + '/personal/owner/Documents'
CHAT = {'kind': 'chat', 'chat_id': 'chat'}
WORD = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="http://schemas.openxmlformats.org/'
        'wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Build notes</w:t></w:r></w:p><w:p><w:r><w:t xml:space="pre'
        'serve">Step </w:t></w:r><w:r><w:t>two</w:t></w:r></w:p></w:body></w:document>')


def token():
    return 'gh' + 'p_' + 'Q7w' * 12   # Built at run time: a credential-shaped value, not a real one.


def docx(xml, *, encrypted=False):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', '<Types/>')
        archive.writestr('word/document.xml', xml)
    data = bytearray(buffer.getvalue())
    if encrypted:   # zipfile cannot write encrypted entries: set the encryption bit in every header.
        for signature, offset in ((b'PK\x03\x04', 6), (b'PK\x01\x02', 8)):
            start = data.find(signature)
            while start >= 0:
                data[start + offset] |= 0x1
                start = data.find(signature, start + 4)
    return bytes(data)


def share(url):
    return 'u!' + base64.urlsafe_b64encode(url.encode()).decode().rstrip('=')


class SignIn:
    """A cached sign-in: refresh never opens a browser; login() counts interactive attempts."""
    def __init__(self, scopes='', identity='me', signed_in=True):
        self.scopes, self.identity, self.signed_in, self.logins = scopes, identity, signed_in, 0

    def access_token(self, expected_identity=None, deadline=None):
        return 'fixture-file-token'

    def status(self):
        return {'signed_in': self.signed_in, 'identity_id': self.identity, 'scopes': self.scopes}

    def login(self):
        self.logins += 1


class FileWorld:
    """Graph and the file host: /me/drive, /shares, /drives and one redirect to the download."""
    def __init__(self):
        self.entries, self.calls, self.on_call = {}, [], None

    def add(self, name, data, *, owner='colleague', created='colleague', modified='colleague', size=None,
            location=None, second=None):
        url = 'https://' + HOST + '/personal/colleague/Documents/' + urllib.parse.quote(name)
        entry = {'url': url, 'name': name, 'data': data, 'owner': owner, 'created': created, 'modified': modified,
                 'size': len(data) if size is None else size, 'drive': 'b!drive-' + str(len(self.entries)),
                 'location': location or 'https://' + HOST + '/download/' + str(len(self.entries)), 'second': second}
        self.entries[share(url)] = entry
        return {'contentType': 'reference', 'contentUrl': url, 'name': name}

    def __call__(self, method, url, *, headers, body, timeout):
        self.calls.append((url, dict(headers)))
        if self.on_call:
            self.on_call()
        parsed = urllib.parse.urlsplit(url)
        person = lambda identity: {'user': {'id': identity}}
        if parsed.hostname == 'graph.microsoft.com':
            assert headers.get('Authorization') == 'Bearer fixture-file-token'
            path = parsed.path[len('/v1.0'):]
            if path == '/me/drive':
                return 200, {}, json.dumps({'webUrl': DRIVE_URL}).encode()
            found = re.fullmatch(r'/shares/(u![^/]+)/driveItem(/content)?', path)
            if found:
                entry = self.entries[found[1]]
                if found[2]:
                    return 302, {'Location': entry['location']}, b''
                return 200, {}, json.dumps({'size': entry['size'], 'file': {'mimeType': 'text/plain'},
                    'createdBy': person(entry['created']), 'lastModifiedBy': person(entry['modified']),
                    'parentReference': {'driveId': entry['drive']}}).encode()
            entry = next(item for item in self.entries.values() if path == '/drives/' + item['drive'])
            return 200, {}, json.dumps({'owner': person(entry['owner'])}).encode()
        entry = next(item for item in self.entries.values() if item['location'] == url)
        return entry['second'] or (200, {'Content-Type': 'application/octet-stream'}, entry['data'])

    def downloads(self):
        return [call for call in self.calls if urllib.parse.urlsplit(call[0]).hostname != 'graph.microsoft.com']


def router(world, scopes='Files.Read.All'):
    base = GraphClient(SignIn('User.Read Chat.Read'), transport=world)
    files = GraphClient(SignIn(scopes), transport=world)
    return SimpleNamespace(file_access=FileAccess(base, files), files_sign_in=files.oauth)


def attached(*items, sender='colleague'):
    value = message(sender=sender, text='Can you check this?')
    value['body'] = {'contentType': 'html', 'content': 'Can you check this? <a href="https://' + HOST + '/other.txt">x</a>'}
    value['attachments'] = list(items)
    return value


class ReaderTests(unittest.TestCase):
    def read(self, graph, value, *, enabled=True, destination=CHAT):
        context = []
        files = read_attached(graph, destination, value, {'attached_files': enabled}, context)
        return files, context

    def test_sender_owned_file_is_read_through_one_redirect_without_the_token(self):
        world = FileWorld()
        item = world.add('build.log', b'step 1 ok\nstep 2 ok\n')
        files, context = self.read(router(world), attached(item))
        self.assertEqual(files, [{'name': 'build.log', 'text': 'step 1 ok\nstep 2 ok\n'}])
        self.assertEqual(context, [])
        (url, headers), = world.downloads()
        self.assertNotIn('Authorization', headers)   # The pre-authenticated download never gets the bearer token.
        self.assertIn('/shares/' + share(item['contentUrl']) + '/driveItem?$select=size,file,createdBy,lastModifiedBy,parentReference',
                      [call[0][len('https://graph.microsoft.com/v1.0'):] for call in world.calls])

    def test_a_link_to_someone_elses_file_is_refused_before_any_download(self):
        for field in ('owner', 'created', 'modified'):
            with self.subTest(field=field):
                world = FileWorld()
                item = world.add('payroll.csv', b'a,b\n', **{field: 'someone-else'})
                files, context = self.read(router(world), attached(item))
                self.assertEqual(files, [])
                self.assertEqual(world.downloads(), [])
                self.assertIn(UNREAD_NOTE, context[0]['content'])
                self.assertNotIn('approv', context[0]['content'].lower())   # Approval state is owner-only.

    def test_only_one_redirect_to_the_owners_file_host(self):
        vectors = {'other host': {'location': 'https://elsewhere.example.net/download/0'},
                   'second redirect': {'second': (302, {'Location': 'https://' + HOST + '/again'}, b'')},
                   'http': {'location': 'http://' + HOST + '/download/0'},
                   'user info': {'location': 'https://user@' + HOST + '/download/0'}}
        for label, options in vectors.items():
            with self.subTest(label):
                world = FileWorld()
                files, context = self.read(router(world), attached(world.add('notes.txt', b'secret plan', **options)))
                self.assertEqual(files, [])
                self.assertIn(UNREAD_NOTE, context[0]['content'])
                self.assertLessEqual(len(world.downloads()), 1)

    def test_a_link_outside_the_owners_file_host_is_never_resolved(self):
        world = FileWorld()
        item = world.add('notes.txt', b'x')
        item['contentUrl'] = 'https://elsewhere.example.net/notes.txt'
        files, context = self.read(router(world), attached(item))
        self.assertEqual((files, [call for call in world.calls if '/shares/' in call[0]]), ([], []))
        self.assertTrue(context)

    def test_oversized_files_are_refused(self):
        for size, data in ((MAX_FILE_BYTES + 1, b'small'), (10, b'a' * (MAX_FILE_BYTES + 1))):
            with self.subTest(size=size):
                world = FileWorld()
                files, context = self.read(router(world), attached(world.add('big.txt', data, size=size)))
                self.assertEqual(files, [])
                self.assertIn(UNREAD_NOTE, context[0]['content'])

    def test_a_secret_in_the_file_drops_the_whole_file(self):
        world = FileWorld()
        good = world.add('a.txt', b'plain notes')
        bad = world.add('b.txt', ('config\nTOKEN ' + token() + '\nmore').encode())
        files, context = self.read(router(world), attached(good, bad))
        self.assertEqual(files, [{'name': 'a.txt', 'text': 'plain notes'}])
        self.assertNotIn(token(), json.dumps([files, context]))
        self.assertIn(UNREAD_NOTE, context[0]['content'])

    def test_switch_off_channels_and_body_links_read_nothing(self):
        world = FileWorld()
        item = world.add('notes.txt', b'x')
        self.assertEqual(self.read(router(world), attached(item), enabled=False), ([], []))
        channel = {'kind': 'channel', 'team_id': 't', 'channel_id': 'c', 'parent_id': 'p'}
        self.assertEqual(self.read(router(world), attached(item), destination=channel), ([], []))
        self.assertEqual(self.read(router(world), attached()), ([], []))   # Only the body link: never read.
        self.assertEqual(world.calls, [])

    def test_without_approval_no_sign_in_starts_and_the_coworker_is_asked_to_paste(self):
        for scopes, identity in (('', 'me'), ('Files.Read.All', 'another-account')):
            with self.subTest(scopes=scopes, identity=identity):
                world = FileWorld()
                graph = router(world, scopes)
                graph.file_access.files_graph.oauth.identity = identity
                files, context = self.read(graph, attached(world.add('notes.txt', b'x')))
                self.assertEqual((files, world.calls, graph.files_sign_in.logins), ([], [], 0))
                self.assertEqual(context[0]['content'].count(UNREAD_NOTE), 1)
        self.assertEqual(self.read(SimpleNamespace(), attached(FileWorld().add('n.txt', b'x')))[0], [])

    def test_a_refused_files_sign_in_stays_off_until_it_is_approved_again(self):
        world = FileWorld()
        graph = router(world)
        calls = []
        def refuse(method, url, **kwargs):
            calls.append(url)
            return 401, {}, b''
        graph.file_access.files_graph.transport = refuse
        self.read(graph, attached(world.add('n.txt', b'x')))
        self.assertEqual(graph.file_access.status()['state'], 'permission_required')
        self.read(graph, attached(world.add('m.txt', b'x')))
        self.assertEqual(len(calls), 1)

    def test_at_most_two_files_and_twenty_thousand_characters(self):
        world = FileWorld()
        items = [world.add(name, b'x' * 15000) for name in ('one.txt', 'two.txt', 'three.txt')]
        files, context = self.read(router(world), attached(*items))
        self.assertEqual([item['name'] for item in files], ['one.txt', 'two.txt'])
        self.assertEqual(sum(len(item['text']) for item in files), MAX_TOTAL_CHARS)
        self.assertEqual(len(world.downloads()), 2)
        self.assertIn(UNREAD_NOTE, context[0]['content'])   # The third file was not opened.

    def test_one_deadline_covers_every_file(self):
        world = FileWorld()
        items = [world.add(name, b'x') for name in ('one.txt', 'two.txt')]
        offset, real = [0.0], time.monotonic
        world.on_call = lambda: offset.__setitem__(0, offset[0] + 4)   # Each request takes 4 s of the one 30 s budget.
        attachments.time = SimpleNamespace(monotonic=lambda: real() + offset[0])
        try:
            files, context = self.read(router(world), attached(*items))
        finally:
            attachments.time = time
        self.assertEqual([item['name'] for item in files], ['one.txt'])
        self.assertIn(UNREAD_NOTE, context[0]['content'])


class FormatTests(unittest.TestCase):
    def test_plain_text_utf8_and_utf16_with_bom_only(self):
        self.assertEqual(extract('a.md', '# Title\nnaïve'.encode()), '# Title\nnaïve')
        self.assertEqual(extract('a.csv', '﻿a,b'.encode('utf-8')), 'a,b')
        self.assertEqual(extract('a.log', 'línea'.encode('utf-16')), 'línea')
        self.assertEqual(extract('a.json', b'{"not": "parsed"'), '{"not": "parsed"')
        for data in (b'\xff\xfe\x00', 'x'.encode('utf-16-le'), b'\xc3\x28', b'abc\x00def'):
            with self.subTest(data=data), self.assertRaises(FileRefused):
                extract('a.txt', data)
        for name in ('report.pdf', 'sheet.xlsx', 'deck.pptx', 'run.exe'):
            with self.subTest(name=name), self.assertRaises(FileRefused):
                extract(name, b'text')

    def test_word_text_and_refusals(self):
        self.assertEqual(extract('Notes.DOCX', docx(WORD)), 'Build notes\nStep two')
        refused = {'doctype': docx('<?xml version="1.0"?><!DOCTYPE w:document [<!ENTITY a "x">]>' + WORD[WORD.index('<w:doc'):]),
                   'entity only': docx(WORD.replace('<w:body>', '<w:body><!ENTITY b "y">')),
                   'other encoding': docx(WORD.replace('UTF-8', 'ISO-8859-1')),
                   'encrypted': docx(WORD, encrypted=True),
                   'not a zip': b'PK\x03\x04 broken',
                   'old binary format': b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1' + b'\0' * 64,
                   'no document': docx(WORD).replace(b'word/document.xml', b'word/elsewhere.xml'),
                   'oversized xml': docx('<a>' + 'x' * (4 * 1024 * 1024) + '</a>'),
                   'malformed': docx(WORD[:-10])}
        for label, data in refused.items():
            with self.subTest(label), self.assertRaises(FileRefused):
                extract('notes.docx', data)

    def test_secret_screening_finishes_quickly_on_crafted_twenty_thousand_characters(self):
        crafted = {'xml opens': '<password>' * 2000, 'entries': '<entry key="password" ' * 900,
                   'base64 runs': ('QUJDREVGR0hJSktMTU5PUA== ' * 800), 'hex runs': ('4142434445464748494a4b4c ' * 770),
                   'one long run': 'aB3xY9' * 3333, 'assignments': 'password=' * 2222}
        for label, text in crafted.items():
            with self.subTest(label):
                text = text[:MAX_TOTAL_CHARS]
                started = time.perf_counter()
                screened('crafted.txt', text)
                self.assertLess(time.perf_counter() - started, 1.0)
        self.assertTrue(screened('notes.txt', 'value ' + token()))
        self.assertTrue(screened(token() + '.txt', 'plain'))
        self.assertFalse(screened('notes.txt', 'tests passed on the branch'))
        for at in (3072 - 20, 4096 - 20, MAX_TOTAL_CHARS - 60):   # Window edges and the far end are all checked.
            with self.subTest(at=at):
                self.assertTrue(screened('notes.txt', ('x' * at + ' ' + token() + ' ').ljust(MAX_TOTAL_CHARS, 'y')))

    def test_model_boundary_rechecks_shape_limits_and_secrets(self):
        self.assertEqual(attached_payload([], ValueError), {})
        self.assertEqual(attached_payload([{'name': 'a.txt', 'text': 'x'}], ValueError),
                         {'attached_file_text': [{'name': 'a.txt', 'text': 'x'}]})
        for files in ([{'name': 'a.txt', 'text': 'x'}] * 3, [{'name': 'a.txt', 'text': 'x' * (MAX_TOTAL_CHARS + 1)}],
                      [{'name': 'a.txt', 'text': 'x', 'url': 'https://' + HOST}], [{'name': 'a\n.txt', 'text': 'x'}],
                      [{'name': 'a.txt', 'text': token()}], 'text'):
            with self.subTest(files=str(files)[:40]), self.assertRaises(ValueError):
                attached_payload(files, ValueError)


class TransportTests(unittest.TestCase):
    def test_deadline_transport_returns_the_redirect_and_honours_the_read_limit(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from teams_assistant.graph import deadline_transport

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                redirect = self.path == '/first'
                self.send_response(302 if redirect else 200)
                if redirect:
                    self.send_header('Location', 'https://' + HOST + '/download/0')
                self.send_header('Set-Cookie', 'session=fixture')
                self.end_headers()
                if not redirect:
                    self.wfile.write(b'a' * 64)

            def log_message(self, *args):
                pass

        server = HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = 'http://127.0.0.1:' + str(server.server_port)
        status, headers, _ = deadline_transport('GET', base + '/first', {}, None, time.monotonic() + 20,
                                                keep=('location',), limit=11)
        self.assertEqual((status, {key.lower(): value for key, value in headers.items()}),
                         (302, {'location': 'https://' + HOST + '/download/0'}))
        status, headers, body = deadline_transport('GET', base + '/file', {}, None, time.monotonic() + 20,
                                                   keep=('location',), limit=11)
        self.assertEqual((status, headers, body), (200, {}, b'a' * 11))   # Read stops at the limit; other headers dropped.


class ScopeTests(unittest.TestCase):
    def test_chat_sign_in_scopes_are_unchanged_and_files_use_their_own_vault(self):
        self.assertEqual(BASE_SCOPES, ('openid', 'profile', 'offline_access', 'User.Read', 'Chat.Read', 'ChatMessage.Send'))
        config = {'client_id': '33333333-3333-4333-8333-333333333333', 'tenant_id': TENANT}
        chat = OAuthClient(config, TokenVault(Path('unused-chat.vault')))
        self.assertNotIn('Files.Read.All', chat.scopes)
        files = OAuthClient({**config, 'graph_scopes': sorted(FILE_SCOPES)}, TokenVault(Path('unused-file.vault')))
        self.assertEqual(files.scopes, (*BASE_SCOPES, 'Files.Read.All'))
        import teams_reply
        graph = teams_reply.build_graph(config, Path('state-root'), chat)
        self.assertIs(graph.base_graph.oauth, chat)
        self.assertEqual(graph.file_access.files_graph.oauth.vault.path.name, 'file-tokens.dpapi')
        self.assertIn('Files.Read.All', graph.file_access.files_graph.oauth.scopes)
        self.assertNotIn('Files.Read.All', graph.channel_graph.oauth.scopes)


if __name__ == '__main__':
    unittest.main()
