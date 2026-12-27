import ctypes
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import foreground_tracker as tracker
import main
from foreground_tracker import ForegroundTracker, PasteTarget


class PasteTargetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.api = Mock()
        self.windows = {10, 11, 20, 30, 40}
        self.api.IsWindow.side_effect = self.windows.__contains__
        self.api.IsWindowVisible.side_effect = self.windows.__contains__
        self.api.GetAncestor.side_effect = self.ancestor
        self.api.GetWindowLongW.return_value = 0
        self.api.IsChild.side_effect = lambda parent, child: (parent, child) == (10, 11)
        self.owners = {}
        self.non_roots = {}
        self.classes = {10: "CabinetWClass", 11: "InputSiteWindowClass", 20: "Application", 30: "Coppy"}
        for mock in (
            patch.object(tracker, "_user32", return_value=self.api),
            patch.object(tracker, "_thread_and_pid", side_effect=lambda hwnd: (hwnd + 100, 300 if hwnd == 30 else 200)),
            patch.object(tracker, "window_class", side_effect=lambda hwnd: self.classes.get(hwnd, "App")),
            patch.object(tracker, "_is_cloaked", return_value=False),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def ancestor(self, window, mode):
        lookup = self.owners if mode == tracker.GA_ROOTOWNER else self.non_roots
        return lookup.get(window, window)

    def test_shell_staging_and_tray_never_replace_last_real_target(self) -> None:
        self.api.GetForegroundWindow.return_value = 10
        with patch.object(tracker, "_gui_info", side_effect=[
            SimpleNamespace(hwndFocus=0),
            SimpleNamespace(hwndFocus=11),
        ]):
            subject = ForegroundTracker()
            subject._own_pid = 300
            for shell_class in (
                "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "ForegroundStaging",
                "XamlExplorerHostIslandWindow", "MultitaskingViewFrame", "TaskSwitcherWnd",
                "NotifyIconOverflowWindow", "EdgeUiInputWndClass",
            ):
                self.classes[20] = shell_class
                self.assertIsNone(tracker._target_for_window(20, subject._own_pid))
            subject._record_foreground(20)
            subject._record_foreground(30)
        self.assertEqual(subject.last_target, PasteTarget(10, 200, 11, 111))
        subject.stop()
        self.assertEqual(self.api.UnhookWinEvent.call_count, 2)

    def test_direct_click_replaces_earlier_target_and_keeps_existing_child(self) -> None:
        self.api.GetForegroundWindow.return_value = 40
        with patch.object(tracker, "_gui_info", side_effect=[
            SimpleNamespace(hwndFocus=0),
            SimpleNamespace(hwndFocus=0),
            SimpleNamespace(hwndFocus=11),
        ]):
            subject = ForegroundTracker()
            subject._own_pid = 300
            subject._record_foreground(10)
            subject._record_foreground(30)
        target = PasteTarget(10, 200, 11, 111)
        self.assertEqual(subject.last_target, target)
        self.assertTrue(tracker.focus_is_ready(target, 10, 11))
        self.assertFalse(tracker.focus_is_ready(target, 10, 10))
        self.assertFalse(tracker.focus_is_ready(target, 10, 40))
        subject.stop()

    def test_remembers_focus_changed_inside_foreground_and_waits_for_that_child(self) -> None:
        self.api.GetForegroundWindow.return_value = 10
        self.non_roots[11] = 10
        self.api.IsChild.side_effect = lambda parent, child: parent == 10 and child in (11, 12)
        with patch.object(tracker, "_gui_info", side_effect=[
            SimpleNamespace(hwndFocus=12),
            SimpleNamespace(hwndFocus=11),
        ]):
            subject = ForegroundTracker()
            subject._own_pid = 300
            subject._on_event(None, tracker.EVENT_OBJECT_FOCUS, 11, 0, 0, 0, 0)
            self.api.GetForegroundWindow.return_value = 30
            subject._record_foreground(30)
        target = PasteTarget(10, 200, 11, 111)
        self.assertEqual(subject.last_target, target)
        self.assertFalse(tracker.focus_is_ready(target, 10, 12))
        self.assertTrue(tracker.focus_is_ready(target, 10, 11))
        subject.stop()

    def test_target_follows_root_owner_and_rejects_unusable_candidates(self) -> None:
        self.owners[20] = 10
        self.assertEqual(tracker._target_for_window(20, 300), PasteTarget(10, 200))
        self.assertTrue(tracker.target_is_foreground(PasteTarget(10, 200), 20))
        self.assertFalse(tracker.target_is_foreground(PasteTarget(10, 999), 20))

        self.non_roots[11] = 10
        self.assertIsNone(tracker._target_for_window(11, 300))
        self.assertIsNone(tracker._target_for_window(30, 300))
        self.api.GetWindowLongW.side_effect = lambda window, flags: tracker.WS_EX_TOOLWINDOW if window == 20 else 0
        self.assertIsNone(tracker._target_for_window(20, 300))
        self.api.GetWindowLongW.side_effect = None
        tracker._is_cloaked.side_effect = lambda window: window == 10
        self.assertIsNone(tracker._target_for_window(20, 300))
        tracker._is_cloaked.side_effect = None
        self.api.IsWindowVisible.side_effect = lambda window: window != 10
        self.assertIsNone(tracker._target_for_window(20, 300))

    def test_activation_does_not_attach_or_set_focus_on_top_level(self) -> None:
        self.api.IsIconic.return_value = True
        self.assertTrue(tracker.activate_window(PasteTarget(10, 200)))
        self.api.ShowWindowAsync.assert_called_once_with(10, tracker.SW_RESTORE)
        self.api.SetForegroundWindow.assert_called_once_with(10)
        self.api.AttachThreadInput.assert_not_called()
        self.api.SetFocus.assert_not_called()

    def test_restore_uses_only_valid_child_and_detaches_in_finally(self) -> None:
        self.api.GetForegroundWindow.return_value = 10
        self.api.IsWindowEnabled.return_value = True
        with patch.object(ctypes.windll.kernel32, "GetCurrentThreadId", return_value=999):
            tracker.restore_child_focus(PasteTarget(10, 200, 11, 101), 10)
            self.api.SetFocus.assert_not_called()
            tracker.restore_child_focus(PasteTarget(10, 200, 11, 111), 10)
        self.api.SetFocus.assert_called_once_with(11)
        self.assertEqual([call.args for call in self.api.AttachThreadInput.call_args_list], [
            (999, 111, True), (999, 111, False),
        ])

    def test_sendinput_uses_matching_key_events_and_handles_partial_send(self) -> None:
        events = []

        def send(length, inputs, size):
            self.assertEqual(ctypes.sizeof(tracker._Input), size)
            events.append([(item.data.ki.wVk, item.data.ki.dwFlags) for item in inputs])
            return 2 if length == 4 else length

        self.api.SendInput.side_effect = send
        self.assertEqual(tracker.send_paste(), 2)
        self.assertEqual(events, [
            [(0x11, 0), (0x56, 0), (0x56, 2), (0x11, 2)],
            [(0x56, 2), (0x11, 2)],
        ])


class PasteDeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = main.Application.__new__(main.Application)
        self.app._paste_pending = False
        self.target = PasteTarget(10, 200, 11, 111)
        self.app.foreground_tracker = SimpleNamespace(last_target=self.target)
        self.app.monitor = Mock()
        self.app.main_window = Mock()
        self.app.main_window.winId.return_value = 30
        self.app._paste_log = Mock()
        self.api = {}
        self.now = 10.0
        clock = patch.object(main.time, "monotonic", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        defaults = {
            "activate_window": True, "target_is_valid": True, "target_is_foreground": True,
            "clipboard_has_open_window": False,
            "foreground_window": 10, "clipboard_sequence": 44, "modifier_keys_down": False,
            "current_focus_and_menu": (11, False), "focus_belongs_to_window": True,
            "focus_is_ready": True, "send_paste": 4,
            "window_class": "TestWindow", "window_title": "Paste target",
            "restore_child_focus": None,
        }
        for name, result in defaults.items():
            patcher = patch.object(main, name, return_value=result)
            self.api[name] = patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(main.QTimer, "singleShot")
        self.timer = patcher.start()
        self.addCleanup(patcher.stop)

    def advance(self, seconds: float) -> None:
        self.now += seconds
        self.timer.call_args.args[1]()

    def test_uses_same_paste_path_for_text_and_image(self) -> None:
        for payload in (("text", "test text", ""), ("image", "", "fixture.png")):
            with self.subTest(payload=payload):
                self.app._on_paste_requested(*payload)
                self.app.monitor.copy_to_clipboard.assert_called_with(*payload)
                self.assertTrue(self.app._paste_pending)
                self.advance(main._PASTE_READY_SECONDS + 0.01)
                self.assertFalse(self.app._paste_pending)
        self.assertEqual(self.api["send_paste"].call_count, 2)
        self.app.main_window.hide.assert_called()
        self.api["restore_child_focus"].assert_not_called()
        self.assertNotIn("test text", str(self.app._paste_log.call_args_list))
        self.assertNotIn("fixture.png", str(self.app._paste_log.call_args_list))

    def test_waits_for_stable_focus_after_modifier_release(self) -> None:
        self.app._on_paste_requested("text", "test", "")
        self.api["modifier_keys_down"].return_value = True
        self.advance(0.1)
        self.api["send_paste"].assert_not_called()
        self.api["restore_child_focus"].assert_not_called()

        self.api["modifier_keys_down"].return_value = False
        self.api["current_focus_and_menu"].side_effect = [(10, False), (11, False)]
        self.advance(0.1)
        self.api["restore_child_focus"].assert_called_once_with(self.target, 10)
        self.api["current_focus_and_menu"].side_effect = None
        self.advance(main._PASTE_READY_SECONDS - 0.01)
        self.api["send_paste"].assert_not_called()
        self.advance(0.02)
        self.api["send_paste"].assert_called_once()

    def test_waits_again_if_focus_changes_during_the_stable_interval(self) -> None:
        self.app._on_paste_requested("text", "test", "")
        self.api["current_focus_and_menu"].return_value = (12, False)
        self.advance(main._PASTE_READY_SECONDS - 0.01)
        self.api["send_paste"].assert_not_called()
        self.advance(main._PASTE_READY_SECONDS - 0.01)
        self.api["send_paste"].assert_not_called()
        self.advance(0.02)
        self.api["send_paste"].assert_called_once()

    def test_does_not_inject_if_another_window_takes_foreground(self) -> None:
        self.app._on_paste_requested("text", "test", "")
        self.api["foreground_window"].side_effect = [10, 40]
        self.advance(main._PASTE_READY_SECONDS + 0.01)
        self.api["send_paste"].assert_not_called()
        self.app.main_window.hide.assert_not_called()
        self.assertFalse(self.app._paste_pending)

    def test_does_not_inject_if_clipboard_changes(self) -> None:
        self.app._on_paste_requested("text", "test", "")
        self.api["clipboard_sequence"].side_effect = [44, 45]
        self.advance(main._PASTE_READY_SECONDS + 0.01)
        self.api["send_paste"].assert_not_called()
        self.assertFalse(self.app._paste_pending)

    def test_falls_back_after_current_focus_stays_stable_for_300ms(self) -> None:
        self.api["current_focus_and_menu"].return_value = (10, False)
        self.api["focus_is_ready"].return_value = False
        self.app._on_paste_requested("text", "test", "")
        self.advance(0.299)
        self.api["send_paste"].assert_not_called()
        self.advance(0.002)
        self.api["send_paste"].assert_called_once()
        self.api["restore_child_focus"].assert_called_once_with(self.target, 10)
        self.assertIn("focus_fallback=True", self.app._paste_log.call_args.args[0])
        self.assertFalse(self.app._paste_pending)

    def test_timeout_does_not_send_to_an_unrelated_focus(self) -> None:
        self.api["current_focus_and_menu"].return_value = (40, False)
        self.api["focus_belongs_to_window"].return_value = False
        self.app._on_paste_requested("text", "test", "")
        self.advance(main._PASTE_TIMEOUT_SECONDS + 0.01)
        self.api["send_paste"].assert_not_called()
        self.api["restore_child_focus"].assert_not_called()
        self.assertFalse(self.app._paste_pending)

    def test_expired_timer_does_not_send_even_if_focus_is_ready(self) -> None:
        self.app._on_paste_requested("text", "test", "")
        self.advance(2.0)
        self.api["send_paste"].assert_not_called()
        self.assertIn("paste timed out", self.app._paste_log.call_args.args[0])
        self.assertFalse(self.app._paste_pending)

    def test_waits_for_open_clipboard_to_be_released_then_holds_monitor(self) -> None:
        self.api["clipboard_has_open_window"].return_value = True
        self.app._on_paste_requested("text", "test", "")
        self.assertEqual(
            [call[0] for call in self.app.monitor.method_calls[:2]],
            ["pause_reads", "copy_to_clipboard"],
        )
        self.advance(main._PASTE_READY_SECONDS + 0.01)
        self.api["send_paste"].assert_not_called()
        self.app.monitor.resume_reads.assert_not_called()

        self.api["clipboard_has_open_window"].return_value = False
        self.advance(0.025)
        self.api["send_paste"].assert_called_once()
        self.app.monitor.resume_reads.assert_called_once_with(delay_ms=1000)
        self.assertIn("clipboard_busy_seen=True", self.app._paste_log.call_args.args[0])

    def test_copy_failure_releases_monitor(self) -> None:
        self.app.monitor.copy_to_clipboard.return_value = False
        self.app._on_paste_requested("text", "test", "")
        self.app.monitor.pause_reads.assert_called_once()
        self.app.monitor.resume_reads.assert_called_once_with(delay_ms=0)
        self.api["send_paste"].assert_not_called()
        self.assertFalse(self.app._paste_pending)

    def test_open_clipboard_timeout_releases_monitor_without_sending(self) -> None:
        self.api["clipboard_has_open_window"].return_value = True
        self.app._on_paste_requested("text", "test", "")
        self.advance(main._PASTE_READY_SECONDS + 0.01)
        self.advance(main._PASTE_TIMEOUT_SECONDS)
        self.api["send_paste"].assert_not_called()
        self.app.monitor.resume_reads.assert_called_once_with(delay_ms=0)
        self.assertIn("clipboard_busy_seen=True", self.app._paste_log.call_args.args[0])
