import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QDropEvent, QMouseEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from database import add_history, create_snippet, init_database, list_snippets
from ui.main_window import MainWindow
from ui.widgets import SnippetCard


class MainWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self._tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tempdir.cleanup)
        self._db_path = Path(self._tempdir.name) / "main-window-test.db"

        self._db_patch = patch("config.DATABASE_PATH", self._db_path)
        self._db_patch.start()
        self.addCleanup(self._db_patch.stop)

        self._db_patch_2 = patch("database.DATABASE_PATH", self._db_path)
        self._db_patch_2.start()
        self.addCleanup(self._db_patch_2.stop)

        init_database()

    def test_window_starts_on_top_when_setting_enabled(self) -> None:
        from database import set_setting

        set_setting("show_in_dock", "1")
        window = MainWindow()
        self.addCleanup(window.deleteLater)

        self.assertTrue(bool(window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint))

    def test_window_can_toggle_always_on_top_flag(self) -> None:
        from database import set_setting

        set_setting("show_in_dock", "0")
        window = MainWindow()
        self.addCleanup(window.deleteLater)

        self.assertFalse(bool(window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint))

        window.set_always_on_top(True)
        self.assertTrue(bool(window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint))

        window.set_always_on_top(False)
        self.assertFalse(bool(window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint))

    def test_window_reads_persisted_snippets_from_database(self) -> None:
        from database import create_snippet

        create_snippet(
            name="署名",
            content="よろしくお願いします。",
            description="メール用",
            tags=["mail"],
            favorite=True,
            created_at="2026-03-20 10:00:00",
        )

        window = MainWindow()
        self.addCleanup(window.deleteLater)

        snippet_names = [item["name"] for item in window._snippet_items()]
        self.assertIn("署名", snippet_names)

    def _snippet_window(self) -> MainWindow:
        window = MainWindow()
        self.addCleanup(window.deleteLater)
        window._on_tab_changed("snippets")
        return window

    def _snippet_cards(self, window: MainWindow) -> list[SnippetCard]:
        cards = (window._list_layout.itemAt(index).widget() for index in range(window._list_layout.count()))
        return [card for card in cards if isinstance(card, SnippetCard)]

    def test_snippet_buttons_keep_selection_and_block_during_search(self) -> None:
        regular = create_snippet("plain", "other")
        second = create_snippet("match first", "body", favorite=True)
        first = create_snippet("another", "body", favorite=True)
        window = self._snippet_window()
        up = window._snippet_detail._move_up_button
        down = window._snippet_detail._move_down_button
        self.assertFalse(up.isEnabled())
        self.assertTrue(down.isEnabled())

        window._on_search_changed("match")
        self.assertFalse(down.isEnabled())
        self.assertFalse(window._snippet_reorder_hint.isHidden())
        self.assertTrue(all(not card.acceptDrops() for card in self._snippet_cards(window)))
        window._snippet_detail.move_requested.emit(1)
        self.assertEqual([row["id"] for row in list_snippets()], [first, second, regular])
        window._search_timer.stop()
        window._refresh_visible_content()
        window._on_search_changed("  ")
        self.assertFalse(down.isEnabled())
        window._search_timer.stop()
        window._refresh_visible_content()

        self.assertFalse(down.isEnabled())
        self.assertEqual(window._selected_snippet_id, f"db-snippet-{second}")
        self.assertTrue(up.isEnabled())
        up.click()
        self.assertEqual([row["id"] for row in list_snippets()], [second, first, regular])
        self.assertEqual(window._selected_snippet_id, f"db-snippet-{second}")
        self.assertFalse(up.isEnabled())
        self.assertTrue(down.isEnabled())
        down.click()
        self.assertEqual([row["id"] for row in list_snippets()], [first, second, regular])
        self.assertEqual(window._selected_snippet_id, f"db-snippet-{second}")
        window._snippet_detail.favorite_requested.emit()
        self.assertEqual([row["id"] for row in list_snippets()], [first, second, regular])
        self.assertEqual(window._selected_snippet_id, f"db-snippet-{second}")

    def test_snippet_drag_waits_until_drag_finishes_and_selects_source(self) -> None:
        regular = create_snippet("plain", "other")
        bottom = create_snippet("bottom", "body", favorite=True)
        middle = create_snippet("middle", "body", favorite=True)
        top = create_snippet("top", "body", favorite=True)
        window = self._snippet_window()
        target, source, _, other_group = self._snippet_cards(window)
        point = QPoint(5, 5)

        class InternalDrop(QDropEvent):
            def __init__(self, mime, y):
                super().__init__(
                    QPointF(5, y), Qt.DropAction.MoveAction, mime,
                    Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                )

            def source(self):
                return source

        mime = None

        def capture_mime(data):
            nonlocal mime
            mime = data

        def run_drag(action):
            self.assertTrue(window._snippet_drag_active)
            self.assertFalse(mime.hasText())
            window.refresh_snippets()
            self.assertIs(self._snippet_cards(window)[1], source)
            invalid = InternalDrop(mime, 1)
            other_group.dropEvent(invalid)
            self.assertFalse(invalid.isAccepted())
            drop = InternalDrop(mime, 1)
            target.dropEvent(drop)
            self.assertTrue(drop.isAccepted())
            self.assertEqual([row["id"] for row in list_snippets()], [top, middle, bottom, regular])
            return action

        QTest.mousePress(source, Qt.MouseButton.LeftButton, pos=point)
        self.assertEqual(window._selected_snippet_id, f"db-snippet-{top}")
        self.assertIs(self._snippet_cards(window)[1], source)
        move = QMouseEvent(
            QMouseEvent.Type.MouseMove, QPointF(50, 5), QPointF(50, 5),
            Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
        )
        with patch("ui.widgets.QDrag") as drag:
            drag.return_value.setMimeData.side_effect = capture_mime
            drag.return_value.exec.side_effect = run_drag
            source.mouseMoveEvent(move)
        self.assertEqual([row["id"] for row in list_snippets()], [middle, top, bottom, regular])
        self.assertEqual(window._selected_snippet_id, f"db-snippet-{middle}")
        self.assertEqual(window._snippet_detail._name_label.text(), "middle")
        other_group = self._snippet_cards(window)[-1]
        QTest.mouseClick(other_group, Qt.MouseButton.LeftButton, pos=point)
        self.assertEqual(window._selected_snippet_id, f"db-snippet-{regular}")

    def test_history_keeps_time_order_and_selection_across_snippet_tab(self) -> None:
        newest = add_history("text", "new-hash", "text", content="newest", created_at="2026-12-02")
        older = add_history("text", "old-hash", "text", content="older", created_at="2026-12-01")
        create_snippet("single", "body", favorite=True)
        window = MainWindow()
        self.addCleanup(window.deleteLater)
        order = [f"db-history-{newest}", f"db-history-{older}"]
        self.assertEqual([item["id"] for item in window._history_items()], order)
        window._on_card_clicked(order[1])
        window._on_tab_changed("snippets")
        self.assertFalse(window._snippet_detail._move_up_button.isEnabled())
        self.assertFalse(window._snippet_detail._move_down_button.isEnabled())
        window._on_tab_changed("history")
        self.assertEqual(window._selected_history_id, order[1])
        window._toggle_selected_history_pin()
        self.assertEqual([item["id"] for item in window._history_items()], order)
        self.assertTrue(window._history_items()[1]["is_favorite"])


if __name__ == "__main__":
    unittest.main()
