"""Process-wide immutable Windows ABI definitions; no native calls on import.

ctypes keeps pointer/prototype types alive. Define layouts once here, never in a
status/read/paint/launch path. Buffers, callbacks, settings and handles belong to
their individual operation, not this catalog. Fixed-width integers keep the
non-wide-character layouts testable on the offline Linux tooling image.
"""
import ctypes as c
from types import MappingProxyType

DWORD = c.c_uint32
LONG = c.c_int32
HANDLE = c.c_void_p


class Point(c.Structure):
    _fields_ = [('x', LONG), ('y', LONG)]


class Size(c.Structure):
    _fields_ = [('cx', LONG), ('cy', LONG)]


class Rect(c.Structure):
    _fields_ = [('left', LONG), ('top', LONG), ('right', LONG), ('bottom', LONG)]


class DataBlob(c.Structure):
    _fields_ = [('size', DWORD), ('data', c.POINTER(c.c_ubyte))]


class MonitorInfo(c.Structure):
    _fields_ = [('size', DWORD), ('monitor', Rect), ('work', Rect), ('flags', DWORD)]


class Blend(c.Structure):
    _fields_ = [('operation', c.c_ubyte), ('flags', c.c_ubyte),
                ('constant_alpha', c.c_ubyte), ('alpha_format', c.c_ubyte)]


class BitmapHeader(c.Structure):
    _fields_ = [('size', DWORD), ('width', LONG), ('height', LONG),
                ('planes', c.c_uint16), ('bits', c.c_uint16), ('compression', DWORD),
                ('image_size', DWORD), ('xppm', LONG), ('yppm', LONG),
                ('used', DWORD), ('important', DWORD)]


class StartupInput(c.Structure):
    _fields_ = [('version', DWORD), ('callback', HANDLE),
                ('suppress_thread', LONG), ('suppress_codecs', LONG)]


class JobBasic(c.Structure):
    _fields_ = [('per_process', c.c_int64), ('per_job', c.c_int64),
                ('flags', DWORD), ('minimum', c.c_size_t), ('maximum', c.c_size_t),
                ('active', DWORD), ('affinity', c.c_size_t),
                ('priority', DWORD), ('scheduling', DWORD)]


class JobIO(c.Structure):
    _fields_ = [(name, c.c_uint64) for name in
                ('read', 'write', 'other', 'readbytes', 'writebytes', 'otherbytes')]


class JobExtended(c.Structure):
    _fields_ = [('basic', JobBasic), ('io', JobIO), ('process_memory', c.c_size_t),
                ('job_memory', c.c_size_t), ('peak_process', c.c_size_t), ('peak_job', c.c_size_t)]


class ThreadEntry(c.Structure):
    _fields_ = [(name, DWORD) for name in ('size', 'usage', 'tid', 'pid')]
    _fields_ += [('base', LONG), ('delta', LONG), ('flags', DWORD)]


# Only the prototype TYPE is shared. A tray loop constructs and owns its callback
# INSTANCE until its window/class teardown has completed.
_callback_factory = getattr(c, 'WINFUNCTYPE', c.CFUNCTYPE)
WindowProcedure = _callback_factory(c.c_ssize_t, HANDLE, DWORD, c.c_size_t, c.c_ssize_t)


class TrayWindowClass(c.Structure):
    _fields_ = [('style', DWORD), ('procedure', WindowProcedure),
                ('class_extra', c.c_int32), ('window_extra', c.c_int32),
                ('instance', HANDLE), ('icon', HANDLE), ('cursor', HANDLE),
                ('background', HANDLE), ('menu_name', c.c_wchar_p), ('class_name', c.c_wchar_p)]


class TrayIconData(c.Structure):
    _fields_ = [('size', DWORD), ('window', HANDLE), ('id', DWORD), ('flags', DWORD),
                ('callback', DWORD), ('icon', HANDLE), ('tip', c.c_wchar * 128),
                ('state', DWORD), ('state_mask', DWORD), ('info', c.c_wchar * 256),
                ('timeout', DWORD), ('info_title', c.c_wchar * 64), ('info_flags', DWORD),
                ('guid', c.c_byte * 16), ('balloon_icon', HANDLE)]


class WaveFormat(c.Structure):   # WAVEFORMATEX for winmm waveIn (voice_whisper.py).
    _fields_ = [('format_tag', c.c_uint16), ('channels', c.c_uint16), ('samples_per_second', DWORD),
                ('bytes_per_second', DWORD), ('block_align', c.c_uint16), ('bits_per_sample', c.c_uint16),
                ('extra_size', c.c_uint16)]


class WaveHeader(c.Structure):   # WAVEHDR
    _fields_ = [('data', HANDLE), ('buffer_length', DWORD), ('bytes_recorded', DWORD), ('user', c.c_size_t),
                ('flags', DWORD), ('loops', DWORD), ('next', HANDLE), ('reserved', c.c_size_t)]


DATA_BLOB_POINTER = c.POINTER(DataBlob)
MONITOR_INFO_POINTER = c.POINTER(MonitorInfo)
THREAD_ENTRY_POINTER = c.POINTER(ThreadEntry)
TRAY_WINDOW_CLASS_POINTER = c.POINTER(TrayWindowClass)
TRAY_ICON_DATA_POINTER = c.POINTER(TrayIconData)
WAVE_FORMAT_POINTER = c.POINTER(WaveFormat)
WAVE_HEADER_POINTER = c.POINTER(WaveHeader)
JOB_TYPES = (JobExtended, ThreadEntry, THREAD_ENTRY_POINTER)
LAYOUTS = MappingProxyType({kind.__name__: kind for kind in (
    Point, Size, Rect, DataBlob, MonitorInfo, Blend, BitmapHeader, StartupInput,
    JobBasic, JobIO, JobExtended, ThreadEntry, TrayWindowClass, TrayIconData, WaveFormat, WaveHeader)})


def layout_manifest():
    """Describe binary layout, without creating a native object or holding data."""
    return {'pointer_bytes': c.sizeof(c.c_void_p), 'wchar_bytes': c.sizeof(c.c_wchar),
        'layouts': {name: {'size': c.sizeof(kind), 'alignment': c.alignment(kind),
            'fields': {field[0]: {'offset': getattr(kind, field[0]).offset,
                                 'size': getattr(kind, field[0]).size}
                       for field in kind._fields_}}
            for name, kind in sorted(LAYOUTS.items())}}
