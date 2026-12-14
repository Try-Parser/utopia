"""Saying the assistant's name: the wake child protocol, its keeper thread, the setting and the voice bar switch."""
import json
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import behavior, desktop_voice, voice, voice_wake
from teams_assistant.desktop_voice import PHASES, name_settings, wake_label
from test_teams_assistant_voice import FakeChild, make_companion, spawner

RUNNING = {'active': True, 'fresh': True, 'label': 'Listening',
           'settings': {'reply_behavior': {'assistant_name': 'Friday', 'listen_for_name': True}}}


def child_saying(*lines):
    child = FakeChild()
    for line in lines:
        child.lines.put(json.dumps(line).encode() + b'\n')
    return child


def events_until(listener, kind, timeout=3):
    seen, deadline = [], time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            seen.append(listener.events.get(timeout=0.05))
        except queue.Empty:
            continue
        if seen[-1][0] == kind:
            return seen
    raise AssertionError('no %s event: %r' % (kind, seen))


class WakeScript(unittest.TestCase):
    def test_script_uses_the_setting_a_name_grammar_and_a_dictation_filler(self):
        script = voice_wake.wake_script('Friday Bot')
        self.assertIn("$name = 'Friday Bot'", script)
        self.assertNotIn('__', script)
        self.assertIn('GrammarBuilder', script)
        self.assertIn("$filler.Name = 'filler'", script)
        self.assertIn('$engine.LoadGrammar($filler)', script)   # Without the filler, chatter is forced onto the name.
        self.assertIn("if ($confidence -lt 0.5) { continue }", script)
        self.assertIn('SetInputToDefaultAudioDevice()', script)
        for remote in ('Windows.Media', 'http', 'Azure', 'SetInputToWaveFile', 'Out-File', 'Set-Content'):
            self.assertNotIn(remote, script)

    def test_a_name_the_settings_would_refuse_falls_back_to_the_default(self):
        for bad in ("J4rvis", "x'; Remove-Item C:\\ -Recurse; '", 'a' * 31, '', None, 'Jarvis\u200b'):
            self.assertEqual(voice_wake.valid_name(bad), 'Jarvis', bad)
        self.assertEqual(voice_wake.valid_name('  Friday   Bot '), 'Friday Bot')


class AssistantNameSetting(unittest.TestCase):
    def test_defaults_and_validation(self):
        self.assertEqual({key: behavior.reply_behavior({})[key] for key in ('assistant_name', 'listen_for_name')},
                         {'assistant_name': 'Jarvis', 'listen_for_name': True})
        self.assertEqual(behavior.reply_behavior({'reply_behavior': {'assistant_name': ' Friday  Bot '}})
                         ['assistant_name'], 'Friday Bot')
        for bad in ('', 'J4rvis', 'a' * 31, 'Jarvis\u200b', 'Jar-vis'):
            with self.assertRaises(ValueError, msg=bad):
                behavior.reply_behavior({'reply_behavior': {'assistant_name': bad}})
        with self.assertRaises(ValueError):
            behavior.reply_behavior({'reply_behavior': {'listen_for_name': 'yes'}})

    def test_the_switch_saves_into_reply_behavior_and_keeps_everything_else(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'config.json'
            path.write_text(json.dumps({'provider': 'auto', 'reply_behavior': {'tone': 'direct'}}), encoding='utf-8')
            voice_wake.save_listening(path, False)
            saved = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(saved, {'provider': 'auto', 'reply_behavior': {'tone': 'direct', 'listen_for_name': False}})

    def test_name_settings_read_from_the_snapshot(self):
        self.assertEqual(name_settings(None), ('Jarvis', True))
        self.assertEqual(name_settings(RUNNING), ('Friday', True))
        self.assertEqual(name_settings({'settings': {'reply_behavior': {'listen_for_name': False}}}), ('Jarvis', False))


class Keeper(unittest.TestCase):
    def test_ready_name_and_question_reach_the_panel(self):
        child = child_saying({'ready': True}, {'wake': 0.9}, {'question': 'what is new\u200b'})
        listener = voice_wake.WakeListener(spawn=spawner(child, []), backoff=(0.01,))
        try:
            listener.want('Friday')
            self.assertEqual(events_until(listener, 'question'),
                             [('waiting', 'Friday'), ('wake',), ('question', 'what is new')])
            listener.want(None)
            self.assertEqual(events_until(listener, 'off'), [('off',)])
        finally:
            listener.close()

    def test_a_child_that_dies_is_restarted_with_backoff_and_reports_why(self):
        record = []
        listener = voice_wake.WakeListener(spawn=spawner(child_saying({'error': 'no_microphone'}), record),
                                           backoff=(0.05, 0.05))
        try:
            listener.want('Jarvis')
            events_until(listener, 'error')
            deadline = time.monotonic() + 3
            while len(record) < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertGreaterEqual(len(record), 2)
        finally:
            listener.close()

    def test_no_question_after_the_name_ends_the_child(self):
        child = child_saying({'ready': True}, {'wake': 0.9})
        with mock.patch.object(voice_wake, 'QUESTION_TIMEOUT', 0.1):
            listener = voice_wake.WakeListener(spawn=spawner(child, []), backoff=(5,))
            try:
                listener.want('Jarvis')
                self.assertEqual(events_until(listener, 'error')[-1], ('error', 'speech_failed'))
            finally:
                listener.close()

    def test_a_permanent_failure_is_not_retried_until_the_wish_changes(self):
        record = []

        def spawn(command, **options):
            record.append(command)
            return spawner(child_saying({'error': 'no_recognizer'}), [])(command, **options)
        listener = voice_wake.WakeListener(spawn=spawn, backoff=(0.01,))
        try:
            listener.want('Jarvis')
            self.assertEqual(events_until(listener, 'error')[-1], ('error', 'no_recognizer'))
            time.sleep(0.3)   # The 0.01 s backoff would have restarted it many times by now.
            self.assertEqual(len(record), 1)
            listener.want(None)
            listener.want('Jarvis')   # Off and on again (a Hold to talk, a switch flip): one new try.
            events_until(listener, 'error')
            time.sleep(0.1)
            self.assertEqual(len(record), 2)
        finally:
            listener.close()
        listener.thread.join(2)
        self.assertFalse(listener.thread.is_alive())


class Switch(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch('teams_assistant.desktop_voice.os.name', 'nt')
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_listens_only_when_on_running_and_not_paused(self):
        companion, session = make_companion(RUNNING)
        self.assertEqual(companion.wants[-1], 'Friday')
        companion.voice_wake_state = 'waiting'
        companion._voice_render()
        self.assertEqual(companion.voice_wake_status.text, 'Waiting for you to say “Friday”')
        self.assertEqual(companion.voice_switch.text, 'Answer when I say “Friday”')
        for phase in ('starting', 'listening', 'stopping', 'speaking'):
            companion._voice_show(phase)
            self.assertIsNone(companion.wants[-1], phase)
        companion._voice_show('wake')   # Recording the question after the name: keep the child.
        self.assertEqual(companion.wants[-1], 'Friday')
        companion.view = {**RUNNING, 'label': 'Stopped', 'active': False}
        companion._voice_render()
        self.assertIsNone(companion.wants[-1])
        companion, _ = make_companion({**RUNNING, 'settings': {'reply_behavior': {'listen_for_name': False}}},
                                      listen=False)
        self.assertEqual((companion.wants[-1], companion.voice_wake_status.text),
                         (None, 'Off. Hold the button to talk.'))
        companion, _ = make_companion(RUNNING)
        self.assertEqual(companion.wants[-1], 'Friday')
        companion.quitting = True
        companion._voice_render()
        self.assertIsNone(companion.wants[-1])

    def test_name_then_question_is_asked_without_a_new_recording(self):
        companion, session = make_companion(RUNNING)
        with mock.patch.object(desktop_voice, '_chime') as chime:
            companion._voice_wake_event(('wake',))
        chime.assert_called_once()
        self.assertEqual((companion.voice_phase, companion.voice_status.text), ('wake', PHASES['wake']))
        companion._voice_wake_event(('question', 'what is new'))
        self.assertEqual(session.heard, ['what is new'])

    def test_an_unexpected_voice_failure_ends_the_pause(self):
        companion, _ = make_companion(RUNNING)
        session = voice.VoiceSession(lambda: 'store', listen=lambda release, on_ready: (_ for _ in ()).throw(
            RuntimeError('unexpected')))
        companion.voice_session = session
        companion._voice_show('starting')
        self.assertIsNone(companion.wants[-1])   # Paused while the microphone is held.
        session.press()
        event = session.events.get(timeout=3)
        session.thread.join(3)
        self.assertEqual(event, ('error', voice.MESSAGES['speech_failed']))
        companion._voice_event(event)
        self.assertEqual((companion.wants[-1], companion.voice_status.text),
                         ('Friday', voice.MESSAGES['speech_failed']))

    def test_a_microphone_failure_is_explained_once(self):
        companion, _ = make_companion(RUNNING)
        companion._voice_wake_event(('error', 'no_microphone'))
        companion._voice_render()
        self.assertEqual(companion.voice_wake_status.text, voice.MESSAGES['no_microphone'])
        companion._voice_event(('error', voice.MESSAGES['no_microphone']))
        self.assertEqual(companion.voice_wake_status.text, 'Off until the microphone works (see above).')

    def test_a_failed_switch_save_says_so(self):
        companion, _ = make_companion(RUNNING)
        companion.voice_listen_pending = False
        companion._voice_saved(False)
        companion._voice_render()
        self.assertEqual(companion.voice_wake_status.text, desktop_voice.SAVE_FAILED)

    def test_wake_label_reasons(self):
        self.assertEqual(wake_label('Jarvis', True, True, False, 'starting'), 'Starting to listen for “Jarvis”…')
        self.assertEqual(wake_label('Jarvis', True, False, False, 'waiting'), 'Off until voice can be used (see above).')
        self.assertEqual(wake_label('Jarvis', True, True, True, 'waiting'),
                         'Paused while you talk or while the answer is read aloud.')
        self.assertEqual(wake_label('Jarvis', True, True, False, 'no_microphone'), voice.MESSAGES['no_microphone'])


class SpokenQuestion(unittest.TestCase):
    def test_a_heard_question_skips_recording_and_speaking_waits_for_the_name_listener(self):
        spoken, started = [], []
        session = voice.VoiceSession(lambda: 'store', listen=lambda release, on_ready: self.fail('recorded'),
                                     queue_request=lambda path, text: 'r1', read_reply=lambda path, request: 'Done.',
                                     speak=lambda text, stop: spoken.append(time.monotonic()), poll_seconds=0.01,
                                     speak_delay=0.2)
        started.append(time.monotonic())
        self.assertTrue(session.press(heard='what is new'))
        self.assertFalse(session.listening)
        deadline = time.monotonic() + 3
        while not spoken and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertGreaterEqual(spoken[0] - started[0], 0.2)


if __name__ == '__main__':
    unittest.main()
