"""Windows notification icon. Its message thread communicates only by queue."""
import ctypes
from ctypes import wintypes
import threading
import queue

from .win32_types import (TrayWindowClass, TrayIconData, WindowProcedure,
    TRAY_WINDOW_CLASS_POINTER, TRAY_ICON_DATA_POINTER)


class WindowsTray:
    def __init__(self, events, icon_path=None):
        self.events = events
        self.icon_path = icon_path
        self.available = False
        self.hwnd = None
        self.thread = None
        self.notices = queue.Queue(maxsize=4)
        self.stopping = threading.Event()
        self._native_callback = None

    def start(self):
        if self.thread is not None and self.thread.is_alive():
            return
        self.stopping.clear()
        self.thread = threading.Thread(target=self._run, name='teams-desktop-tray', daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping.set()
        if self.hwnd:
            self.user.PostMessageW(self.hwnd, 0x0010, 0, 0)

    def notify(self, text):
        if self.available and self.hwnd:
            try:
                self.notices.put_nowait(str(text)[:200])
                self.user.PostMessageW(self.hwnd, 0x8002, 0, 0)
            except queue.Full:
                pass

    def _run(self):
        try:
            self._message_loop()
        except (OSError, ValueError, AttributeError):
            self.available = False
            self.events.put('tray_error')

    def _message_loop(self):
        if self._native_callback is not None:
            raise OSError('Previous notification icon teardown is incomplete')
        user = self.user = ctypes.WinDLL('user32', use_last_error=True)
        shell = ctypes.WinDLL('shell32', use_last_error=True)
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        user.DefWindowProcW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user.DefWindowProcW.restype = ctypes.c_ssize_t
        user.RegisterClassW.argtypes = (TRAY_WINDOW_CLASS_POINTER,)
        user.RegisterClassW.restype = wintypes.WORD
        user.UnregisterClassW.argtypes = (wintypes.LPCWSTR, wintypes.HINSTANCE)
        user.CreateWindowExW.argtypes = (wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                       wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       ctypes.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p)
        user.CreateWindowExW.restype = wintypes.HWND
        user.LoadIconW.argtypes = (wintypes.HINSTANCE, ctypes.c_void_p)
        user.LoadIconW.restype = wintypes.HICON
        user.LoadImageW.argtypes = (wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                                    ctypes.c_int, ctypes.c_int, wintypes.UINT)
        user.LoadImageW.restype = wintypes.HICON
        user.DestroyIcon.argtypes = (wintypes.HICON,)
        user.CreatePopupMenu.restype = wintypes.HMENU
        user.AppendMenuW.argtypes = (wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR)
        user.TrackPopupMenu.argtypes = (wintypes.HMENU, wintypes.UINT, ctypes.c_int,
                                       ctypes.c_int, ctypes.c_int, wintypes.HWND, ctypes.c_void_p)
        user.TrackPopupMenu.restype = wintypes.UINT
        user.DestroyMenu.argtypes = (wintypes.HMENU,)
        user.GetCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)
        user.SetForegroundWindow.argtypes = (wintypes.HWND,)
        user.DestroyWindow.argtypes = (wintypes.HWND,)
        user.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user.RegisterWindowMessageW.argtypes = (wintypes.LPCWSTR,)
        user.RegisterWindowMessageW.restype = wintypes.UINT
        user.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
        user.GetMessageW.restype = ctypes.c_int32
        user.TranslateMessage.argtypes = (ctypes.POINTER(wintypes.MSG),)
        user.DispatchMessageW.argtypes = (ctypes.POINTER(wintypes.MSG),)
        user.DispatchMessageW.restype = ctypes.c_ssize_t
        shell.Shell_NotifyIconW.argtypes = (wintypes.DWORD, TRAY_ICON_DATA_POINTER)
        shell.Shell_NotifyIconW.restype = wintypes.BOOL
        kernel.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
        kernel.GetModuleHandleW.restype = wintypes.HMODULE
        instance = kernel.GetModuleHandleW(None)
        class_name = 'UtopiaTeamsCompanionTray'
        icon = TrayIconData()
        window = None
        icon_added = False
        taskbar_created = user.RegisterWindowMessageW('TaskbarCreated')

        def remove_icon():
            nonlocal icon_added
            if icon_added:
                icon_added = False
                shell.Shell_NotifyIconW(2, ctypes.byref(icon))

        def procedure(hwnd, message, wparam, lparam):
            nonlocal window, icon_added
            if taskbar_created and message == taskbar_created:
                icon.flags = 1 | 2 | 4
                self.available = bool(shell.Shell_NotifyIconW(0, ctypes.byref(icon)))
                icon_added = self.available
                if not self.available:
                    self.events.put('tray_error')
                return 0
            if message == 0x8002:
                try:
                    icon.info = self.notices.get_nowait()
                    icon.info_title = 'Teams companion'
                    icon.info_flags, icon.timeout = 1, 6000
                    icon.flags = 1 | 2 | 4 | 16
                    shell.Shell_NotifyIconW(1, ctypes.byref(icon))
                except queue.Empty:
                    pass
                return 0
            if message == 0x8001:
                if lparam in (0x0202, 0x0203, 0x0405):  # click / double click / balloon click
                    self.events.put('show')
                elif lparam == 0x0205:
                    menu = user.CreatePopupMenu()
                    if not menu:
                        return 0
                    try:
                        for identity, title in ((1, 'Show companion'), (2, 'Hide companion'), (3, 'Quit companion')):
                            user.AppendMenuW(menu, 0, identity, title)
                        point = wintypes.POINT()
                        user.GetCursorPos(ctypes.byref(point))
                        user.SetForegroundWindow(hwnd)
                        selected = user.TrackPopupMenu(menu, 0x0100 | 0x0002, point.x, point.y, 0, hwnd, None)
                        if selected in (1, 2, 3):
                            self.events.put({1: 'show', 2: 'hide', 3: 'quit'}[selected])
                    finally:
                        user.DestroyMenu(menu)
                return 0
            if message == 0x0010:
                user.DestroyWindow(hwnd)
                return 0
            if message == 0x0002:
                remove_icon()
                self.available = False
                self.hwnd = None
                if window == hwnd:
                    window = None
                user.PostQuitMessage(0)
                return 0
            return user.DefWindowProcW(hwnd, message, wparam, lparam)

        # Keep callback alive for the lifetime of this message loop.
        callback = WindowProcedure(procedure)
        window_class = TrayWindowClass(procedure=callback, instance=instance, class_name=class_name)
        if not user.RegisterClassW(ctypes.byref(window_class)):
            raise OSError('Could not register notification icon')
        self._native_callback = callback
        owned_icon = None
        try:
            window = user.CreateWindowExW(0, class_name, class_name, 0, 0, 0, 0, 0, None, None, instance, None)
            if not window:
                raise OSError('Could not create notification icon window')
            self.hwnd = window
            if self.stopping.is_set():
                return
            icon.size, icon.window, icon.id = ctypes.sizeof(icon), window, 1
            if self.icon_path:
                owned_icon = user.LoadImageW(None,str(self.icon_path),1,0,0,0x0010 | 0x0040)
            icon.flags, icon.callback, icon.icon = 1 | 2 | 4, 0x8001, owned_icon or user.LoadIconW(None, ctypes.c_void_p(32512))
            icon.tip = 'Teams companion · Show, Hide or Quit'
            if not shell.Shell_NotifyIconW(0, ctypes.byref(icon)):
                raise OSError('Could not add notification icon')
            icon_added = True
            self.available = True
            message = wintypes.MSG()
            while True:
                result = user.GetMessageW(ctypes.byref(message), None, 0, 0)
                if result == -1:
                    raise OSError('Notification icon message loop failed')
                if not result:
                    break
                user.TranslateMessage(ctypes.byref(message))
                user.DispatchMessageW(ctypes.byref(message))
        finally:
            try:
                if window:
                    owned_window, window = window, None
                    user.DestroyWindow(owned_window)
            finally:
                try:
                    try:
                        remove_icon()
                    finally:
                        if owned_icon:
                            user.DestroyIcon(owned_icon)
                finally:
                    self.available = False
                    self.hwnd = None
                    if not user.UnregisterClassW(class_name, instance):
                        raise OSError('Notification icon class could not be released')
                    self._native_callback = None
