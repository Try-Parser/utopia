"""Voice on the desktop: speech child protocol, request hand-off, answer wait and the Hold to talk control."""
import base64
from contextlib import closing, contextmanager
import json
from pathlib import Path
import queue
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import voice, voice_intake
from teams_assistant.desktop_voice import (CHECKING, NO_CHAT, NOT_WINDOWS, PHASES, READY, STARTING, STOPPED,
                                           VoiceTalk, voice_readiness)
from teams_assistant.state import Store


class FakeChild:
    """Stands in for the PowerShell child: prints `ready`, then its final line only after the release newline."""
    def __init__(self, ready=None, final=None, answers_release=True):
        self.lines = queue.Queue()
        self.final, self.answers_release, self.written, self.returncode = final, answers_release, b'', None
        if ready is not None:
            self.lines.put(json.dumps(ready).encode() + b'\n')
        self.stdout = SimpleNamespace(readline=self._readline)
        self.stdin = SimpleNamespace(write=self._write, close=lambda: None)

    def _readline(self):
        line = self.lines.get()
        return line if line is not None else b''

    def _write(self, data):
        self.written += data
        if data == b'\n' and self.answers_release and self.final is not None:
            self.lines.put(json.dumps(self.final).encode() + b'\n')

    def poll(self):
        return self.returncode

    def finish(self):
        self.lines.put(None)


def spawner(child, record):
    @contextmanager
    def spawn(command, **options):
        record.append((command, options))
        try:
            yield child
        finally:
            child.finish()
    return spawn


class SpeechChild(unittest.TestCase):
    def test_command_is_fixed_powershell_with_the_script_encoded(self):
        command = voice.powershell_command(voice.LISTEN_SCRIPT)
        self.assertTrue(command[0].replace('\\', '/').endswith('System32/WindowsPowerShell/v1.0/powershell.exe'))
        self.assertEqual(command[1:7], ['-NoLogo', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                                        '-EncodedCommand'])
        self.assertEqual(base64.b64decode(command[7]).decode('utf-16-le'), voice.LISTEN_SCRIPT)

    def test_listen_script_stops_before_it_prints_and_uses_only_local_speech(self):
        script = voice.LISTEN_SCRIPT
        self.assertLess(script.index('ReadLineAsync'), script.index('RecognizeAsync('))
        self.assertLess(script.index('RecognizeAsyncStop()'), script.index('Say @{text='))
        self.assertIn('SetInputToDefaultAudioDevice()', script)
        self.assertIn('FromSeconds(31)', script)
        self.assertIn('Confidence -ge 0.1 }', script)   # Room noise is not a question.
        for remote in ('Windows.Media', 'http', 'Azure', 'SetInputToWaveFile', 'Out-File', 'Set-Content'):
            self.assertNotIn(remote, script + voice.SPEAK_SCRIPT)

    def test_clean_text_drops_hidden_and_control_characters(self):
        self.assertEqual(voice.clean_text('  what​’s‮ new\x07\n today  ', 100), 'what’s new today')
        self.assertEqual(voice.clean_text('a' * 50, 10), 'a' * 10)

    def test_release_writes_the_stop_line_and_returns_the_heard_text(self):
        child, record, ready = FakeChild({'ready': True, 'recognizer': 'MS-1033-80-DESK'}, {'text': " what's new "}), [], []
        release = threading.Event()
        threading.Timer(0.05, release.set).start()
        heard = voice.listen(release, on_ready=ready.append, spawn=spawner(child, record), grace=1)
        self.assertEqual((heard, ready, child.written), ("what's new", ['MS-1033-80-DESK'], b'\n'))
        self.assertEqual(record[0][1]['stdin'], voice.subprocess.PIPE)

    def test_cap_ends_listening_without_a_release(self):
        child = FakeChild({'ready': True}, {'text': 'long question'})
        started = time.monotonic()
        heard = voice.listen(threading.Event(), spawn=spawner(child, []), cap=0.05, grace=1)
        self.assertEqual(heard, 'long question')
        self.assertLess(time.monotonic() - started, 1)

    def test_a_child_that_does_not_print_after_release_is_abandoned_within_the_grace(self):
        child = FakeChild({'ready': True}, {'text': 'late'}, answers_release=False)
        release, started = threading.Event(), time.monotonic()
        release.set()
        with self.assertRaises(voice.VoiceError) as raised:
            voice.listen(release, spawn=spawner(child, []), grace=0.2)
        self.assertEqual(raised.exception.code, 'speech_failed')
        self.assertLess(time.monotonic() - started, 1)

    def test_missing_microphone_is_reported_in_plain_words(self):
        child = FakeChild({'error': 'no_microphone'})
        with self.assertRaises(voice.VoiceError) as raised:
            voice.listen(threading.Event(), spawn=spawner(child, []), ready_timeout=1)
        self.assertIn('microphone', raised.exception.message)
        self.assertEqual(child.written, b'')

    def test_speak_sends_the_text_on_stdin_and_stop_cuts_it_short(self):
        child, stop = FakeChild(), threading.Event()
        stop.set()
        started = time.monotonic()
        voice.speak('Two people wrote\x00 to you.', stop, spawn=spawner(child, []))
        self.assertEqual(child.written, b'Two people wrote to you.')
        self.assertLess(time.monotonic() - started, 1)


class RequestHandOff(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = Path(self.folder.name) / 'delivery.sqlite3'
        Store(self.path).close()

    def tearDown(self):
        self.folder.cleanup()

    def put_meta(self, key, value):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('INSERT INTO metadata VALUES (?,?)', (key, value))

    def test_owner_chat_is_known_only_from_a_recorded_object(self):
        self.assertFalse(voice.owner_chat_known(self.path))
        self.put_meta('owner_chat', 'not json')
        self.assertFalse(voice.owner_chat_known(self.path))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE metadata SET value=? WHERE key='owner_chat'", (json.dumps({'chat': '19:a', 'alias': 'u'}),))
        self.assertTrue(voice.owner_chat_known(self.path))
        self.assertFalse(voice.owner_chat_known(Path(self.folder.name) / 'missing.sqlite3'))

    def test_request_is_the_agreed_metadata_entry(self):
        request_id = voice.queue_request(self.path, ' what​’s new ', now=1765700000)
        with closing(sqlite3.connect(self.path)) as db, db:
            rows = db.execute("SELECT key,value FROM metadata WHERE key LIKE 'voice-request:%'").fetchall()
        self.assertEqual([row[0] for row in rows], ['voice-request:' + request_id])
        self.assertEqual(json.loads(rows[0][1]), {'text': 'what’s new', 'at': '2025-12-14T08:13:20Z'})

    def test_a_spoken_yes_is_queued_like_any_question(self):
        voice.queue_request(self.path, 'yes')
        with closing(sqlite3.connect(self.path)) as db, db:
            (value,) = db.execute("SELECT value FROM metadata WHERE key LIKE 'voice-request:%'").fetchone()
        self.assertEqual(json.loads(value)['text'], 'yes')

    def test_questions_the_worker_has_not_picked_up_are_bounded(self):
        for index in range(voice.MAX_WAITING_REQUESTS):
            voice.queue_request(self.path, 'question ' + str(index))
        with self.assertRaises(voice.VoiceError) as raised:
            voice.queue_request(self.path, 'one more')
        self.assertEqual(raised.exception.code, 'busy')

    def test_the_desktop_never_creates_the_worker_store(self):
        missing = Path(self.folder.name) / 'none' / 'delivery.sqlite3'
        with self.assertRaises(voice.VoiceError):
            voice.queue_request(missing, 'hello')
        self.assertFalse(missing.exists())

    def test_answer_reader_is_the_worker_reader(self):
        self.assertIs(voice.READ_VOICE_REPLY, voice_intake.read_voice_reply)
        waiting = voice.queue_request(self.path, 'what is new')
        self.assertIsNone(voice.read_reply(self.path, waiting))   # Not picked up yet.
        answered = '0b8f8e1e-3c1a-4d2b-9f3e-2a1b0c9d8e7f'
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('INSERT INTO messages(key,conversation,source_id,destination,sender,question,created,'
                       'state,reply,updated) VALUES (?,?,?,?,?,?,?,?,?,?)',
                       ('hashed', 'c', 'voice:' + answered, '{}', 's', 'what is new', '2026-12-14', 'sent',
                        'You asked (voice): what is new\n\nTwo people wrote.', 0))
        self.assertEqual(voice.read_reply(self.path, answered), 'Two people wrote.')
        self.assertEqual(voice.read_reply(self.path, answered, reader=lambda db, request: 'x:' + request),
                         'x:' + answered)

    def test_the_worker_accepts_what_the_desktop_writes(self):
        request_id = voice.queue_request(self.path, ' what\u200b’s new ', now=time.time())
        with closing(sqlite3.connect(self.path)) as db:
            raw = db.execute('SELECT value FROM metadata WHERE key=?', ('voice-request:' + request_id,)).fetchone()[0]
        chat = {'chat_id': '19:owner', 'alias': 'alias-id', 'name': 'Owner'}
        record = voice_intake._record('voice-request:' + request_id, raw, chat, time.time())
        self.assertEqual((record['id'], record['question']), ('voice:' + request_id, 'what’s new'))

def drain(session, until, timeout=3):
    seen, deadline = [], time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            event = session.events.get(timeout=0.05)
        except queue.Empty:
            continue
        seen.append(event)
        if event[0] in until:
            return seen
    raise AssertionError('no final event: ' + repr(seen))


class Session(unittest.TestCase):
    def make(self, heard='what is new', answers=('', None, 'Two people wrote.'), **options):
        calls = {'queued': [], 'spoken': []}
        replies = iter(answers)

        def listen(release, on_ready):
            on_ready('MS-1033-80-DESK')
            release.wait(2)
            return heard

        def ask(path, text):
            calls['queued'].append((path, text))
            return 'r1'
        read = options.pop('read', lambda path, request_id: next(replies, None))
        session = voice.VoiceSession(lambda: 'store', listen=listen, queue_request=ask, read_reply=read,
                                     speak=lambda text, stop: calls['spoken'].append(text), poll_seconds=0.01,
                                     **options)
        return session, calls

    def test_one_question_end_to_end(self):
        session, calls = self.make(answers=(None, None, 'Two people wrote.'))
        self.assertTrue(session.press())
        self.assertTrue(session.listening)
        self.assertFalse(session.press())   # A second press while listening does nothing.
        session.release()
        kinds = [event[0] for event in drain(session, ('done',))]
        self.assertEqual(kinds, ['listening', 'heard', 'asked', 'answer', 'speaking', 'done'])
        self.assertEqual((calls['queued'], calls['spoken']), ([('store', 'what is new')], ['Two people wrote.']))

    def test_the_cap_ends_listening_without_a_release(self):
        session = voice.VoiceSession(lambda: 'store', listen=lambda release, on_ready: 'capped question',
                                     queue_request=lambda path, text: 'r1', read_reply=lambda path, request: None,
                                     poll_seconds=0.01)
        session.press()
        drain(session, ('asked',))
        self.assertTrue(session.thread.is_alive())   # Still waiting for the answer...
        self.assertFalse(session.listening)          # ...but no longer listening, so a new press works.
        self.assertTrue(session.press())
        session.close()

    def test_nothing_heard_asks_nothing(self):
        session, calls = self.make(heard='')
        session.press(); session.release()
        self.assertEqual(drain(session, ('nothing',))[-1], ('nothing',))
        self.assertEqual(calls['queued'], [])

    def test_an_answer_withheld_by_the_worker_is_not_spoken(self):
        session, calls = self.make(answers=('',))
        session.press(); session.release()
        self.assertEqual(drain(session, ('no_answer',))[-1], ('no_answer',))
        self.assertEqual(calls['spoken'], [])

    def test_the_wait_for_an_answer_is_bounded(self):
        session, _ = self.make(read=lambda path, request_id: None, wait_seconds=0.05)
        session.press(); session.release()
        self.assertEqual(drain(session, ('still_waiting',))[-1], ('still_waiting',))

    def test_errors_reach_the_panel_in_plain_words(self):
        session = voice.VoiceSession(lambda: 'store', listen=lambda release, on_ready: (_ for _ in ()).throw(
            voice.VoiceError('no_microphone')))
        session.press()
        self.assertEqual(drain(session, ('error',))[-1], ('error', voice.MESSAGES['no_microphone']))

    def test_a_new_press_while_waiting_drops_the_old_step_and_its_events(self):
        session, calls = self.make(read=lambda path, request_id: None)
        session.press(); session.release()
        drain(session, ('asked',))
        old = session.events
        self.assertTrue(session.press())
        self.assertIsNot(session.events, old)
        session.release()
        self.assertEqual(drain(session, ('asked',))[-1][0], 'asked')
        self.assertEqual(len(calls['queued']), 2)


class Readiness(unittest.TestCase):
    def test_reasons(self):
        running = {'active': True, 'fresh': True, 'label': 'Listening'}
        cases = [((running, True, False), (False, NOT_WINDOWS)), ((None, True), (False, CHECKING)),
                 (({'active': False, 'label': 'Stopped'}, True), (False, STOPPED)),
                 (({'active': True, 'fresh': True, 'label': 'Stopped'}, True), (False, STARTING)),
                 (({'active': True, 'fresh': False, 'label': 'Listening'}, True), (False, STARTING)),
                 (({**running, 'label': 'Working'}, None), (False, CHECKING)),
                 ((running, False), (False, NO_CHAT)), ((running, True), (True, READY))]
        for arguments, expected in cases:
            self.assertEqual(voice_readiness(*arguments), expected, arguments)


class Recorder:
    """A ttk widget stand-in that records state and text."""
    def __init__(self, text=''):
        self.text, self.states = text, set()

    def state(self, changes):
        for change in changes:
            (self.states.discard(change[1:]) if change.startswith('!') else self.states.add(change))

    def instate(self, states):
        return all(state in self.states for state in states)

    def configure(self, text):
        self.text = text

    def cget(self, name):
        return self.text


class Var:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


def make_companion(view, owner_chat=True, listen=True):
    """A VoiceTalk with recorder widgets, a fake session and a fake name listener (its wants are recorded)."""
    companion = VoiceTalk()
    session = SimpleNamespace(listening=False, presses=0, releases=0, heard=[], events=queue.Queue())

    def press(heard=None):
        session.presses += 1
        session.heard.append(heard)
        session.listening = heard is None
        return True

    def release():
        session.releases += 1
        session.listening = False
    session.press, session.release = press, release
    companion.voice_session, companion.view, companion.voice_owner_chat = session, view, owner_chat
    companion.voice_phase, companion.voice_note = 'idle', ''
    companion.voice_button, companion.voice_status = Recorder('Hold to talk'), Recorder()
    companion.voice_switch, companion.voice_wake_status, companion.voice_bar = Recorder(), Recorder(), object()
    companion.voice_listen, companion.voice_listen_pending, companion.voice_wake_state = Var(listen), None, 'starting'
    companion.wants = []
    companion.voice_wake = SimpleNamespace(want=companion.wants.append, events=queue.Queue())
    companion.presence = SimpleNamespace(activity=lambda: None)
    companion.notes = []
    companion._notify = lambda text, key: companion.notes.append(text)
    companion.clock = time.monotonic
    companion.voice_hold, companion.voice_key_job, companion.jobs = None, None, []
    companion.root = SimpleNamespace(after=lambda delay, job: companion.jobs.append(job) or 'job',
                                     after_cancel=lambda job: companion.jobs.clear())
    companion._voice_render()
    return companion, session


class Control(unittest.TestCase):
    def make(self, view, owner_chat=True):
        return make_companion(view, owner_chat)

    def test_space_hold_survives_key_repeat_and_ends_on_release_or_focus_loss(self):
        with mock.patch('teams_assistant.desktop_voice.os.name', 'nt'):
            companion, session = self.make({'active': True, 'fresh': True, 'label': 'Listening'})
            companion._voice_key_down()
            for _ in range(3):   # Windows auto-repeat may send a release before each repeated press.
                companion._voice_key_up()
                companion._voice_key_down()
            self.assertEqual((session.presses, session.releases, companion.jobs), (1, 0, []))
            companion._voice_key_up()
            companion.jobs.pop()()
            self.assertEqual((session.releases, companion.voice_hold), (1, None))
            companion._voice_key_down()
            companion._voice_focus_out()
            self.assertEqual(session.releases, 2)

    def test_a_mouse_hold_ignores_focus_loss_and_ends_on_button_release(self):
        with mock.patch('teams_assistant.desktop_voice.os.name', 'nt'):
            companion, session = self.make({'active': True, 'fresh': True, 'label': 'Listening'})
            companion._voice_press('mouse')
            companion._voice_focus_out()
            self.assertEqual(session.releases, 0)
            self.assertEqual(companion._voice_release(), 'break')
            self.assertEqual(session.releases, 1)

    def test_stopped_replies_disable_the_button_with_the_reason(self):
        with mock.patch('teams_assistant.desktop_voice.os.name', 'nt'):
            companion, session = self.make({'active': False, 'label': 'Stopped'})
            self.assertEqual((companion.voice_button.states, companion.voice_status.text), ({'disabled'}, STOPPED))
            self.assertEqual(companion._voice_press('mouse'), 'break')
        self.assertEqual(session.presses, 0)

    def test_hold_and_let_go(self):
        with mock.patch('teams_assistant.desktop_voice.os.name', 'nt'):
            companion, session = self.make({'active': True, 'fresh': True, 'label': 'Listening'})
            self.assertEqual((companion.voice_button.states, companion.voice_status.text), (set(), READY))
            companion._voice_press('mouse')
            self.assertEqual((companion.voice_button.text, companion.voice_status.text),
                             ('Let go to ask', PHASES['starting']))
            self.assertIn('pressed', companion.voice_button.states)
            companion._voice_event(('listening',))
            self.assertEqual(companion.voice_status.text, PHASES['listening'])
            companion._voice_end_hold()
            self.assertEqual((session.releases, companion.voice_button.text, companion.voice_status.text),
                             (1, 'Hold to talk', PHASES['stopping']))
            companion._voice_event(('heard', 'what’s new'))
            self.assertEqual(companion.notes, ['You said: “what’s new”'])
            companion._voice_event(('asked', 'what’s new'))
            self.assertEqual(companion.voice_status.text, PHASES['asked'])
            companion._voice_event(('answer', 'Two people wrote.'))
            companion._voice_event(('done',))
            self.assertEqual((companion.notes[-1], companion.voice_status.text), ('Two people wrote.', PHASES['done']))

    def test_errors_and_stopped_worker_after_an_answer(self):
        with mock.patch('teams_assistant.desktop_voice.os.name', 'nt'):
            companion, _ = self.make({'active': True, 'fresh': True, 'label': 'Listening'})
            companion._voice_event(('error', voice.MESSAGES['no_microphone']))
            self.assertEqual(companion.voice_status.text, voice.MESSAGES['no_microphone'])
            companion.view = {'active': False, 'label': 'Stopped'}
            companion._voice_render()
            self.assertEqual((companion.voice_button.states, companion.voice_status.text), ({'disabled'}, STOPPED))

if __name__ == '__main__':
    unittest.main()
