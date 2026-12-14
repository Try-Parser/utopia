"""Shared offline harness for the Jarvis tests: the owner's private chat, a coworker 1:1 and a per-chat fake Graph."""
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / 'tests'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
import test_teams_assistant_engine as eng
from teams_assistant.engine import Assistant
from teams_assistant.graph import ApiError
from teams_assistant.state import Store

OWNER = 'a1b2c3d4-1111-4111-8111-000000000001'
SAM = 'b1b2c3d4-3333-4333-8333-000000000003'
LEE = 'c1b2c3d4-4444-4444-8444-000000000004'
START = 190000
DRAFT = 'The build is fixed now; you can deploy.'


def at(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


class JarvisGraph(eng.FakeGraph):
    """Two 1:1 chats with per-chat messages; every send is recorded with its chat and Teams time."""
    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.people = {'chat': ['me', OWNER], 'samchat': ['me', SAM]}
        self.types = {'chat': 'oneOnOne', 'samchat': 'oneOnOne'}
        self.by_chat = {'chat': [], 'samchat': []}
        self.posted, self.fail_post, self.names = [], None, {SAM: 'Sam Rivera', OWNER: 'Owner Alias', LEE: 'Lee Chan'}

    def chats(self):
        return [{'id': chat, 'chatType': kind} for chat, kind in self.types.items()]

    def get_chat(self, chat_id):
        return {'id': chat_id, 'chatType': self.types[chat_id]}

    def members(self, chat):
        return [{'userId': user, 'tenantId': eng.TENANT, 'email': user[:8] + '@example.com'} for user in self.people[chat]]

    def messages(self, chat, since=None):
        return [m for m in self.by_chat[chat] if since is None or m['createdDateTime'] > since]

    def get_chat_message(self, chat_id, message_id):
        return next(item for item in self.by_chat[chat_id] if item['id'] == message_id)

    def message_context(self, destination):
        return list(self.by_chat[destination['chat_id']])

    def say(self, chat, identity, sender, when, text):
        item = eng.message(identity, sender, when, text)
        item['from']['user']['displayName'] = self.names.get(sender, sender)
        self.by_chat[chat].append(item)
        return item

    def send_chat(self, chat, reply):
        self.posted.append((chat, reply))
        if self.fail_post and self.fail_post[0] == chat:   # (chat, error): only that chat's sends fail.
            raise self.fail_post[1]
        sent = eng.message('sent-%d' % len(self.posted), 'me', self.clock(), reply)
        self.by_chat[chat].append(sent)
        return {'id': sent['id']}

    def send_chat_reply(self, chat, source_id, reply):
        self.quoted.append((chat, source_id, reply))
        return self.send_chat(chat, reply)


class JarvisAI(eng.FakeAI):
    """Names the person for 'reply to <name> that ...' and writes the draft; records every tool-free question."""
    def __init__(self):
        super().__init__()
        self.draft, self.briefing = DRAFT, 'Sam asked about the deploy and is waiting.'

    def classify(self, q, history=(), **inputs):
        self.classifications += 1
        send_to = q.split(' that ')[0][len('reply to '):] if q.casefold().startswith('reply to ') else ''
        return {'project_related': False, 'query': q, 'private_ask': 'none', 'banter': False, 'send_to': send_to}

    def answer_without_tools(self, q, history=(), **inputs):
        self.tool_free.append((q, history, inputs))
        reply = self.briefing if 'inbox_messages' in inputs else self.draft
        return {'decision': 'general', 'reply': reply, 'source_ids': []}, []

    def investigate(self, q, knowledge, history=(), **inputs):
        return {'decision': 'general', 'reply': 'Noted.', 'source_ids': []}, []


class JarvisCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = START
        self.graph, self.ai = JarvisGraph(lambda: self.now), JarvisAI()
        self.store = Store(Path(self.temp.name) / 'state.sqlite', clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.config = {'tenant_id': eng.TENANT, 'send_mode': 'auto', 'pause_on_manual_reply': True,
                       'reply_behavior': {'native_owner_user_ids': [OWNER], 'acknowledgement': False}}
        self.worker = Assistant(self.config, self.graph, eng.FakeKnowledge(), self.ai, self.store, clock=lambda: self.now)
        self.worker.initialize()
        self.now = START + 1000
        self.serial = 0

    def owner_says(self, text, when=None):
        self.serial += 1
        when = self.now + 1 if when is None else when   # Teams time moves on between turns.
        self.graph.say('chat', 'o%d' % self.serial, OWNER, when, text)
        self.now = max(self.now, when) + 5
        self.worker.cycle()
        return self.row('o%d' % self.serial)

    def row(self, source):
        value = self.store.db.execute('SELECT * FROM messages WHERE source_id=?', (source,)).fetchone()
        return dict(value) if value else None

    def last_owner_reply(self):
        return self.graph.by_chat['chat'][-1]['body']['content']

    def sam_waiting(self, state='queued'):
        """A message Sam sent that waits for an answer (due later, so this test's cycles never answer it)."""
        created = at(self.now - 600)
        self.store.ingest('chat:samchat', created, [{'id': 's1', 'sender': SAM, 'sender_name': 'Sam Rivera',
                          'question': 'Is the build fixed?', 'created': created,
                          'destination': {'kind': 'chat', 'chat_id': 'samchat'}, 'source_revision': 'r',
                          'parent_key': None, 'parent_known': False}])
        key = self.row('s1')['key']
        self.store.update(key, state, next_attempt=self.now + 10 ** 6)
        return key


def apierror(status=None, uncertain=False):
    return ApiError('fixture', status=status, uncertain=uncertain)
