"""Offline native ABI identity and tray teardown regressions."""
import ctypes
from ctypes import wintypes
from pathlib import Path
import queue
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import desktop_alpha, desktop_visuals, win32_types
from teams_assistant.desktop_tray import WindowsTray


class Function:
    def __init__(self, implementation=lambda *_:1):
        self.implementation = implementation
    def __call__(self, *args):
        return self.implementation(*args)


class TrayNative:
    """Only the external Win32 calls are fake; ctypes layouts/callbacks are real."""
    def __init__(self, messages=(), *, register=True, create=True, add=True, unregister=True):
        self.messages = list(messages)
        self.register_ok, self.create_ok, self.add_ok = register, create, add
        self.unregister_ok = unregister
        self.calls, self.class_types, self.classes, self.icons = [], [], [], []
        self.callback = None
        self.tray = None
        self.stop_during_create = False
        self.user = SimpleNamespace(**{name:Function() for name in (
            'DefWindowProcW', 'RegisterClassW', 'UnregisterClassW', 'CreateWindowExW',
            'LoadIconW', 'LoadImageW', 'DestroyIcon', 'CreatePopupMenu', 'AppendMenuW',
            'TrackPopupMenu', 'DestroyMenu', 'GetCursorPos', 'SetForegroundWindow',
            'DestroyWindow', 'PostMessageW', 'RegisterWindowMessageW', 'GetMessageW',
            'TranslateMessage', 'DispatchMessageW', 'PostQuitMessage')})
        self.shell = SimpleNamespace(Shell_NotifyIconW=Function(self.notify))
        self.kernel = SimpleNamespace(GetModuleHandleW=Function(lambda *_:10))
        self.user.RegisterClassW = Function(self.register)
        self.user.UnregisterClassW = Function(self.unregister)
        self.user.CreateWindowExW = Function(self.create)
        self.user.LoadImageW = Function(lambda *_:600)
        self.user.LoadIconW = Function(lambda *_:601)
        self.user.DestroyIcon = Function(lambda value:self.record('destroy_icon', value))
        self.user.DestroyWindow = Function(self.destroy)
        self.user.RegisterWindowMessageW = Function(lambda *_:0xC001)
        self.user.GetMessageW = Function(self.message)
        self.user.DispatchMessageW = Function(self.dispatch)
        self.user.PostMessageW = Function(self.post)
        self.user.PostQuitMessage = Function(lambda *_:self.messages.insert(0, 0) or 1)
        self.user.CreatePopupMenu = Function(lambda:700)
        self.user.TrackPopupMenu = Function(lambda *_:1)
        self.user.DestroyMenu = Function(lambda value:self.record('destroy_menu', value))

    def record(self, name, value):
        self.calls.append((name, value))
        return 1

    def library(self, name, **_options):
        return {'user32':self.user, 'shell32':self.shell, 'kernel32':self.kernel}[name]

    def register(self, value):
        self.class_types.append(type(value._obj))
        if self.register_ok:
            self.classes.append(value._obj)
            self.callback = value._obj.procedure
        return int(self.register_ok)

    def unregister(self, *_args):
        self.calls.append(('unregister', isinstance(self.tray._native_callback, win32_types.WindowProcedure)))
        return int(self.unregister_ok)

    def create(self, *_args):
        if self.stop_during_create:
            self.tray.stop()
        return 500 if self.create_ok else 0

    def notify(self, action, data):
        self.calls.append(('icon_action', action))
        if action == 0:
            self.icons.append(data._obj)
        return int(self.add_ok) if action == 0 else 1

    def destroy(self, window):
        self.calls.append(('destroy_window', window))
        self.callback(window, 0x0002, 0, 0)
        return 1

    def post(self, window, message, wparam, lparam):
        self.messages.append((message, wparam, lparam))
        return 1

    def message(self, pointer, *_args):
        value = self.messages.pop(0) if self.messages else 0
        if value == 'stop':
            self.tray.stop()
            value = self.messages.pop(0)
        if isinstance(value, tuple):
            pointer._obj.hWnd = 500
            pointer._obj.message, pointer._obj.wParam, pointer._obj.lParam = value
            return 1
        return value

    def dispatch(self, pointer):
        message = pointer._obj
        return self.callback(500, message.message, message.wParam, message.lParam)

    def run(self, *, icon_path='trusted.ico'):
        tray = self.tray = WindowsTray(queue.Queue(), icon_path=icon_path)
        with patch.object(ctypes, 'WinDLL', self.library, create=True):
            tray._run()
        return tray


class DesktopNativeTests(unittest.TestCase):
    def test_alpha_uses_catalog_types_and_keeps_existing_layout_api(self):
        for name in ('Point', 'Size', 'Rect', 'Blend', 'BitmapHeader', 'StartupInput'):
            self.assertIs(getattr(desktop_alpha, name), getattr(win32_types, name))
        self.assertIs(desktop_visuals.MonitorInfo, win32_types.MonitorInfo)

    def test_repeated_monitor_reads_reuse_types_and_have_independent_buffers(self):
        snapshots, prototypes = [], []
        def read(_monitor, value):
            snapshots.append(value._obj)
            prototypes.append(user.GetMonitorInfoW.argtypes[1])
            value._obj.work = win32_types.Rect(-20, 0, 1900, 1000)
            return 1
        user = SimpleNamespace(MonitorFromPoint=Function(lambda *_:1), GetMonitorInfoW=Function(read))
        with patch.object(ctypes, 'WinDLL', lambda *_args, **_kwargs:user, create=True), patch.object(desktop_visuals.os, 'name', 'nt'):
            self.assertEqual(desktop_visuals.monitor_workarea(0, 0, (0, 0, 10, 10)), (-20, 0, 1900, 1000))
            before = len(ctypes._pointer_type_cache)
            for index in range(100):
                self.assertEqual(desktop_visuals.monitor_workarea(index, 0, (0, 0, 10, 10)), (-20, 0, 1900, 1000))
            self.assertEqual(len(ctypes._pointer_type_cache), before)
        self.assertEqual(len({id(value) for value in snapshots}), 101)
        self.assertTrue(all(type(value) is win32_types.MonitorInfo for value in snapshots))
        self.assertTrue(all(value is win32_types.MONITOR_INFO_POINTER for value in prototypes))

    def test_repeated_failed_tray_registration_does_not_create_abi_types(self):
        native = TrayNative(register=False)
        native.run()
        before = len(ctypes._pointer_type_cache)
        for _ in range(100):
            tray = native.run()
            self.assertIsNone(tray.hwnd)
            self.assertFalse(tray.available)
            self.assertEqual(tray.events.get_nowait(), 'tray_error')
        self.assertEqual(len(ctypes._pointer_type_cache), before)
        self.assertTrue(all(kind is win32_types.TrayWindowClass for kind in native.class_types))
        self.assertIs(native.user.RegisterClassW.argtypes[0], win32_types.TRAY_WINDOW_CLASS_POINTER)
        self.assertIs(native.shell.Shell_NotifyIconW.argtypes[1], win32_types.TRAY_ICON_DATA_POINTER)

    def test_message_loop_error_removes_icon_window_and_class_exactly_once(self):
        native = TrayNative([-1])
        tray = native.run()
        self.assertEqual(native.calls.count(('destroy_window', 500)), 1)
        self.assertEqual(native.calls.count(('icon_action', 2)), 1)
        self.assertEqual(native.calls.count(('destroy_icon', 600)), 1)
        self.assertEqual(native.calls.count(('unregister', True)), 1)
        self.assertIsNone(tray._native_callback)
        self.assertIsNone(tray.hwnd)
        self.assertFalse(tray.available)
        self.assertEqual(tray.events.get_nowait(), 'tray_error')

    def test_menu_and_normal_stop_release_owned_resources_without_double_free(self):
        native = TrayNative([(0x8001, 0, 0x0205), 'stop'])
        tray = native.run()
        self.assertEqual(native.calls.count(('destroy_menu', 700)), 1)
        self.assertEqual(native.calls.count(('destroy_window', 500)), 1)
        self.assertEqual(native.calls.count(('icon_action', 2)), 1)
        self.assertEqual(native.calls.count(('destroy_icon', 600)), 1)
        self.assertEqual(native.calls.count(('unregister', True)), 1)
        self.assertEqual(tray.events.get_nowait(), 'show')
        self.assertTrue(tray.events.empty())
        self.assertIsNone(tray._native_callback)
        self.assertIsNone(tray.hwnd)
        self.assertFalse(tray.available)

    def test_early_stop_and_initialization_failures_release_only_owned_resources(self):
        stopped = TrayNative()
        stopped.stop_during_create = True
        tray = stopped.run()
        self.assertEqual(stopped.calls, [('destroy_window', 500), ('unregister', True)])
        self.assertTrue(tray.events.empty())
        for native, expected in ((TrayNative(create=False), [('unregister', True)]),
                (TrayNative(add=False), [('icon_action', 0), ('destroy_window', 500),
                                       ('destroy_icon', 600), ('unregister', True)])):
            tray = native.run()
            self.assertEqual(native.calls, expected)
            self.assertIsNone(tray.hwnd)
            self.assertFalse(tray.available)
            self.assertIsNone(tray._native_callback)

    def test_shared_system_icon_is_never_destroyed_and_mutable_tray_data_is_private(self):
        first, second = TrayNative(), TrayNative()
        first.run(icon_path=None)
        second.run(icon_path=None)
        for native in (first, second):
            self.assertFalse(any(name == 'destroy_icon' for name, _value in native.calls))
        self.assertIsNot(first.classes[0], second.classes[0])
        self.assertIsNot(first.icons[0], second.icons[0])
        self.assertIs(type(first.icons[0]), win32_types.TrayIconData)

    def test_callback_stays_owned_if_native_class_teardown_reports_failure(self):
        native = TrayNative(unregister=False)
        tray = native.run()
        self.assertIsInstance(tray._native_callback, win32_types.WindowProcedure)
        self.assertEqual(tray.events.get_nowait(), 'tray_error')
        registered = len(native.class_types)
        with patch.object(ctypes, 'WinDLL', native.library, create=True):
            tray._run()
        self.assertEqual(len(native.class_types), registered)
        self.assertEqual(tray.events.get_nowait(), 'tray_error')


if __name__ == '__main__':
    unittest.main()
