"""Claude Desktop extension entry: start the installed assistant's connector over stdio.

Run by the assistant's own runtime (runtime\\python.exe -I -B). All logic lives in the installed app, so it updates
with Setup.exe; this file only finds the app next to the runtime and protects the protocol stream.
"""
import os
from pathlib import Path
import sys


def protocol_stream():
    """The real stdout as a binary stream; fd 1 and sys.stdout then point at stderr, so a stray print or C-level
    write from imported code can never corrupt the protocol."""
    sys.stdout.flush()
    real = os.dup(1)
    os.dup2(2, 1)
    if os.name == 'nt':
        import msvcrt
        msvcrt.setmode(real, os.O_BINARY)   # Bare LF: no CRLF translation on the protocol stream.
    sys.stdout = sys.stderr
    return os.fdopen(real, 'wb', buffering=0)


def application_scripts(executable):
    """runtime\\python.exe -> app\\scripts of the same installation; linked or missing paths are refused."""
    runtime = Path(executable).absolute().parent
    scripts = runtime.parent / 'app' / 'scripts'
    for path in (scripts / 'teams_assistant', scripts, *scripts.parents):
        if path.is_symlink() or getattr(path, 'is_junction', lambda: False)() or not path.is_dir():
            raise SystemExit('Utopia Teams Assistant is not installed next to this runtime.')
    return scripts


def main(executable=None):
    stream = protocol_stream()
    sys.path.insert(0, str(application_scripts(executable or sys.executable)))
    from teams_assistant import desktop_connector
    return desktop_connector.main(stream)


if __name__ == '__main__':
    raise SystemExit(main())
