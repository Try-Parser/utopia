"""Own a fixed child command and its descendants until the context exits.

Callers own their pipe streams and should join readers after the context exits,
so an exited parent cannot leave inherited pipe writers or background children.
"""
from contextlib import contextmanager
import os
import signal
import subprocess


class ProcessOwnershipError(OSError):
    pass


@contextmanager
def owned_process(command, **popen_kwargs):
    """Yield Popen; kill the owned process tree on every exit, including success."""
    process = job = None
    yielded = False
    try:
        options = dict(popen_kwargs)
        try:
            if os.name == 'nt':
                from .relay import _WindowsJob
                # A job owns descendants before the suspended command can run.
                job = _WindowsJob()
                options['creationflags'] = options.get('creationflags', 0) | 0x08000000 | 0x00000004
            else:
                options['start_new_session'] = True
            process = subprocess.Popen(command, **options)
            if job is not None:
                job.attach_and_resume(process)
        except Exception as error:
            raise ProcessOwnershipError('Unable to start an owned local command') from error
        yielded = True
        yield process
    finally:
        if job is not None:
            job.close()
        if process is not None:
            if os.name != 'nt':
                # The group can still contain children after its leader exits.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if process.poll() is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            try:
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                raise ProcessOwnershipError('Owned local command could not be stopped') from None
            finally:
                if not yielded:
                    # Failed job attachment never exposes the child to callers.
                    for pipe in (process.stdin,process.stdout,process.stderr):
                        if pipe is not None:
                            try:pipe.close()
                            except OSError:pass
