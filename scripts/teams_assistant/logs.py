"""Bounded diagnostics for the desktop's fixed child commands.

Children inherit only pipe write ends. The parent closes those copies promptly;
two small drainers keep stdout/stderr flowing into bounded, app-owned files.
"""
import os
from pathlib import Path
import stat
import threading

from .resource_limits import LOG_BACKUPS, LOG_MAX_BYTES

LOG_STEMS = frozenset(('worker-desktop', 'login-desktop', 'login-channels', 'login-files'))
READ_BYTES = 64 * 1024


def _open_log(path):
    """Never follow a substituted log link or open a nonregular sink."""
    try:
        current = path.lstat()
    except FileNotFoundError:
        current = None
    if current is not None and (not stat.S_ISREG(current.st_mode)
            or getattr(current, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
        raise ValueError('The app diagnostic log is unavailable.')
    flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_BINARY', 0)
    flags |= getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        opened, current = os.fstat(descriptor), path.lstat()
        if (not stat.S_ISREG(opened.st_mode) or not stat.S_ISREG(current.st_mode) or opened.st_nlink != 1
                or getattr(current, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
                or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)):
            raise ValueError('The app diagnostic log is unavailable.')
        return os.fdopen(descriptor, 'r+b', buffering=0)
    except BaseException:
        os.close(descriptor)
        raise


class _Archive:
    def __init__(self, path):
        self.path = path
        self.stream = None
        try:
            self.stream = _open_log(path)
            self._bound_existing(path.with_name(path.name + '.1'), create=False)
            self._bound_existing(path, stream=self.stream)
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _bound_existing(path, *, stream=None, create=True):
        if stream is None and not create and not path.exists():
            return
        owned = stream is None
        if owned:
            stream = _open_log(path)
        try:
            size = stream.seek(0, os.SEEK_END)
            if size > LOG_MAX_BYTES:
                stream.seek(-LOG_MAX_BYTES, os.SEEK_END)
                tail = stream.read(LOG_MAX_BYTES)
                stream.seek(0)
                stream.write(tail)
                stream.truncate()
            stream.seek(0, os.SEEK_END)
        finally:
            if owned:
                stream.close()

    def write(self, data):
        if len(data) > LOG_MAX_BYTES:
            data = data[-LOG_MAX_BYTES:]
        if self.stream.seek(0, os.SEEK_END) + len(data) > LOG_MAX_BYTES:
            self.stream.seek(max(0, self.stream.tell() - LOG_MAX_BYTES))
            previous = self.stream.read(LOG_MAX_BYTES)
            if LOG_BACKUPS:
                with _open_log(self.path.with_name(self.path.name + '.1')) as backup:
                    backup.write(previous)
                    backup.truncate()
            self.stream.seek(0)
            self.stream.truncate()
        self.stream.write(data)

    def close(self):
        if self.stream is not None:
            self.stream.close()
            self.stream = None


class ChildLogs:
    """Own the fixed child's pipes and their bounded drainers until EOF."""
    def __init__(self, root, stem):
        if stem not in LOG_STEMS:
            raise ValueError('Unsupported app diagnostic log.')
        self.writes = []
        self.reads = []
        self.archives = []
        self.threads = []
        self.stop = threading.Event()
        try:
            for suffix in ('.log', '.err'):
                self.archives.append(_Archive(Path(root) / (stem + suffix)))
                read, write = os.pipe()
                self.reads.append(os.fdopen(read, 'rb', buffering=0))
                self.writes.append(os.fdopen(write, 'wb', buffering=0))
                # Python 3.13 supports nonblocking anonymous pipes on Windows
                # too. Cleanup must not depend on a descendant closing stdout.
                os.set_blocking(read, False)
        except BaseException:
            self.close()
            raise

    def close_writes(self):
        for stream in self.writes:
            stream.close()

    def start(self):
        self.close_writes()
        for index, (source, archive) in enumerate(zip(self.reads, self.archives)):
            thread = threading.Thread(target=self._drain, args=(source, archive),
                name='teams-child-log-' + str(index), daemon=True)
            thread.start()
            self.threads.append(thread)

    def _drain(self, source, archive):
        try:
            while not self.stop.is_set():
                data = source.read(READ_BYTES)
                if data is None:
                    self.stop.wait(.01)
                    continue
                if not data:
                    return
                if archive.stream is not None:
                    try:
                        archive.write(data)
                    except (OSError, ValueError):
                        # A full disk/unavailable log must not block the child.
                        archive.close()
        except (OSError, ValueError):
            pass
        finally:
            source.close()
            archive.close()

    def close(self):
        self.close_writes()
        for thread in self.threads:
            thread.join(timeout=.25)
        self.stop.set()
        for thread in self.threads:
            thread.join(timeout=2)
        for stream in self.reads:
            stream.close()
        for archive in self.archives:
            archive.close()
