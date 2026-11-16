"""Server-owned local read roots and bounded project-location hints. No file contents."""
import os
from pathlib import Path
import re

MAX_ROOTS = 32
MAX_SCAN = 512
MAX_HINTS = 12


def normalize_roots(values):
    if not isinstance(values, (list, tuple)) or len(values) > MAX_ROOTS:
        raise ValueError('Invalid local read roots')
    result = []
    for value in values:
        raw = str(value)
        if (not raw or len(raw) > 1024 or raw.startswith(('\\\\', '//'))
                or any(ord(c) < 32 for c in raw) or not Path(raw).is_absolute()):
            raise ValueError('Local read roots must be absolute local directories')
        candidate = Path(raw).resolve(strict=True)
        if str(candidate).startswith(('\\\\', '//')) or not candidate.is_dir():
            raise ValueError('Local read root unavailable')
        if candidate not in result:
            result.append(candidate)
    return tuple(result)


def windows_roots(mask, drive_type):
    """Exclude network, unknown and absent drives without traversing their contents."""
    return [f'{chr(65 + index)}:\\' for index in range(26)
            if mask & (1 << index) and drive_type(f'{chr(65 + index)}:\\') in (2, 3, 6)]


def local_roots():
    if os.name == 'nt':
        import ctypes
        kernel = ctypes.windll.kernel32
        kernel.GetDriveTypeW.argtypes = [ctypes.c_wchar_p]
        kernel.GetDriveTypeW.restype = ctypes.c_uint
        values = windows_roots(kernel.GetLogicalDrives(), kernel.GetDriveTypeW)
    else:
        values = ['/']
    available = []
    for value in values:
        try:
            available.extend(normalize_roots([value]))
        except (OSError, ValueError):
            continue
    return tuple(available)


def name_matches(name, message):
    words = re.findall(r'[^\W_]+', str(message).casefold())[:200]
    compact = ''.join(re.findall(r'[^\W_]+', name.casefold()))
    return len(compact) >= 3 and any(compact == ''.join(words[index:index + width])
                                   for index in range(len(words)) for width in (1, 2, 3))


def project_hints(message, roots, home=None):
    """Two directory levels under common project locations, bounded by entry count."""
    home = Path(home) if home is not None else Path.home()
    queue = [(home / name, 0) for name in ('Desktop', 'Documents', 'Projects', 'repos', 'src')]
    results, seen, examined = [], set(), 0
    while queue and examined < MAX_SCAN and len(results) < MAX_HINTS:
        parent, depth = queue.pop(0)
        if parent in seen:
            continue
        seen.add(parent)
        if parent.is_symlink() or (hasattr(parent, 'is_junction') and parent.is_junction()):
            continue
        try:
            resolved = parent.resolve(strict=True)
            if not any(resolved.is_relative_to(root) for root in roots):
                continue
            with os.scandir(parent) as entries:
                for entry in entries:
                    examined += 1
                    if examined > MAX_SCAN:
                        break
                    if entry.name.startswith('.') or entry.name in ('node_modules', 'venv', '__pycache__'):
                        continue
                    path = Path(entry.path)
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False) or (hasattr(path, 'is_junction') and path.is_junction()):
                        continue
                    if name_matches(entry.name, message):
                        results.append(str(path))
                        if len(results) == MAX_HINTS:
                            break
                    if depth < 1:
                        queue.append((path, depth + 1))
        except (OSError, ValueError):
            continue
    return results
