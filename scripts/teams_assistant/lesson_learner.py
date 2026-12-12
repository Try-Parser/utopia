"""The live worker's learning passes; lessons.py is the store.

Two ways in: the owner answering a message himself (owner_reply, engine pause), and the next message after each
delivered reply (outcome). The next message is the first of: a recorded message from the same coworker, a recorded
message from an owner alias (its quote-stripped body; lessons stay with that chat and sender), or a message from the
owner's main account, which is never recorded, so one bounded chat read per step finds it. A main-account message
counts as the owner's own only when it is none of the bot's sends (H1) and only its own body is used (H2). Learning
runs after delivery on a separate thread; a failure means no lesson, never a held or delayed reply.
"""
from datetime import datetime, timezone
import json
import re
import threading

from .formatting import text_body, timestamp
from .learning import created_epoch
from .lessons import (CHANGED_SOURCE, LEARN_POLICY, LEARN_SCHEMA, MAX_OWNER_JOBS, MAX_PASS_SECONDS, OUTCOME_WINDOW_DAYS,
                      add, digest, learned, learning_prompt, local_infer, normalized, retire_changed, select_for_reply)
from .privacy import WITHHELD, blocks_request, contains_sensitive_material
from .resource_limits import SENT_ID_CANDIDATES

RECHECK_SECONDS = 600   # A sent reply whose chat had no judging message yet is read again at most every ten minutes.


def owner_body(message):
    """Only the owner's own words: quoted parts, previews and attachments are coworker-controlled."""
    body = message.get('body') if isinstance(message, dict) else None
    if not isinstance(body, dict) or not isinstance(body.get('content'), str) or len(body['content']) > 32768:
        return ''
    content = body['content']
    if body.get('contentType') == 'html':
        content = re.sub(r'(?is)<(blockquote|attachment)\b.*?</\1\s*>|<(?:attachment|img)\b[^>]*/?>', ' ', content)
    return text_body({'body': {'contentType': body.get('contentType'), 'content': content}})[:4000]


def remember_native_learning(engine, message_key):
    """After a delivery: keep a native run's per-chat notes; a reply sent while learning is off is never judged later."""
    saved = engine.store.get(message_key)
    if not saved or saved['state'] != 'sent' or saved.get('reply_route') in ('blocked', 'inbox'):
        return
    if not engine.behavior.get('conversation_learning', True):
        db = getattr(engine.store, 'db', None)
        if db is not None:
            with db:   # C4: switching learning back on later never judges this reply.
                db.execute("UPDATE messages SET lesson_pass='off' WHERE key=? AND lesson_pass IS NULL", (message_key,))
        return
    if not callable(getattr(engine.store, 'remember_native_lessons', None)):
        return
    try:
        from .native_agent import load_native_completion
        directory = getattr(engine.knowledge, 'action_state', None)
        if directory is None:
            return
        completion = load_native_completion(directory, message_key)
        if completion is None:
            return
        metadata = completion[2]
        engine.store.remember_native_lessons(message_key, metadata.get('learning_notes', ()),
                                             source_id=metadata.get('source_id', ''))
        engine.errors.pop('learning', None)
    except Exception:
        # A learning failure cannot turn an already sent message into a queued delivery or repeat a completed native job.
        engine._error('learning', 'Native conversation lesson could not be retained')


def _utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


class LessonLearner:
    """Owned by the live worker only; replay and benchmark assistants never construct one."""

    def __init__(self, assistant, infer=None, clock=None):
        self.assistant = assistant
        self.infer = infer if infer is not None else local_infer(assistant.ai)
        self.clock = clock or assistant.clock
        self.owner_jobs = []
        self.running = None
        self.recheck_at = {}

    @property
    def enabled(self):
        return self.infer is not None and self.assistant.behavior.get('conversation_learning', True) is not False

    def _owners(self):
        return {self.assistant.user, *self.assistant.behavior.get('native_owner_user_ids', ())} - {None}

    def for_reply(self, row):
        """Never blocks a reply: any failure means no lessons for this one."""
        try:
            store = self.assistant.store
            return select_for_reply(store.db, row['conversation'], row['sender'], row['question'],
                                    self.clock(), store._learning_cutoff()) if self.enabled else []
        except Exception:
            return []

    def _claim(self, key, mark):
        db = self.assistant.store.db
        with db:
            return db.execute('UPDATE messages SET lesson_pass=? WHERE key=? AND lesson_pass IS NULL', (mark, key)).rowcount == 1

    def _mid_send(self, conversation):
        return self.assistant.store.db.execute('''SELECT 1 FROM messages WHERE conversation=? AND state IN ('sending','uncertain')
            UNION ALL SELECT 1 FROM progress WHERE conversation=? AND state IN ('sending','uncertain') LIMIT 1''',
            (conversation, conversation)).fetchone() is not None

    def _bot_text(self, conversation, text):
        norm = normalized(text)
        sent = self.assistant.store.db.execute('''SELECT reply FROM messages WHERE conversation=? AND reply IS NOT NULL
            UNION ALL SELECT reply FROM progress WHERE conversation=?''', (conversation, conversation))
        return not norm or any(normalized(value or '') == norm for (value,) in sent)

    def _quiet(self, conversation, text):
        """H1: nothing in this chat is mid-send, and the text is none of the bot's own stored sends."""
        return not self._mid_send(conversation) and not self._bot_text(conversation, text)

    def capture_owner_reply(self, row, destination, recent, message):
        """The owner answered a message himself (engine pauses the bot): queue one owner_reply pass."""
        try:
            saved = self.assistant.store.get(row['key']) or {}   # H3: the saved route and text, never the row read earlier.
            if not self.enabled or saved.get('reply_route') in ('blocked', 'inbox') or saved.get('question') in ('', None, WITHHELD):
                return
            if not self._claim(row['key'], 'owner_reply'):
                return
            from .reply_followup import direct_reference
            kind = 'channel'
            if destination.get('kind') == 'chat':
                chat = self.assistant.graph.get_chat(destination['chat_id']) if callable(getattr(self.assistant.graph, 'get_chat', None)) else None
                kind = chat.get('chatType') if isinstance(chat, dict) and chat.get('chatType') in ('oneOnOne', 'group', 'meeting') else 'group'
            reference = direct_reference(message, kind)
            quoted = reference['unambiguous'] and reference['id'] == row['source_id']
            if not quoted:
                # H2: in a 1:1 chat the owner's first message after the question, with nothing in between, also counts.
                source, answered = timestamp(row['created']), timestamp(message.get('createdDateTime'))
                between = [item for item in recent if isinstance(item, dict) and item.get('id') != message.get('id')
                           and isinstance(item.get('createdDateTime'), str)
                           and source < timestamp(item['createdDateTime']) <= answered]
                if kind != 'oneOnOne' or between:
                    return
            text = owner_body(message)
            if not text or blocks_request(text) or contains_sensitive_material(text) or not self._quiet(row['conversation'], text):
                return
            if len(self.owner_jobs) < MAX_OWNER_JOBS:
                self.owner_jobs.append({'source': 'owner_reply', 'key': row['key'], 'question': saved['question'],
                    'draft': saved.get('reply') or '', 'response': text, 'author': 'owner', 'judge_key': None})
        except Exception:
            return  # Learning failure is no lesson; the pause itself already happened.

    def _recorded(self, row):
        """The next recorded message after delivery from the same coworker or an owner alias ('wait' while unsettled)."""
        db = self.assistant.store.db
        sent = row['sending_at'] or row['updated']
        owners = self._owners()
        for item in db.execute('''SELECT key,source_id,sender,question,created,state,last_error,reply_route FROM messages
                WHERE conversation=? AND key<>? AND created>=? ORDER BY created,key LIMIT 20''',
                (row['conversation'], row['key'], row['created'])).fetchall():
            stamp = created_epoch(item['created'])
            if stamp is None or stamp <= sent or item['sender'] not in {row['sender'], *owners}:
                continue
            if item['state'] not in ('sent', 'ignored', 'rejected'):
                return 'wait'
            if (item['last_error'] in CHANGED_SOURCE or item['reply_route'] in ('blocked', 'inbox')
                    or item['question'] in ('', WITHHELD) or blocks_request(item['question'])):
                return None
            return dict(item)
        return None

    def _judge(self, row, recorded):
        """One chat read: the owner's main-account message before any recorded one, else the recorded one.

        Returns a partial job, None (nothing to learn from yet) or 'wait' (the read failed or the chat is mid-send).
        """
        destination = json.loads(row['destination'])
        try:
            recent = self.assistant._recent(destination, since=row['created'])
        except Exception:
            return 'wait'
        recent = [item for item in recent if isinstance(item, dict)] if isinstance(recent, list) else []
        sent, user = row['sending_at'] or row['updated'], self.assistant.user
        limit = created_epoch(recorded['created']) if isinstance(recorded, dict) else None
        mains = []
        for item in recent:
            stamp = created_epoch(item.get('createdDateTime'))
            if (stamp is not None and stamp > sent and (limit is None or stamp < limit) and isinstance(item.get('id'), str)
                    and ((item.get('from') or {}).get('user') or {}).get('id') == user and not item.get('deletedDateTime')
                    and item.get('messageType', 'message') == 'message'):
                mains.append((stamp, item))
        mains.sort(key=lambda entry: entry[0])
        if mains:
            if self._mid_send(row['conversation']):
                return 'wait'
            automated = self.assistant.store.sent_ids(row['conversation'], destination=destination,
                                                      candidate_ids=[item['id'] for _, item in mains][:SENT_ID_CANDIDATES])
            for _, item in mains:
                text = owner_body(item)
                if (item['id'] in automated or not text or self._bot_text(row['conversation'], text)
                        or blocks_request(text) or contains_sensitive_material(text)):
                    continue   # The bot's own send, or nothing of the owner's own that can be learned from.
                return {'source': 'owner_reply', 'response': text, 'author': 'owner', 'judge_key': None, 'judge_digest': None}
        if not isinstance(recorded, dict):
            return None
        judged = {'judge_key': recorded['key'], 'judge_digest': digest(recorded['question'])}
        if recorded['sender'] == row['sender']:
            return {'source': 'outcome', 'response': recorded['question'], 'author': 'coworker', **judged}
        # S5: an owner alias's recorded text can quote coworkers: use only its own body and keep the lesson in that chat.
        alias = next((item for item in recent if item.get('id') == recorded['source_id']), None)
        text = owner_body(alias) if alias is not None else ''
        if not text or blocks_request(text) or contains_sensitive_material(text):
            return {'source': 'skip'}
        return {'source': 'outcome', 'response': text, 'author': 'owner', **judged}

    def _next_outcome(self):
        store = self.assistant.store
        now, cutoff = self.clock(), store._learning_cutoff()
        oldest = now - OUTCOME_WINDOW_DAYS * 86400
        self.recheck_at = {key: due for key, due in self.recheck_at.items() if due > now}
        waiting = []
        for row in store.db.execute('''SELECT key,conversation,sender,question,reply,created,sending_at,updated,destination
                FROM messages WHERE state='sent' AND action='reply' AND reply IS NOT NULL AND question<>''
                AND question<>? AND reply_route IS NOT 'blocked' AND reply_route IS NOT 'inbox' AND response_id IS NOT NULL
                AND lesson_pass IS NULL AND created>=? ORDER BY created DESC,key DESC''', (WITHHELD, _utc(max(oldest, cutoff)))).fetchall():
            created = created_epoch(row['created'])
            if created is None or created <= cutoff or created < oldest:
                continue
            recorded = self._recorded(row)
            # A chat read again only after the interval, or at once when a recorded next message has appeared since.
            if recorded != 'wait' and (row['key'], recorded and recorded['key']) not in self.recheck_at:
                waiting.append((recorded is None, row, recorded))
        # One chat read per step: replies that already have a recorded next message first, then the others in turn.
        for _, row, recorded in sorted(waiting, key=lambda entry: entry[0])[:1]:
            judge = self._judge(row, recorded)
            if not isinstance(judge, dict):
                self.recheck_at[(row['key'], recorded and recorded['key'])] = now + RECHECK_SECONDS
                return None
            if not self._claim(row['key'], 'outcome') or judge['source'] == 'skip':
                return None
            return {'key': row['key'], 'question': row['question'], 'draft': row['reply'], **judge}
        return None

    def _write(self, job, lessons):
        store = self.assistant.store
        if not self.enabled or not lessons:
            return
        row = store.get(job['key'])
        created = created_epoch(row['created']) if row else None
        if created is None or created <= store._learning_cutoff() or row['reply_route'] in ('blocked', 'inbox'):
            return
        if job['judge_key'] is None and not self._quiet(row['conversation'], job['response']):
            return
        if job['judge_key'] is not None:
            judge = store.get(job['judge_key'])
            if judge is None or judge['last_error'] in CHANGED_SOURCE or digest(judge['question']) != job['judge_digest']:
                return
        scoped = job['source'] == 'outcome'
        with store.db:
            for text, kind in lessons:
                add(store.db, text, kind, job['source'], now=self.clock(),
                    conversation=row['conversation'] if scoped else None, sender=row['sender'] if scoped else None,
                    evidence_key=job['key'], evidence=job['response'], judge_key=job['judge_key'],
                    judge_digest=job.get('judge_digest'))

    def step(self):
        """Main thread, after a delivery cycle: write a finished pass, start at most one new pass. Never waits."""
        try:
            store = self.assistant.store
            if not self.enabled:
                self.owner_jobs.clear()
                return
            with store.db:
                retire_changed(store.db)
            if self.running is not None:
                job, holder, thread, started = self.running
                if thread.is_alive() and self.clock() - started < MAX_PASS_SECONDS:
                    return
                self.running = None
                if not thread.is_alive():
                    self._write(job, holder.get('lessons', []))
            job = self.owner_jobs.pop(0) if self.owner_jobs else self._next_outcome()
            if job is None:
                return
            holder, infer = {}, self.infer
            prompt = learning_prompt(job)

            def run():
                try:
                    holder['lessons'] = learned(infer(prompt, LEARN_POLICY, LEARN_SCHEMA))
                except Exception:
                    holder['lessons'] = []  # Failure is no lesson.
            thread = threading.Thread(target=run, name='teams-learning', daemon=True)
            self.running = (job, holder, thread, self.clock())
            thread.start()
        except Exception:
            self.assistant._error('learning', 'Reply lesson could not be retained')
