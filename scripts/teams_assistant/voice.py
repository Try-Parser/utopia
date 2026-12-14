"""Owner voice on the desktop: offline Windows speech and the hand-off of a spoken question to the worker.

Listening and speaking run in a Windows PowerShell 5.1 child that uses .NET System.Speech (the desktop SAPI
engines): offline, nothing installed, nothing recorded to disk or sent anywhere. The child is owned with
owned_process, so it never outlives its step. Releasing the button writes one line to the child's stdin; the
child stops recognizing, prints its result and exits; it is killed only after a short grace period.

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

LISTEN_CAP_SECONDS = 30      # Longest hold; the child stops by itself one second later.
READY_TIMEOUT_SECONDS = 20   # PowerShell start plus loading the recognizer.
STOP_GRACE_SECONDS = 3       # L7: after release the child must print its result within this time.
MAX_REQUEST_CHARS = 1000
MIN_CONFIDENCE = 0.1         # Dictation turns room noise into short phrases (measured 0.01-0.06); speech scored 0.3.
MAX_WAITING_REQUESTS = 3     # Questions the worker has not picked up yet; more are refused.
SPEAK_CHAR_CAP = 1500
REPLY_WAIT_SECONDS = 900     # Native work can take up to 10 minutes.
REPLY_POLL_SECONDS = 1.5
SPEAK_DELAY_SECONDS = 0.8    # Longer than the desktop tick plus the name listener's stop check.
REQUEST_PREFIX = 'voice-request:'

_PREAMBLE = r'''
$ErrorActionPreference = 'Stop'
$utf8 = New-Object System.Text.UTF8Encoding($false)
$out = New-Object System.IO.StreamWriter([Console]::OpenStandardOutput(), $utf8)
$out.AutoFlush = $true
$stdin = New-Object System.IO.StreamReader([Console]::OpenStandardInput(), $utf8)
function Say($value) { $out.WriteLine(($value | ConvertTo-Json -Compress)) }
try { Add-Type -AssemblyName System.Speech } catch { Say @{error='no_speech'}; exit 3 }
'''

LISTEN_SCRIPT = _PREAMBLE + r'''
try {
  $engine = New-Object System.Speech.Recognition.SpeechRecognitionEngine(
    (New-Object System.Globalization.CultureInfo('en-US')))
} catch { Say @{error='no_recognizer'}; exit 3 }
try {
  $engine.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
  $engine.SetInputToDefaultAudioDevice()
} catch { Say @{error='no_microphone'}; $engine.Dispose(); exit 4 }
$null = Register-ObjectEvent -InputObject $engine -EventName SpeechRecognized -SourceIdentifier heard
$null = Register-ObjectEvent -InputObject $engine -EventName RecognizeCompleted -SourceIdentifier done
$release = $stdin.ReadLineAsync()
$engine.RecognizeAsync([System.Speech.Recognition.RecognizeMode]::Multiple)
Say @{ready=$true; recognizer=$engine.RecognizerInfo.Id}
$null = $release.Wait([TimeSpan]::FromSeconds(__CAP__))
$engine.RecognizeAsyncStop()
$null = Wait-Event -SourceIdentifier done -Timeout 2
$parts = @(Get-Event -SourceIdentifier heard -ErrorAction SilentlyContinue |
  Where-Object { $_.SourceEventArgs.Result.Confidence -ge __CONFIDENCE__ } |
  ForEach-Object { $_.SourceEventArgs.Result.Text })
$engine.Dispose()
Say @{text=($parts -join ' ').Trim()}
'''.replace('__CAP__', str(LISTEN_CAP_SECONDS + 1)).replace('__CONFIDENCE__', str(MIN_CONFIDENCE))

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


def listen(release, *, on_ready=lambda recognizer: None, spawn=owned_process, cap=LISTEN_CAP_SECONDS,
           ready_timeout=READY_TIMEOUT_SECONDS, grace=STOP_GRACE_SECONDS):
    """Recognize speech until `release` is set or the cap passes; return the heard text ('' when nothing).

    Stop then print (L7): release writes a newline, the child stops and prints {text}. The child is killed when
    this returns, at the latest `grace` seconds after release.
    """
    lines = queue.Queue()
    try:
        with spawn(powershell_command(LISTEN_SCRIPT), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                   stderr=subprocess.DEVNULL) as process:
            reader = threading.Thread(target=_pipe_lines, args=(process.stdout, lines), daemon=True)
            reader.start()
            first = _next(lines, ready_timeout)
            if first is None or first.get('error'):
                raise VoiceError(first.get('error') if first else 'speech_failed')
            on_ready(str(first.get('recognizer', '')))
            release.wait(cap)
            try:
                process.stdin.write(b'\n')
                process.stdin.close()
            except OSError:
                pass
            final = _next(lines, grace)
    except ProcessOwnershipError:
        raise VoiceError('no_speech') from None
    if final is None or 'text' not in final:
        raise VoiceError(final.get('error') if final else 'speech_failed')
    return clean_text(final['text'], MAX_REQUEST_CHARS)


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

    Events for the Tk thread: ('listening',), ('heard', text), ('nothing',), ('asked', text),
    ('answer', text), ('speaking',), ('done',), ('no_answer',), ('still_waiting',), ('error', message).
    """
    def __init__(self, path_for, *, listen=listen, speak=speak, queue_request=queue_request,
                 read_reply=read_reply, clock=time.monotonic, wait_seconds=REPLY_WAIT_SECONDS,
                 poll_seconds=REPLY_POLL_SECONDS, speak_delay=SPEAK_DELAY_SECONDS):
        self.path_for = path_for
        self._listen, self._speak, self._queue, self._read = listen, speak, queue_request, read_reply
        self.clock, self.wait_seconds, self.poll_seconds = clock, wait_seconds, poll_seconds
        self.speak_delay = speak_delay
        self.events = queue.Queue()
        self.release_event = threading.Event()
        self.stop_event = threading.Event()
        self.thread = None

    @property
    def listening(self):
        return self.thread is not None and self.thread.is_alive() and not self.release_event.is_set()

    def press(self, heard=None):
        """Start listening (or, with `heard`, ask a question the wake listener already heard). A press while an
        answer is awaited or spoken stops that step without waiting for it; the stopped step keeps its own event
        queue, so nothing it still reports reaches the panel."""
        if self.listening:
            return False
        self.close()
        self.events = queue.Queue()
        self.release_event, self.stop_event = threading.Event(), threading.Event()
        if heard is not None:
            self.release_event.set()
        self.thread = threading.Thread(target=self._run, args=(self.release_event, self.stop_event, self.events, heard),
                                       name='teams-desktop-voice', daemon=True)
        self.thread.start()
        return True

    def release(self):
        self.release_event.set()

    def close(self):
        self.stop_event.set()
        self.release_event.set()

    def _run(self, release, stop, events, heard=None):
        put = events.put
        try:
            if heard is None:
                try:
                    heard = self._listen(release, on_ready=lambda recognizer: put(('listening',)))
                finally:
                    release.set()   # Listening is over (let go, cap or failure) whatever happened.
            if stop.is_set():
                return
            if not heard:
                put(('nothing',))
                return
            put(('heard', heard))
            path = self.path_for()
            request_id = self._queue(path, heard)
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
