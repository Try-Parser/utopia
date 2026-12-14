"""Speech to text on this PC with whisper.cpp (owner decision 14 Dec: Whisper replaces Windows SAPI dictation).

Engine: the official ggml-org/whisper.cpp v1.8.4 Windows x64 release zip (newest stable release that ships one)
and the English base model from huggingface ggerganov/whisper.cpp, downloaded once on first use over HTTPS into
<private root>/speech/. The zip, the model and every program file taken from the zip are checked against a
SHA-256 and size pinned here before use; a mismatch is refused and its file deleted. Nothing else goes over the
network, and nothing is transcribed before the engine checks out.

Recording: winmm waveIn through ctypes, 16 kHz mono 16-bit, held in memory. (MCI recording cannot report a level
while it records on this PC: 'status level' answers error 322, so silence could not end a question.) Quiet audio
is raised to a fixed peak, written to a WAV in the speech folder for whisper-cli and deleted right after.
"""
from array import array
from dataclasses import dataclass
import hashlib
import io
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import wave
import zipfile

from .owned_process import ProcessOwnershipError, owned_process

RATE = 16000
CHUNK_SECONDS = 0.1
TARGET_PEAK = 26000        # About -2 dBFS after raising quiet audio.
MAX_GAIN = 40.0            # The laptop array delivered ~5/100 of full scale; never amplify pure hiss further.
SILENT_PEAK = 120          # Below this the take holds no speech (about -49 dBFS).
SPEECH_FLOOR = 250         # A 100 ms chunk louder than this (RMS) is speech; this room measured 0-140 between bursts.
END_SILENCE_SECONDS = 1.2  # After speech, this much quiet ends a question asked after the name.
START_SECONDS = 8          # After the name: no speech within this time means nothing was asked.
DOWNLOAD_TIMEOUT = 30      # Seconds per network read.
SOURCE = 'https://github.com/ggml-org/whisper.cpp/releases/download/v1.8.4/'
MODEL_SOURCE = 'https://huggingface.co/ggerganov/whisper.cpp/resolve/5359861c739e955e79d9a303bcbc70fb988958b1/'


@dataclass(frozen=True)
class Pinned:
    name: str
    size: int
    sha256: str
    url: str = ''


ZIP = Pinned('whisper-bin-x64.zip', 4078768, '74f973345cb52ef5ba3ec9e7e7af8e48cc8c71722d1528603b80588a11f82e3e',
             SOURCE + 'whisper-bin-x64.zip')
MODEL = Pinned('ggml-base.en.bin', 147964211, 'a03779c86df3323075f5e796cb2ce5029f00ec8869eee3fdfb897afe36c6d002',
               MODEL_SOURCE + 'ggml-base.en.bin')
PROGRAM = (   # Taken from Release/ in the zip; nothing else in it is extracted.
    Pinned('whisper-cli.exe', 485888, 'd4c598cf97de103f888d1a53b8abddc85bf27ab752f785ca69318cedc8a2cf64'),
    Pinned('whisper.dll', 483840, 'ce1958796ebd9d03aafc56cdc2f04c21f214a9c7623889a0a23bc6c162976e87'),
    Pinned('ggml.dll', 67072, '9f2b124cbe1d002dc25de9a5ff9813c4fec7ef9f3bb9f41035fc6b46fb77bfa0'),
    Pinned('ggml-base.dll', 549376, '138a2b1a03b7dd757d764f60b39a8b32a08137e21fce4d3d78fbac6c5e716f9d'),
    Pinned('ggml-cpu.dll', 774144, '9a74d977527dbac38d96900fd7ce422aebbf96001aff5be6a05d7c547dcb9bcb'),
)
NOISE_TOKENS = re.compile(r'\[[^\]]{0,40}\]|\([^)]{0,40}\)|\*[^*]{0,40}\*')   # [BLANK_AUDIO], (music), *sigh*


class SpeechError(Exception):
    """code: voice_download, voice_mismatch, transcribe_failed, no_microphone."""
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, url):
        if not url.lower().startswith('https://'):
            raise SpeechError('voice_download')
        return super().redirect_request(request, fp, code, message, headers, url)


def fetch_https(url, target, limit):
    """Stream one HTTPS download to target; refuse any plain-HTTP hop and more bytes than expected."""
    if not url.lower().startswith('https://'):
        raise SpeechError('voice_download')
    opener = urllib.request.build_opener(_HttpsOnly())
    request = urllib.request.Request(url, headers={'User-Agent': 'teams-assistant-voice'})
    try:
        with opener.open(request, timeout=DOWNLOAD_TIMEOUT) as response, open(target, 'wb') as handle:
            received = 0
            for block in iter(lambda: response.read(1 << 20), b''):
                received += len(block)
                if received > limit:
                    raise SpeechError('voice_mismatch')
                handle.write(block)
    except OSError:
        raise SpeechError('voice_download') from None


def pcm_wav(pcm):
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(pcm)
    return buffer.getvalue()


def _samples(pcm):
    samples = array('h')
    samples.frombytes(pcm[:len(pcm) // 2 * 2])
    if sys.byteorder == 'big':
        samples.byteswap()
    return samples


def normalize(pcm):
    """Raise quiet speech to TARGET_PEAK (gain at most MAX_GAIN); None when the take is silent."""
    samples = _samples(pcm)
    peak = max((abs(value) for value in samples), default=0)
    if peak < SILENT_PEAK:
        return None
    gain = min(MAX_GAIN, TARGET_PEAK / peak)
    if gain <= 1.0:
        return pcm
    raised = array('h', (max(-32768, min(32767, int(value * gain))) for value in samples))
    if sys.byteorder == 'big':
        raised.byteswap()
    return raised.tobytes()


def chunk_rms(pcm):
    samples = _samples(pcm)
    return (sum(value * value for value in samples) / len(samples)) ** 0.5 if samples else 0.0


class SilenceEnd:
    """Ends a question asked after the name: END_SILENCE_SECONDS of quiet after speech, or no speech at all
    within START_SECONDS. The first WARMUP_CHUNKS never count as speech (device start click, the tail of "Yes?")."""
    WARMUP_CHUNKS = 3

    def __init__(self):
        self.levels, self.spoke, self.quiet = [], False, 0   # quiet: chunks since the last speech.

    def done(self, pcm):
        level = chunk_rms(pcm)
        self.levels.append(level)
        if len(self.levels) > self.WARMUP_CHUNKS and level >= SPEECH_FLOOR:
            self.spoke, self.quiet = True, 0
        elif self.spoke:
            self.quiet += 1
        return (self.spoke and self.quiet >= round(END_SILENCE_SECONDS / CHUNK_SECONDS)
                or not self.spoke and len(self.levels) >= round(START_SECONDS / CHUNK_SECONDS))


def clean_transcript(text):
    return ' '.join(NOISE_TOKENS.sub(' ', text).split())


class Engine:
    """The downloaded whisper.cpp files under one folder; one download at a time per process."""
    def __init__(self, root, *, fetch=fetch_https, spawn=owned_process, cpus=os.cpu_count):
        self.root, self.fetch, self.spawn, self.cpus = Path(root), fetch, spawn, cpus
        self.lock = threading.Lock()
        self.checked = {}   # path -> (size, mtime_ns) proven against its pin in this process

    @property
    def program_dir(self):
        return self.root / 'bin'

    def _ok(self, path, pin):
        try:
            if path.is_symlink():
                return False
            stat = path.stat()
        except OSError:
            return False
        key = (stat.st_size, stat.st_mtime_ns)
        if stat.st_size != pin.size:
            return False
        if self.checked.get(path) != key:
            if file_sha256(path) != pin.sha256:
                return False
            self.checked[path] = key
        return True

    def ready(self):
        return (all(self._ok(self.program_dir / pin.name, pin) for pin in PROGRAM)
                and self._ok(self.root / MODEL.name, MODEL))

    def _folder(self, path):
        if path.is_symlink():
            raise SpeechError('voice_download')
        path.mkdir(parents=True, exist_ok=True, mode=0o700)   # The workstation ACL protects it on Windows.

    def ensure(self, on_download=lambda: None):
        """Download and check whatever is missing; raise SpeechError when the engine still does not check out."""
        with self.lock:
            if self.ready():
                return
            on_download()
            self._folder(self.root)
            self._folder(self.program_dir)
            if not all(self._ok(self.program_dir / pin.name, pin) for pin in PROGRAM):
                self._install_program()
            if not self._ok(self.root / MODEL.name, MODEL):
                self._download(MODEL, self.root / MODEL.name)
            if not self.ready():
                raise SpeechError('voice_mismatch')

    def _download(self, pin, target):
        part = target.with_name(target.name + '.part')
        try:
            self.fetch(pin.url, part, pin.size)
            if part.stat().st_size != pin.size or file_sha256(part) != pin.sha256:
                raise SpeechError('voice_mismatch')
            os.replace(part, target)
        finally:
            part.unlink(missing_ok=True)

    def _install_program(self):
        archive = self.root / ZIP.name
        try:
            self._download(ZIP, archive)
            with zipfile.ZipFile(archive) as bundle:
                for pin in PROGRAM:
                    info = bundle.getinfo('Release/' + pin.name)
                    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) or info.file_size != pin.size:
                        raise SpeechError('voice_mismatch')
                    data = bundle.read(info)
                    if hashlib.sha256(data).hexdigest() != pin.sha256:
                        raise SpeechError('voice_mismatch')
                    part = self.program_dir / (pin.name + '.part')
                    part.write_bytes(data)
                    os.replace(part, self.program_dir / pin.name)
        except (KeyError, zipfile.BadZipFile, OSError):
            raise SpeechError('voice_mismatch') from None
        finally:
            archive.unlink(missing_ok=True)

    def transcribe(self, wav_path, seconds):
        """Text whisper-cli hears in a 16 kHz WAV; killed at its time bound."""
        if not self.ready():
            raise SpeechError('voice_download')   # Never run a program or model that did not check out.
        command = [str(self.program_dir / 'whisper-cli.exe'), '-m', str(self.root / MODEL.name), '-f', str(wav_path),
                   '-l', 'en', '-nt', '-np', '-t', str(max(1, min(4, self.cpus() or 1)))]
        bound = min(180, 30 + 3 * seconds)
        try:
            with self.spawn(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            cwd=str(self.program_dir)) as process:
                try:
                    output, _ = process.communicate(timeout=bound)
                except subprocess.TimeoutExpired:
                    raise SpeechError('transcribe_failed') from None
                if process.returncode != 0:
                    raise SpeechError('transcribe_failed')
        except ProcessOwnershipError:
            raise SpeechError('transcribe_failed') from None
        return clean_transcript(output.decode('utf-8', 'replace'))

    def hear(self, pcm, on_download=lambda: None):
        """Normalise, make sure the engine is there, transcribe through a temporary WAV deleted at once."""
        raised = normalize(pcm)
        if raised is None:
            return ''
        self.ensure(on_download)
        handle, name = tempfile.mkstemp(prefix='take-', suffix='.wav', dir=self.root)
        try:
            with os.fdopen(handle, 'wb') as out:
                out.write(pcm_wav(raised))
            return self.transcribe(name, len(raised) / (2 * RATE))
        finally:
            Path(name).unlink(missing_ok=True)


class Recorder:
    """winmm waveIn with polled buffers (no callbacks), so it runs on the voice thread alone."""
    BUFFERS = 8

    def record(self, stop, cap, *, on_started=lambda: None, end=None):
        """PCM until `stop` is set, `cap` seconds pass or `end.done(chunk)` says the question is over."""
        import ctypes
        from ctypes import wintypes

        class WaveFormat(ctypes.Structure):
            _fields_ = [('wFormatTag', wintypes.WORD), ('nChannels', wintypes.WORD), ('nSamplesPerSec', wintypes.DWORD),
                        ('nAvgBytesPerSec', wintypes.DWORD), ('nBlockAlign', wintypes.WORD),
                        ('wBitsPerSample', wintypes.WORD), ('cbSize', wintypes.WORD)]

        class WaveHeader(ctypes.Structure):
            _fields_ = [('lpData', ctypes.c_void_p), ('dwBufferLength', wintypes.DWORD),
                        ('dwBytesRecorded', wintypes.DWORD), ('dwUser', ctypes.c_size_t), ('dwFlags', wintypes.DWORD),
                        ('dwLoops', wintypes.DWORD), ('lpNext', ctypes.c_void_p), ('reserved', ctypes.c_size_t)]

        winmm = ctypes.WinDLL('winmm')
        header_call = (ctypes.c_void_p, ctypes.POINTER(WaveHeader), wintypes.UINT)
        for name, types in (('waveInOpen', (ctypes.POINTER(ctypes.c_void_p), wintypes.UINT, ctypes.POINTER(WaveFormat),
                                            ctypes.c_size_t, ctypes.c_size_t, wintypes.DWORD)),
                            ('waveInPrepareHeader', header_call), ('waveInUnprepareHeader', header_call),
                            ('waveInAddBuffer', header_call), ('waveInStart', (ctypes.c_void_p,)),
                            ('waveInReset', (ctypes.c_void_p,)), ('waveInClose', (ctypes.c_void_p,))):
            getattr(winmm, name).argtypes, getattr(winmm, name).restype = types, wintypes.UINT
        handle = ctypes.c_void_p()
        fmt = WaveFormat(1, 1, RATE, RATE * 2, 2, 16, 0)
        if winmm.waveInOpen(ctypes.byref(handle), 0xFFFFFFFF, ctypes.byref(fmt), 0, 0, 0):
            raise SpeechError('no_microphone')
        size, headers, buffers, chunks = int(RATE * 2 * CHUNK_SECONDS), [], [], []
        try:
            for _ in range(self.BUFFERS):
                buffer = ctypes.create_string_buffer(size)
                header = WaveHeader(ctypes.cast(buffer, ctypes.c_void_p), size, 0, 0, 0, 0, None, 0)
                buffers.append(buffer)
                headers.append(header)
                winmm.waveInPrepareHeader(handle, ctypes.byref(header), ctypes.sizeof(header))
                winmm.waveInAddBuffer(handle, ctypes.byref(header), ctypes.sizeof(header))
            if winmm.waveInStart(handle):
                raise SpeechError('no_microphone')
            on_started()
            deadline, index = time.monotonic() + cap, 0
            while not stop.is_set() and time.monotonic() < deadline:
                header = headers[index]
                if not header.dwFlags & 1:   # WHDR_DONE
                    time.sleep(0.02)
                    continue
                chunk = ctypes.string_at(buffers[index], header.dwBytesRecorded)
                chunks.append(chunk)
                header.dwBytesRecorded = 0
                winmm.waveInAddBuffer(handle, ctypes.byref(header), ctypes.sizeof(header))
                index = (index + 1) % self.BUFFERS
                if end is not None and end.done(chunk):
                    break
            winmm.waveInReset(handle)   # Returns the partly filled buffers, oldest first.
            for offset in range(self.BUFFERS):
                header = headers[(index + offset) % self.BUFFERS]
                if header.dwFlags & 1 and header.dwBytesRecorded:
                    chunks.append(ctypes.string_at(buffers[(index + offset) % self.BUFFERS], header.dwBytesRecorded))
        finally:
            winmm.waveInReset(handle)
            for header in headers:
                winmm.waveInUnprepareHeader(handle, ctypes.byref(header), ctypes.sizeof(header))
            winmm.waveInClose(handle)
        return b''.join(chunks)


_ENGINE = None


def default_engine():
    """The engine under the assistant's private folder (created lazily, so its file checks are remembered)."""
    global _ENGINE
    if _ENGINE is None:
        root = Path(os.environ.get('LOCALAPPDATA', Path.home() / '.local/share')) / 'Utopia' / 'teams-assistant'
        _ENGINE = Engine(root / 'speech')
    return _ENGINE
