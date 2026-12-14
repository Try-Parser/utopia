"""Owner voice on the desktop: speech to text on this PC, spoken replies, and the hand-off of a question to the worker.

Listening records the microphone and transcribes it with whisper.cpp on this PC (voice_whisper.py; the engine is
downloaded once and checked against pinned hashes; the temporary WAV is deleted right after). Speaking runs in a
Windows PowerShell 5.1 child that uses .NET System.Speech (the desktop SAPI voices), owned with owned_process so it
never outlives its step. After the assistant name: "Yes?", then the question until the owner stops talking.

The desktop only queues a question (metadata `voice-request:<uuid>`) and speaks the answer. The worker decides
everything else. Voice never confirms a send: a spoken "yes" is queued like any other question, and the worker
answers "Say yes in Teams to send it."
"""
import base64
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import queue
import sqlite3
import subprocess
import threading
import time
import unicodedata
import uuid

from .owned_process import ProcessOwnershipError, owned_process
from .voice_intake import read_voice_reply
from . import voice_whisper

LISTEN_CAP_SECONDS = 30      # Longest hold.
QUESTION_CAP_SECONDS = 15    # Longest question after the name.
MAX_REQUEST_CHARS = 1000
MIN_CONFIDENCE = 0.1         # The name listener's dictation filler: room noise scored 0.01-0.06, speech 0.3.
MAX_WAITING_REQUESTS = 3     # Questions the worker has not picked up yet; more are refused.
SPEAK_CHAR_CAP = 1500
REPLY_WAIT_SECONDS = 900     # Native work can take up to 10 minutes.
REPLY_POLL_SECONDS = 1.5
SPEAK_DELAY_SECONDS = 0.8    # Longer than the desktop tick plus the name listener's stop check.
REQUEST_PREFIX = 'voice-request:'
SAY_READY, SAY_SORRY, SAY_QUEUED = 'Yes?', 'Sorry, I didn’t catch that.', 'On it.'

_PREAMBLE = r'''
$ErrorActionPreference = 'Stop'
$utf8 = New-Object System.Text.UTF8Encoding($false)
$out = New-Object System.IO.StreamWriter([Console]::OpenStandardOutput(), $utf8)
$out.AutoFlush = $true
$stdin = New-Object System.IO.StreamReader([Console]::OpenStandardInput(), $utf8)
function Say($value) { $out.WriteLine(($value | ConvertTo-Json -Compress)) }
try { Add-Type -AssemblyName System.Speech } catch { Say @{error='no_speech'}; exit 3 }
'''

SPEAK_SCRIPT = _PREAMBLE + r'''
$text = $stdin.ReadToEnd()
$voice = New-Object System.Speech.Synthesis.SpeechSynthesizer
try { $voice.SetOutputToDefaultAudioDevice() } catch { Say @{error='no_speaker'}; exit 4 }
$voice.Speak($text)
Say @{spoken=$true; voice=$voice.Voice.Name}
$voice.Dispose()
'''

MESSAGES = {
    'no_speech': 'Windows speech is not available on this PC, so voice can’t be used.',
    'no_recognizer': 'Windows speech recognition for English (US) isn’t installed on this PC, so voice can’t be '
                     'used. Add it in Windows Settings > Time & language > Language & region, then try again.',
    'no_microphone': 'I couldn’t use a microphone. Check that one is connected and that apps may use it '
                     '(Windows Settings > Privacy > Microphone).',
    'no_speaker': 'I couldn’t play the answer aloud. Check your speakers. The answer is in your Teams chat.',
    'speech_failed': 'Voice stopped unexpectedly. Hold the button and try again.',
    'voice_download': 'I couldn’t get voice ready: the one-time download failed. Check the internet connection, '
                      'then hold the button and try again.',
    'voice_mismatch': 'The voice download didn’t match what was expected, so it wasn’t used. Try again later.',
    'transcribe_failed': 'I couldn’t work out what you said. Hold the button and try again.',
    'store': 'I couldn’t hand your question to the assistant. Nothing was asked; try again.',
    'busy': 'The assistant hasn’t picked up your earlier questions yet. Nothing new was asked; wait a moment.',
}


class VoiceError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code if code in MESSAGES else 'speech_failed'

    @property
    def message(self):
        return MESSAGES[self.code]


def powershell_command(script):
    """Fixed Windows PowerShell 5.1 path (never PATH) and the script as -EncodedCommand, so stdin stays free."""
    root = os.environ.get('SystemRoot', r'C:\Windows')
    executable = str(Path(root) / 'System32' / 'WindowsPowerShell' / 'v1.0' / 'powershell.exe')
    encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    return [executable, '-NoLogo', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
            '-EncodedCommand', encoded]


def clean_text(text, limit):
    """Plain text only: no control, format or private-use characters; whitespace collapsed; bounded."""
    kept = ''.join(' ' if character.isspace() else character for character in str(text)
                   if character.isspace() or not unicodedata.category(character).startswith('C'))
    return ' '.join(kept.split())[:limit].strip()


def _json_line(line):
    try:
        value = json.loads(line.decode('utf-8', 'replace').strip() or 'null')
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _pipe_lines(stream, sink):
    for line in iter(stream.readline, b''):
        sink.put(line)
    sink.put(None)


def listen(release, *, on_ready=lambda recognizer: None, on_prepare=lambda: None, engine=None, recorder=None,
           cap=LISTEN_CAP_SECONDS):
    """Hold to talk: record until `release` is set or the cap passes, then transcribe on this PC ('' when nothing)."""
    try:
        engine = engine or voice_whisper.default_engine()
        pcm = (recorder or voice_whisper.Recorder()).record(release, cap, on_started=lambda: on_ready('whisper'))
        return clean_text(engine.hear(pcm, on_prepare), MAX_REQUEST_CHARS)
    except voice_whisper.SpeechError as error:
        raise VoiceError(error.code) from None


def listen_question(stop, *, on_prepare=lambda: None, engine=None, recorder=None, cap=QUESTION_CAP_SECONDS):
    """After the name: record until the owner stops talking (or the cap), then transcribe ('' when nothing)."""
    try:
        engine = engine or voice_whisper.default_engine()
        pcm = (recorder or voice_whisper.Recorder()).record(stop, cap, end=voice_whisper.SilenceEnd())
        return clean_text(engine.hear(pcm, on_prepare), MAX_REQUEST_CHARS)
    except voice_whisper.SpeechError as error:
        raise VoiceError(error.code) from None


def chime():
    """A short system sound, used only when the spoken reply after the name could not be played."""
    try:
        import winsound
        winsound.MessageBeep(winsound.MB_ICONASTERISK)
    except (ImportError, RuntimeError, AttributeError):
        pass


def _next(lines, timeout):
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            line = lines.get(timeout=remaining)
        except queue.Empty:
            return None
        if line is None:
            return None
        value = _json_line(line)
        if value is not None:
            return value


def speak(text, stop, *, spawn=owned_process):
    """Read text aloud; `stop` cuts it short. The child is killed at its time bound whatever happens."""
    text = clean_text(text, SPEAK_CHAR_CAP)
    if not text:
        return
    bound = min(240, 15 + len(text) / 8)
    try:
        with spawn(powershell_command(SPEAK_SCRIPT), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                   stderr=subprocess.DEVNULL) as process:
            lines = queue.Queue()
            threading.Thread(target=_pipe_lines, args=(process.stdout, lines), daemon=True).start()
            try:
                process.stdin.write(text.encode('utf-8'))
                process.stdin.close()
            except OSError:
                raise VoiceError('speech_failed') from None
            deadline = time.monotonic() + bound
            while process.poll() is None and time.monotonic() < deadline and not stop.wait(0.1):
                pass
            result = _next(lines, 0.5) if process.poll() is not None else None
    except ProcessOwnershipError:
        raise VoiceError('no_speech') from None
    if result is not None and result.get('error'):
        raise VoiceError(result['error'])


def store_path(config_path):
    """The worker's delivery store for this registration; read-only lookups of the private config."""
    from .desktop_controller import _json
    from .profiles import state_directory
    config_path = Path(config_path)
    return state_directory(config_path, _json(config_path)) / 'delivery.sqlite3'


def _connect(path, mode):
    path = Path(path)
    if not path.is_file():
        return None   # Never create the worker's store from the desktop.
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=' + mode, uri=True, timeout=.5 if mode == 'ro' else 2)
    if mode == 'ro':
        db.execute('PRAGMA query_only=ON')
    return db


def owner_chat_known(path):
    """True once the worker has recorded the owner's private chat (metadata `owner_chat`)."""
    db = _connect(path, 'ro')
    if db is None:
        return False
    with closing(db):
        row = db.execute("SELECT substr(value,1,4000) FROM metadata WHERE key='owner_chat'").fetchone()
    try:
        value = json.loads(row[0]) if row else None
    except ValueError:
        return False
    return isinstance(value, dict) and bool(value)


def queue_request(path, text, now=None):
    """Write metadata `voice-request:<uuid>` = {"text", "at"} for the worker; return the uuid."""
    text = clean_text(text, MAX_REQUEST_CHARS)
    if not text:
        raise ValueError('Nothing to ask')
    at = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc)
    request_id = str(uuid.uuid4())
    try:
        db = _connect(path, 'rw')
        if db is None:
            raise VoiceError('store')
        with closing(db), db:
            waiting = db.execute('SELECT count(*) FROM metadata WHERE key LIKE ?',
                                 (REQUEST_PREFIX + '%',)).fetchone()[0]
            if waiting >= MAX_WAITING_REQUESTS:
                raise VoiceError('busy')
            db.execute('INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                       (REQUEST_PREFIX + request_id,
                        json.dumps({'text': text, 'at': at.isoformat().replace('+00:00', 'Z')})))
    except sqlite3.Error:
        raise VoiceError('store') from None
    return request_id


# The worker's reader (voice_intake.py): answer text, '' when the request ended without one, None while waiting.
READ_VOICE_REPLY = read_voice_reply


def read_reply(path, request_id, reader=None):
    db = _connect(path, 'ro')
    if db is None:
        return None
    with closing(db):
        return (reader or READ_VOICE_REPLY)(db, request_id)


class VoiceSession:
    """One question at a time on its own thread: listen, queue, wait for the answer, speak. No Tk here.

    Events for the Tk thread: ('listening',), ('preparing',), ('stopping',), ('heard', text), ('nothing',),
    ('nothing', 'wake'), ('asked', text), ('answer', text), ('speaking',), ('done',), ('no_answer',),
    ('still_waiting',), ('error', message).
    """
    def __init__(self, path_for, *, listen=listen, listen_question=listen_question, speak=speak,
                 queue_request=queue_request, read_reply=read_reply, chime=chime, clock=time.monotonic,
                 wait_seconds=REPLY_WAIT_SECONDS, poll_seconds=REPLY_POLL_SECONDS, speak_delay=SPEAK_DELAY_SECONDS):
        self.path_for = path_for
        self._listen, self._speak, self._queue, self._read = listen, speak, queue_request, read_reply
        self._listen_question, self._chime = listen_question, chime
        self.clock, self.wait_seconds, self.poll_seconds = clock, wait_seconds, poll_seconds
        self.speak_delay = speak_delay
        self.events = queue.Queue()
        self.release_event = threading.Event()
        self.stop_event = threading.Event()
        self.thread = None

    @property
    def listening(self):
        return self.thread is not None and self.thread.is_alive() and not self.release_event.is_set()

    def press(self, wake=False):
        """Start listening (or, with `wake`, answer the assistant name: "Yes?", then the question until silence).
        A press while an answer is awaited or spoken stops that step without waiting for it; the stopped step keeps
        its own event queue, so nothing it still reports reaches the panel."""
        if self.listening:
            return False
        self.close()
        self.events = queue.Queue()
        self.release_event, self.stop_event = threading.Event(), threading.Event()
        if wake:
            self.release_event.set()   # Not a hold: nothing to let go of.
        self.thread = threading.Thread(target=self._run, args=(self.release_event, self.stop_event, self.events, wake),
                                       name='teams-desktop-voice', daemon=True)
        self.thread.start()
        return True

    def release(self):
        self.release_event.set()

    def close(self):
        self.stop_event.set()
        self.release_event.set()

    def _say(self, text, stop):
        """A short spoken reply; the chime stands in when it cannot be played."""
        try:
            self._speak(text, stop)
        except VoiceError:
            self._chime()

    def _run(self, release, stop, events, wake=False):
        put = events.put
        try:
            if wake:
                if stop.wait(self.speak_delay):   # The name listener stops first, so it never hears "Yes?".
                    return
                self._say(SAY_READY, stop)
                if stop.is_set():
                    return
                heard = self._listen_question(stop, on_prepare=lambda: put(('preparing',)))
                put(('stopping',))
            else:
                try:
                    heard = self._listen(release, on_ready=lambda recognizer: put(('listening',)),
                                         on_prepare=lambda: put(('preparing',)))
                finally:
                    release.set()   # Listening is over (let go, cap or failure) whatever happened.
            if stop.is_set():
                return
            if not heard:
                if wake:
                    self._say(SAY_SORRY, stop)
                put(('nothing', 'wake') if wake else ('nothing',))
                return
            put(('heard', heard))
            path = self.path_for()
            request_id = self._queue(path, heard)
            if wake:
                self._say(SAY_QUEUED, stop)
            put(('asked', heard))
            deadline = self.clock() + self.wait_seconds
            answer = None
            while answer is None and self.clock() < deadline:
                if stop.wait(self.poll_seconds):
                    return
                answer = self._read(path, request_id)
            if not answer:
                put(('no_answer',) if answer == '' else ('still_waiting',))
                return
            put(('answer', answer))
            put(('speaking',))
            if stop.wait(self.speak_delay):   # Lets the name listener stop first, so it never hears the answer.
                return
            self._speak(answer, stop)
            put(('done',))
        except VoiceError as error:
            put(('error', error.message))
        except (OSError, ValueError, sqlite3.Error):
            put(('error', MESSAGES['store']))
        except Exception:   # noqa: BLE001  Any other failure still ends the step, so the name listener resumes.
            put(('error', MESSAGES['speech_failed']))
