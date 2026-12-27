import os
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from clipboard_monitor import ClipboardMonitor


class ClipboardReadPauseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.monitor = ClipboardMonitor()
        self.monitor._clipboard = Mock()
        self.monitor._clipboard.mimeData.return_value = None
        self.monitor._monitoring = True
        self.monitor._timer.start()
        self.addCleanup(self.monitor.stop)

    def test_pause_suppresses_timer_and_data_changed_reads(self) -> None:
        self.monitor.pause_reads()
        self.assertFalse(self.monitor._timer.isActive())
        self.monitor._check_clipboard()
        self.monitor._on_clipboard_changed()
        self.monitor._clipboard.mimeData.assert_not_called()

        self.monitor.resume_reads()
        self.assertTrue(self.monitor._timer.isActive())
        self.monitor._clipboard.mimeData.assert_called_once()

    def test_an_aborted_followup_keeps_the_previous_post_paste_deadline(self) -> None:
        with patch("clipboard_monitor.monotonic", return_value=10.0) as clock:
            self.monitor.pause_reads()
            self.monitor.resume_reads(delay_ms=1000)
            self.assertTrue(self.monitor._resume_timer.isActive())
            clock.return_value = 10.25
            self.monitor.pause_reads()
            self.assertFalse(self.monitor._resume_timer.isActive())
            self.monitor.resume_reads()
            self.assertTrue(self.monitor._resume_timer.isActive())
            self.monitor._check_clipboard()
            self.monitor._on_clipboard_changed()
            self.monitor._clipboard.mimeData.assert_not_called()

            clock.return_value = 11.0
            self.monitor._resume_reads()
            self.assertTrue(self.monitor._timer.isActive())
            self.monitor._clipboard.mimeData.assert_called_once()

    def test_stop_cancels_delayed_resume(self) -> None:
        self.monitor.pause_reads()
        self.monitor.resume_reads(delay_ms=1000)
        self.monitor.stop()
        self.assertFalse(self.monitor._resume_timer.isActive())
        self.monitor._resume_reads()
        self.monitor._on_clipboard_changed()
        self.assertFalse(self.monitor._timer.isActive())
        self.monitor._clipboard.mimeData.assert_not_called()
