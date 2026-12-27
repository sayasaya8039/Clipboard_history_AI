"""
クリップボード履歴アプリ

コピーした内容を自動でカテゴリ分けして保存するアプリケーション
"""
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from PyQt6.QtCore import QTimer
from PyQt6.QtGui import QFont, QIcon
from PyQt6.QtWidgets import QApplication

# アプリケーションディレクトリをパスに追加
sys.path.insert(0, str(Path(__file__).parent))

from datetime import datetime

from config import APP_NAME, RESOURCES_DIR, STORAGE_DIR
from database import init_database, get_setting
from clipboard_monitor import ClipboardMonitor
from foreground_tracker import (
    ForegroundTracker,
    PasteTarget,
    activate_window,
    clipboard_has_open_window,
    clipboard_sequence,
    current_focus_and_menu,
    focus_belongs_to_window,
    focus_is_ready,
    foreground_window,
    modifier_keys_down,
    restore_child_focus,
    send_paste,
    target_is_foreground,
    target_is_valid,
    window_class,
    window_title,
)
from startup import is_startup_launch, set_launch_at_startup_enabled
from ui.styles import get_stylesheet, is_dark_mode
from ui.tray_icon import TrayIcon
from ui.main_window import MainWindow
from ui.settings_dialog import SettingsDialog


_PASTE_RETRY_MS = 25
_PASTE_TIMEOUT_SECONDS = 2.0
_PASTE_READY_SECONDS = 0.2
_PASTE_FALLBACK_SECONDS = 0.3
_PASTE_MONITOR_RESUME_MS = 1000


@dataclass
class _PasteReadiness:
    target_seen: bool = False
    restore_attempted: bool = False
    clipboard_busy_seen: bool = False
    focus_state: tuple[int, int] | None = None
    stable_since: float = 0.0

    def observe(self, foreground: int, focus: int) -> float:
        now = time.monotonic()
        state = (foreground, focus)
        if self.focus_state != state:
            self.focus_state = state
            self.stable_since = now
        return now - self.stable_since


class Application:
    """アプリケーションクラス"""

    def __init__(self):
        self._started_from_startup = is_startup_launch(sys.argv[1:])
        self._paste_pending = False

        # QApplication作成
        self.app = QApplication(sys.argv)
        self.app.setApplicationName(APP_NAME)
        self.app.setStyle("Fusion")
        self.app.setFont(QFont("Segoe UI", 9))
        self.app.setWindowIcon(QIcon(str(RESOURCES_DIR / "icon.ico")))
        self.app.setQuitOnLastWindowClosed(False)  # ウィンドウを閉じても終了しない

        # データベース初期化
        init_database()
        self._sync_launch_at_startup_setting()

        # テーマ適用
        self._apply_theme()

        # コンポーネント初期化
        self._init_components()

        # シグナル接続
        self._connect_signals()

    def _init_components(self) -> None:
        """コンポーネントを初期化"""
        # 前面ウィンドウ追跡（貼り付け時にフォーカス復元するため）
        self.foreground_tracker = ForegroundTracker()

        # クリップボード監視
        self.monitor = ClipboardMonitor()

        # メインウィンドウ
        self.main_window = MainWindow()

        # 設定ダイアログ（メインウィンドウを親に設定）
        self.settings_dialog = SettingsDialog(self.main_window)

        # システムトレイ
        self.tray_icon = TrayIcon()

    def _connect_signals(self) -> None:
        """シグナルを接続"""
        # トレイアイコン
        self.tray_icon.show_window_requested.connect(self._show_main_window)
        self.tray_icon.settings_requested.connect(self._show_settings)
        self.tray_icon.quit_requested.connect(self._quit)

        # メインウィンドウ
        self.main_window.copy_requested.connect(self._on_copy_requested)
        self.main_window.paste_requested.connect(self._on_paste_requested)
        self.main_window.settings_requested.connect(self._show_settings)
        self.main_window.close_requested.connect(self._quit)
        self.main_window.minimize_requested.connect(self._minimize_to_tray)

        # クリップボード監視
        self.monitor.history_added.connect(self._on_history_added)

        # 設定ダイアログ
        self.settings_dialog.settings_changed.connect(self._on_settings_changed)

    def _apply_theme(self) -> None:
        """テーマを適用"""
        theme_setting = get_setting("theme", "dark")

        if theme_setting == "system":
            dark = is_dark_mode()
        elif theme_setting == "dark":
            dark = True
        else:
            dark = False

        self.app.setStyleSheet(get_stylesheet(dark))

    def _show_main_window(self) -> None:
        """メインウィンドウを表示"""
        self.main_window.show()
        self.main_window.raise_()
        self.main_window.activateWindow()

    def _sync_launch_at_startup_setting(self) -> None:
        """保存済みの自動起動設定を OS に反映する。"""
        if get_setting("launch_at_startup_migrated", "0") != "1":
            return

        try:
            set_launch_at_startup_enabled(get_setting("launch_at_startup", "0") == "1")
        except OSError as exc:
            print(f"自動起動の同期に失敗: {exc}")

    def _show_settings(self) -> None:
        """設定ダイアログを表示"""
        self.settings_dialog.exec()

    def _minimize_to_tray(self) -> None:
        """メインウィンドウをシステムトレイに格納する。"""
        self.main_window.hide()

    def _on_copy_requested(self, content_type: str, content: str, image_path: str) -> None:
        """コピーリクエスト時"""
        if not self._paste_pending:
            self.monitor.copy_to_clipboard(content_type, content, image_path)

    def _on_paste_requested(self, content_type: str, content: str, image_path: str) -> None:
        """貼り付け先を前面に戻し、入力の確認後に Ctrl+V を送る。"""
        if sys.platform != "win32" or self._paste_pending:
            return
        target = self.foreground_tracker.last_target
        if target is None or not target_is_valid(target):
            self._paste_log("paste skipped: no valid target")
            return
        self._paste_log(
            f"paste_request content_type={content_type} target_hwnd=0x{target.hwnd:x} "
            f"class={window_class(target.hwnd)!r} title={window_title(target.hwnd)!r} "
            f"remembered_focus_class={window_class(target.focus_hwnd)!r}"
        )

        self._paste_pending = True
        self.monitor.pause_reads()
        if not self.monitor.copy_to_clipboard(content_type, content, image_path):
            self._finish_paste("clipboard copy failed")
            return

        sequence = clipboard_sequence()
        deadline = time.monotonic() + _PASTE_TIMEOUT_SECONDS
        activated = activate_window(target)
        self._paste_log(f"activation_requested accepted={activated}")
        self._wait_for_paste_target(target, sequence, deadline, _PasteReadiness())

    def _wait_for_paste_target(
        self, target: PasteTarget, sequence: int, deadline: float, readiness: _PasteReadiness
    ) -> None:
        if time.monotonic() >= deadline:
            focus = readiness.focus_state[1] if readiness.focus_state else 0
            self._finish_paste(
                f"paste timed out focus_class={window_class(focus)!r} "
                f"clipboard_busy_seen={readiness.clipboard_busy_seen}"
            )
            return
        if not target_is_valid(target):
            self._finish_paste("target no longer valid")
            return
        if sequence and clipboard_sequence() != sequence:
            self._finish_paste("clipboard changed before paste")
            return
        foreground = foreground_window()
        if not target_is_foreground(target, foreground):
            if readiness.target_seen or (foreground and foreground != int(self.main_window.winId())):
                self._finish_paste("foreground changed before paste")
                return
        else:
            readiness.target_seen = True
            if self._send_when_focus_stable(target, foreground, sequence, readiness):
                return

        QTimer.singleShot(
            _PASTE_RETRY_MS, lambda: self._wait_for_paste_target(target, sequence, deadline, readiness)
        )

    def _send_when_focus_stable(
        self, target: PasteTarget, foreground: int, sequence: int, readiness: _PasteReadiness
    ) -> bool:
        focus, menu_active = current_focus_and_menu(foreground)
        if menu_active or modifier_keys_down():
            readiness.focus_state = None
            return False

        # 元の入力欄が有効で、復帰時のフォーカスが親に残った場合だけ試す。
        if (
            not readiness.restore_attempted and target.focus_hwnd
            and focus in (0, foreground) and foreground == target.hwnd
        ):
            readiness.restore_attempted = True
            restore_child_focus(target, foreground)
            focus, menu_active = current_focus_and_menu(foreground)

        if menu_active or modifier_keys_down() or not focus_belongs_to_window(foreground, focus):
            readiness.focus_state = None
            return False

        fallback = not focus_is_ready(target, foreground, focus)
        stable = readiness.observe(foreground, focus)
        wait_seconds = _PASTE_FALLBACK_SECONDS if fallback else _PASTE_READY_SECONDS
        if stable < wait_seconds:
            return False

        if foreground_window() != foreground:
            self._finish_paste("foreground changed before SendInput")
            return True
        if sequence and clipboard_sequence() != sequence:
            self._finish_paste("clipboard changed before SendInput")
            return True
        if current_focus_and_menu(foreground) != (focus, False) or modifier_keys_down():
            readiness.focus_state = None
            return False

        if clipboard_has_open_window():
            readiness.clipboard_busy_seen = True
            return False

        sent = send_paste()
        self._finish_paste(
            f"send_input={sent}/4 foreground_class={window_class(foreground)!r} "
            f"focus_class={window_class(focus)!r} focus_fallback={fallback} stable_ms={round(stable * 1000)} "
            f"clipboard_busy_seen={readiness.clipboard_busy_seen}",
            resume_delay_ms=_PASTE_MONITOR_RESUME_MS,
        )
        if sent == 4:
            self.main_window.hide()
        return True

    def _finish_paste(self, result: str, *, resume_delay_ms: int = 0) -> None:
        self._paste_pending = False
        self.monitor.resume_reads(delay_ms=resume_delay_ms)
        self._paste_log(result)

    def _paste_log(self, message: str) -> None:
        """貼り付け関連のデバッグログを書き出す。"""
        try:
            STORAGE_DIR.mkdir(parents=True, exist_ok=True)
            log_path = STORAGE_DIR / "paste.log"
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
        except Exception:
            pass

    def _on_history_added(self, history_id: int) -> None:
        """履歴追加時"""
        # メインウィンドウが表示されている場合は更新
        if self.main_window.isVisible():
            self.main_window.refresh_history()

    def _on_settings_changed(self) -> None:
        """設定変更時"""
        self._apply_theme()
        self.main_window.set_always_on_top(get_setting("show_in_dock", "1") == "1")
        self.main_window.refresh_history()
        self.main_window.refresh_snippets()

    def _quit(self) -> None:
        """アプリケーションを終了"""
        self.monitor.stop()
        if hasattr(self, "foreground_tracker"):
            self.foreground_tracker.stop()
        self.main_window.hide()
        self.tray_icon.hide()
        self.app.quit()

    def run(self) -> int:
        """アプリケーションを実行"""
        # クリップボード監視開始
        self.monitor.start()

        # トレイアイコン表示
        self.tray_icon.show()
        if not self._started_from_startup:
            self.tray_icon.show_message(
                APP_NAME,
                "クリップボード監視を開始しました",
            )

        if not self._started_from_startup:
            self._show_main_window()

        return self.app.exec()


def main():
    """エントリーポイント"""
    app = Application()
    sys.exit(app.run())


if __name__ == "__main__":
    main()
