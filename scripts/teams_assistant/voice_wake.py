"""Listen for the assistant's name (reply_behavior.assistant_name, default "Jarvis"), offline, and hand the question that follows to voice.py.

A Windows PowerShell 5.1 child runs .NET System.Speech with three grammars at once: the name alone, the name
followed by free dictation (name and question in one breath), and plain dictation as a filler that soaks up
speech without the name so chatter is not forced onto it. Only a name whose own words reach WAKE_CONFIDENCE
counts. After the name alone, the next dictation phrase within CAPTURE_SECONDS is the question (no grammar switch,
so no audio is lost between the name and the question).
Nothing is recorded to disk or sent anywhere; the child prints only the accepted question text.
The listener thread restarts a child that dies, with backoff, and stops it whenever the desktop says so (switch
off, replies stopped, Hold to talk held, an answer being spoken, the app quitting).
"""
import queue
import subprocess
import threading
import time

from .behavior import ASSISTANT_NAME
from .owned_process import ProcessOwnershipError, owned_process
from .voice import MAX_REQUEST_CHARS, MIN_CONFIDENCE, _json_line, _pipe_lines, clean_text, powershell_command

DEFAULT_NAME = 'Jarvis'
WAKE_CONFIDENCE = 0.5     # Name words scored 0.88-0.89; chatter and 3 min of room noise never matched the name.
CAPTURE_SECONDS = 8       # Silence allowed after the name alone before giving up.
READY_TIMEOUT = 20
QUESTION_TIMEOUT = 40     # After the name: a question (or 'nothing') must arrive within this time.
BACKOFF = (2, 5, 15, 30, 60)
STABLE_SECONDS = 120      # A child that ran this long resets the backoff.
PERMANENT = ('no_speech', 'no_recognizer')   # A restart cannot help: wait until want() changes.

WAKE_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
$utf8 = New-Object System.Text.UTF8Encoding($false)
$out = New-Object System.IO.StreamWriter([Console]::OpenStandardOutput(), $utf8)
$out.AutoFlush = $true
function Say($value) { $out.WriteLine(($value | ConvertTo-Json -Compress)) }
try { Add-Type -AssemblyName System.Speech } catch { Say @{error='no_speech'}; exit 3 }
$culture = New-Object System.Globalization.CultureInfo('en-US')
try { $engine = New-Object System.Speech.Recognition.SpeechRecognitionEngine($culture) }
catch { Say @{error='no_recognizer'}; exit 3 }
$name = '__NAME__'
$nameWords = $name.Split(' ').Count
function Grammar-Of($builder, $label) {
  $builder.Culture = $culture
  $grammar = New-Object System.Speech.Recognition.Grammar($builder); $grammar.Name = $label; $grammar
}
function Load-Wake {
  $engine.UnloadAllGrammars()
  $only = New-Object System.Speech.Recognition.GrammarBuilder; $only.Append($name)
  $ask = New-Object System.Speech.Recognition.GrammarBuilder; $ask.Append($name); $ask.AppendDictation()
  $filler = New-Object System.Speech.Recognition.DictationGrammar; $filler.Name = 'filler'
  $engine.LoadGrammar((Grammar-Of $only 'name')); $engine.LoadGrammar((Grammar-Of $ask 'ask')); $engine.LoadGrammar($filler)
}
function Name-Confidence($result) {
  if ($result.Words.Count -lt $nameWords) { return 0 }
  $low = 1.0
  for ($i = 0; $i -lt $nameWords; $i++) { $low = [Math]::Min($low, $result.Words[$i].Confidence) }
  $low
}
function Rest-Of($result, $first) {
  $words = @(); for ($i = $first; $i -lt $result.Words.Count; $i++) { $words += $result.Words[$i].Text }
  ($words -join ' ').Trim()
}
try { Load-Wake; __INPUT__ } catch { Say @{error='no_microphone'}; exit 4 }
$null = Register-ObjectEvent -InputObject $engine -EventName SpeechRecognized -SourceIdentifier heard
$null = Register-ObjectEvent -InputObject $engine -EventName RecognizeCompleted -SourceIdentifier done
$engine.RecognizeAsync([System.Speech.Recognition.RecognizeMode]::Multiple)
Say @{ready=$true; recognizer=$engine.RecognizerInfo.Id}
$awaiting = $null   # After the name alone: the time it was heard; the next dictation phrase is the question.
while ($true) {
  if ($awaiting -ne $null -and ((Get-Date) - $awaiting).TotalSeconds -gt __CAPTURE__) { $awaiting = $null; Say @{nothing=$true} }
  $item = Wait-Event -Timeout 1
  if ($item -eq $null) { continue }
  Remove-Event -EventIdentifier $item.EventIdentifier
  if ($item.SourceIdentifier -eq 'done') { Say @{ended=$true}; exit 5 }
  $result = $item.SourceEventArgs.Result
  if ($result.Grammar.Name -eq 'filler') {
    if ($awaiting -ne $null -and $result.Confidence -ge __ASK__ -and $result.Text.Trim()) {
      $awaiting = $null; Say @{question=$result.Text.Trim()}
    }
    continue
  }
  $confidence = Name-Confidence $result
  if ($confidence -lt __WAKE__) { continue }
  $rest = Rest-Of $result $nameWords
  if ($result.Grammar.Name -eq 'ask' -and $rest) {
    $awaiting = $null
    if ($result.Confidence -ge __ASK__) { Say @{question=$rest; wake=$confidence} } else { Say @{nothing=$true} }
    continue
  }
  $awaiting = Get-Date
  Say @{wake=$confidence}
}
'''


def valid_name(value):
    """The assistant name as the settings validate it (1-30 letters and spaces); anything else uses the default."""
    value = ' '.join(value.split()) if isinstance(value, str) else ''
    return value if len(value) <= 30 and ASSISTANT_NAME.fullmatch(value) else DEFAULT_NAME


def wake_script(name, *, wake=WAKE_CONFIDENCE, ask=MIN_CONFIDENCE, device='$engine.SetInputToDefaultAudioDevice()'):
    name = valid_name(name)   # Letters and spaces only: safe inside a PowerShell single-quoted literal.
    return (WAKE_SCRIPT.replace('__NAME__', name).replace('__WAKE__', str(wake)).replace('__ASK__', str(ask))
            .replace('__CAPTURE__', str(CAPTURE_SECONDS)).replace('__INPUT__', device))


class WakeListener:
    """Keeps one wake child running while wanted. Events for the Tk thread on `events`:
    ('waiting', name), ('wake',), ('question', text), ('nothing',), ('error', code), ('off',)."""

    def __init__(self, *, spawn=owned_process, clock=time.monotonic, backoff=BACKOFF, script=wake_script):
        self.spawn, self.clock, self.backoff, self.script = spawn, clock, backoff, script
        self.events = queue.Queue()
        self.lock = threading.Condition()
        self.wanted_name = None    # None = stopped.
        self.closed = False
        self.failures = 0
        self.changes = 0           # Counts want()/close() changes, so a quick off-and-on is still seen.
        self.thread = threading.Thread(target=self._loop, name='teams-desktop-wake', daemon=True)
        self.thread.start()

    def want(self, name):
        """Run with this wake name, or stop the child when name is None."""
        with self.lock:
            if name != self.wanted_name:
                self.wanted_name = name
                self.changes += 1
                self.lock.notify_all()

    def close(self):
        with self.lock:
            self.closed, self.wanted_name = True, None
            self.changes += 1
            self.lock.notify_all()

    def _current(self, name):
        with self.lock:
            return not self.closed and self.wanted_name == name

    def _loop(self):
        while True:
            with self.lock:
                while not self.closed and self.wanted_name is None:
                    self.lock.wait()
                if self.closed:
                    return
                name, seen = self.wanted_name, self.changes
            started = self.clock()
            code = self._run_child(name)
            if not self._current(name):
                self.events.put(('off',))
                continue
            self.failures = 0 if self.clock() - started >= STABLE_SECONDS else self.failures + 1
            if code:
                self.events.put(('error', code))
            delay = self.backoff[min(self.failures, len(self.backoff)) - 1] if self.failures else self.backoff[0]
            with self.lock:   # Wait out the backoff (forever after a permanent failure) unless told to stop or change.
                self.lock.wait_for(lambda: self.closed or self.changes != seen,
                                   timeout=None if code in PERMANENT else delay)

    def _run_child(self, name):
        """One child lifetime. Returns an error code to report, or None."""
        lines = queue.Queue()
        try:
            with self.spawn(powershell_command(self.script(name)), stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
                threading.Thread(target=_pipe_lines, args=(process.stdout, lines), daemon=True).start()
                deadline = self.clock() + READY_TIMEOUT
                waiting_for = 'ready'
                while self._current(name):
                    try:
                        line = lines.get(timeout=0.2)
                    except queue.Empty:
                        if deadline is not None and self.clock() > deadline:
                            return 'speech_failed'
                        continue
                    if line is None:
                        return None if waiting_for != 'ready' else 'speech_failed'
                    value = _json_line(line) or {}
                    if value.get('error'):
                        return value['error']
                    if value.get('ready'):
                        waiting_for, deadline = 'name', None
                        self.events.put(('waiting', name))
                    elif value.get('question'):
                        text = clean_text(value['question'], MAX_REQUEST_CHARS)
                        self.events.put(('question', text) if text else ('nothing',))
                        waiting_for, deadline = 'name', None
                    elif value.get('nothing'):
                        self.events.put(('nothing',))
                        waiting_for, deadline = 'name', None
                    elif value.get('wake') is not None:
                        self.events.put(('wake',))
                        waiting_for, deadline = 'question', self.clock() + QUESTION_TIMEOUT
                return None
        except ProcessOwnershipError:
            return 'no_speech'


def save_listening(config_path, on):
    """Save the voice bar's 'listen for the name' switch (reply_behavior.listen_for_name) like save_character does."""
    from .behavior import reply_behavior
    from .behavior_updates import atomic_write_config, config_edit_lock, read_config_snapshot
    with config_edit_lock(config_path):
        raw, current = read_config_snapshot(config_path)
        behavior = current.get('reply_behavior', {})
        candidate = {**current, 'reply_behavior': {**(behavior if isinstance(behavior, dict) else {}),
                                                   'listen_for_name': bool(on)}}
        reply_behavior(candidate)   # Refuse to write a configuration the worker would reject.
        atomic_write_config(config_path, candidate, expected_bytes=raw)
