"""Whisper on this PC: pinned one-time download, normalisation, silence end, transcription bounds and Change name."""
from array import array
from contextlib import contextmanager
import hashlib
import http.client
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock
import wave
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import voice, voice_whisper as vw
from teams_assistant.desktop_voice import VoiceTalk


def pin(name, data, url=''):
    return vw.Pinned(name, len(data), hashlib.sha256(data).hexdigest(), url)


def tone(peak, seconds=0.5):
    samples = array('h', [peak if index % 20 < 10 else -peak for index in range(int(vw.RATE * seconds))])
    if sys.byteorder == 'big':
        samples.byteswap()
    return samples.tobytes()


PROGRAM_BYTES = {name: ('fake ' + name).encode() for name in ('whisper-cli.exe', 'whisper.dll', 'ggml.dll')}
MODEL_BYTES = b'fake model ' * 100


def bundle(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as out:
        for name, data in files.items():
            out.writestr('Release/' + name, data)
        out.writestr('Release/whisper-server.exe', b'never extracted')
    return buffer.getvalue()


class Process:
    def __init__(self, output=b' What is new? \n', code=0, hang=False):
        self.output, self.returncode, self.hang = output, code, hang

    def communicate(self, timeout):
        if self.hang:
            raise subprocess.TimeoutExpired('whisper-cli', timeout)
        return self.output, b''


class Pins(unittest.TestCase):
    """An engine with small fake pinned files; fetch serves bytes by URL and records each call."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'speech'
        archive = bundle(PROGRAM_BYTES)
        self.served = {'https://example.test/zip': archive, 'https://example.test/model': MODEL_BYTES}
        self.fetched, self.spawned = [], []
        for name, value in (('ZIP', pin('whisper-bin-x64.zip', archive, 'https://example.test/zip')),
                            ('MODEL', pin('ggml-base.en.bin', MODEL_BYTES, 'https://example.test/model')),
                            ('PROGRAM', tuple(pin(name, data) for name, data in PROGRAM_BYTES.items()))):
            patcher = mock.patch.object(vw, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.process = Process()
        self.engine = vw.Engine(self.root, fetch=self.fetch, spawn=self.spawn, cpus=lambda: 12)

    def fetch(self, url, target, limit):
        self.fetched.append(url)
        Path(target).write_bytes(self.served[url])

    @contextmanager
    def spawn(self, command, **options):
        wav = Path(command[command.index('-f') + 1])
        with wave.open(str(wav)) as take:
            self.spawned.append((command, options, take.getparams(), wav.exists()))
        yield self.process


class Download(Pins):
    def test_first_use_downloads_checks_and_keeps_only_the_pinned_files(self):
        notices = []
        self.engine.ensure(lambda: notices.append('download'))
        self.assertEqual((notices, self.fetched), (['download'], ['https://example.test/zip', 'https://example.test/model']))
        self.assertEqual(sorted(path.name for path in (self.root / 'bin').iterdir()), sorted(PROGRAM_BYTES))
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ['bin', 'ggml-base.en.bin'])   # Zip deleted.
        self.engine.ensure(lambda: notices.append('again'))
        self.assertEqual((notices, len(self.fetched)), (['download'], 2))   # Once only.

    def test_a_model_that_does_not_match_its_pin_is_refused_and_deleted(self):
        self.served['https://example.test/model'] = MODEL_BYTES[:-1] + b'X'
        with self.assertRaises(vw.SpeechError) as raised:
            self.engine.ensure()
        self.assertEqual(raised.exception.code, 'voice_mismatch')
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ['bin'])   # No model, no .part.
        self.assertFalse(self.engine.ready())

    def test_a_program_file_that_does_not_match_inside_a_matching_zip_is_refused(self):
        tampered = dict(PROGRAM_BYTES, **{'ggml.dll': b'X' * len(PROGRAM_BYTES['ggml.dll'])})   # Same size.
        archive = bundle(tampered)
        self.served['https://example.test/zip'] = archive
        with mock.patch.object(vw, 'ZIP', pin('whisper-bin-x64.zip', archive, 'https://example.test/zip')):
            with self.assertRaises(vw.SpeechError):
                self.engine.ensure()
        self.assertFalse((self.root / 'bin' / 'ggml.dll').exists())

    def test_a_file_changed_after_download_makes_the_engine_not_ready(self):
        self.engine.ensure()
        model = self.root / 'ggml-base.en.bin'
        before = model.stat().st_mtime_ns
        model.write_bytes(MODEL_BYTES[:-1] + b'Y')   # Same size, new content, a later time.
        os.utime(model, ns=(before + 10 ** 9, before + 10 ** 9))
        self.assertFalse(self.engine.ready())

    def test_only_https_is_fetched_and_a_plain_http_redirect_is_refused(self):
        with self.assertRaises(vw.SpeechError):
            vw.fetch_https('http://example.test/model', self.root / 'x', 10)
        handler = vw._HttpsOnly()
        with self.assertRaises(vw.SpeechError):
            handler.redirect_request(SimpleNamespace(), None, 302, 'Found', {}, 'http://cdn.example.test/model')

    def test_a_download_cut_short_is_a_download_error(self):
        reads = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, size):
                reads.append(size)
                raise http.client.IncompleteRead(b'partial', 100)   # An HTTPException, not an OSError.
        opener = SimpleNamespace(open=lambda request, timeout: Response())
        self.root.mkdir(parents=True)
        with mock.patch.object(vw.urllib.request, 'build_opener', lambda *handlers: opener):
            with self.assertRaises(vw.SpeechError) as raised:
                vw.fetch_https('https://example.test/model', self.root / 'x', 10)
        self.assertEqual((raised.exception.code, len(reads)), ('voice_download', 1))

    def test_an_extra_file_beside_the_program_refuses_the_engine(self):
        self.engine.ensure()
        self.assertTrue(self.engine.ready())
        (self.root / 'bin' / 'version.dll').write_bytes(b'planted')   # whisper-cli would load it unpinned.
        self.assertFalse(self.engine.ready())
        with self.assertRaises(vw.SpeechError) as raised:
            self.engine.ensure()
        self.assertEqual(raised.exception.code, 'voice_mismatch')
        with self.assertRaises(vw.SpeechError):
            self.engine.hear(tone(800))
        self.assertEqual(self.spawned, [])

    def test_a_failed_program_write_leaves_no_part_file(self):
        real = os.replace

        def replace(source, target):
            if str(source).endswith('.dll.part'):
                raise OSError('disk full')
            real(source, target)
        with mock.patch.object(vw.os, 'replace', side_effect=replace):
            with self.assertRaises(vw.SpeechError):
                self.engine.ensure()
        self.assertEqual([path.name for path in (self.root / 'bin').glob('*.part')], [])
        self.engine.ensure()   # The next try installs cleanly.
        self.assertTrue(self.engine.ready())

    def test_the_real_pins_name_the_official_sources(self):
        self.assertTrue(vw.SOURCE.startswith('https://github.com/ggml-org/whisper.cpp/releases/download/v1.8.4/'))
        self.assertTrue(vw.MODEL_SOURCE.startswith('https://huggingface.co/ggerganov/whisper.cpp/resolve/'))


class Transcribe(Pins):
    def test_nothing_is_transcribed_before_the_engine_checks_out(self):
        with self.assertRaises(vw.SpeechError) as raised:
            self.engine.transcribe(self.root / 'take.wav', 1)
        self.assertEqual((raised.exception.code, self.spawned), ('voice_download', []))
        self.served['https://example.test/model'] = b'wrong'
        with self.assertRaises(vw.SpeechError):
            self.engine.hear(tone(1000))
        self.assertEqual(self.spawned, [])

    def test_a_take_is_normalised_transcribed_and_its_wav_deleted(self):
        text = self.engine.hear(tone(800))
        command, options, params, existed = self.spawned[0]
        self.assertEqual(text, 'What is new?')
        self.assertEqual(command[1:7], ['-m', str(self.root / 'ggml-base.en.bin'), '-f', command[4], '-l', 'en'])
        self.assertEqual(command[7:], ['-nt', '-np', '-t', '4'])
        self.assertTrue(existed)
        self.assertEqual((params.nchannels, params.sampwidth, params.framerate), (1, 2, 16000))
        self.assertEqual(options['stdin'], subprocess.DEVNULL)
        self.assertEqual(list(self.root.glob('take-*.wav')), [])

    def test_the_wav_is_deleted_when_transcription_times_out(self):
        self.process = Process(hang=True)
        with self.assertRaises(vw.SpeechError) as raised:
            self.engine.hear(tone(800))
        self.assertEqual(raised.exception.code, 'transcribe_failed')
        self.assertEqual(list(self.root.glob('take-*.wav')), [])

    def test_a_failed_run_and_noise_only_text(self):
        self.process = Process(code=1)
        with self.assertRaises(vw.SpeechError):
            self.engine.hear(tone(800))
        self.process = Process(output=b' [BLANK_AUDIO]\n (keyboard clicking)\n')
        self.assertEqual(self.engine.hear(tone(800)), '')

    def test_silence_is_empty_without_download_or_transcription(self):
        self.assertEqual(self.engine.hear(tone(50)), '')
        self.assertEqual((self.fetched, self.spawned), ([], []))


class Audio(unittest.TestCase):
    def peak(self, pcm):
        samples = array('h')
        samples.frombytes(pcm)
        return max(abs(value) for value in samples)

    def test_quiet_audio_is_raised_and_the_gain_is_capped(self):
        self.assertEqual(self.peak(vw.normalize(tone(1300))), int(1300 * vw.TARGET_PEAK / 1300))
        self.assertEqual(self.peak(vw.normalize(tone(200))), 200 * 40)
        loud = tone(30000)
        self.assertIs(vw.normalize(loud), loud)
        self.assertIsNone(vw.normalize(tone(vw.SILENT_PEAK - 1)))

    def test_a_question_ends_after_speech_and_then_quiet(self):
        end, quiet, speech = vw.SilenceEnd(), tone(10, 0.1), tone(2000, 0.1)
        self.assertFalse(any(end.done(speech) for _ in range(3)))   # Start click and the tail of "Yes?" ignored.
        self.assertFalse(end.spoke)
        self.assertFalse(any(end.done(speech) for _ in range(5)))
        self.assertFalse(any(end.done(quiet) for _ in range(11)))
        self.assertTrue(end.done(quiet))                             # 1.2 s of quiet after speech.
        nothing = vw.SilenceEnd()
        results = [nothing.done(quiet) for _ in range(80)]
        self.assertEqual((results.index(True), nothing.spoke), (79, False))   # Nothing said within 8 s.


class Listen(unittest.TestCase):
    def test_hold_and_question_record_then_hear_and_map_errors(self):
        calls = []

        class Recorder:
            def record(self, stop, cap, on_started=lambda: None, end=None):
                calls.append((cap, type(end).__name__))
                on_started()
                return b'pcm'

        class Engine:
            def hear(self, pcm, on_download):
                on_download()
                return ' what​ is new '
        ready, prepared = [], []
        heard = voice.listen(threading.Event(), on_ready=ready.append, on_prepare=lambda: prepared.append(1),
                             engine=Engine(), recorder=Recorder())
        self.assertEqual((heard, ready, prepared), ('what is new', ['whisper'], [1]))
        self.assertEqual(voice.listen_question(threading.Event(), engine=Engine(), recorder=Recorder()), 'what is new')
        self.assertEqual(calls, [(30, 'NoneType'), (15, 'SilenceEnd')])

        class Broken:
            def hear(self, pcm, on_download):
                raise vw.SpeechError('voice_mismatch')
        with self.assertRaises(voice.VoiceError) as raised:
            voice.listen(threading.Event(), engine=Broken(), recorder=Recorder())
        self.assertEqual(raised.exception.message, voice.MESSAGES['voice_mismatch'])


class ChangeName(unittest.TestCase):
    def test_change_name_opens_reply_behavior_scrolls_and_focuses_the_name(self):
        log = []
        companion = VoiceTalk()
        companion.show_panel = lambda tab: log.append(('panel', tab))
        companion.root = SimpleNamespace(after_idle=lambda job: log.append('idle') or job())
        form = SimpleNamespace(winfo_height=lambda: 1000, winfo_rooty=lambda: 100)
        companion.behavior_canvas = SimpleNamespace(update_idletasks=lambda: None, winfo_children=lambda: [form],
                                                    yview_moveto=lambda fraction: log.append(('scroll', fraction)))
        companion.assistant_name_entry = SimpleNamespace(
            winfo_rooty=lambda: 440, focus_set=lambda: log.append('focus'),
            select_range=lambda start, end: log.append(('select', start, end)), icursor=lambda index: None)
        companion._voice_change_name()
        self.assertEqual(log, [('panel', 'Reply behavior'), 'idle', ('scroll', 0.3), 'focus', ('select', 0, 'end')])


if __name__ == '__main__':
    unittest.main()
