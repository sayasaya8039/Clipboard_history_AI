"""クリップボード監視モジュール"""
import ctypes
import hashlib
import sys
import uuid
from datetime import datetime
from math import ceil
from pathlib import Path
from time import monotonic
from typing import Optional

from PyQt6.QtCore import QObject, pyqtSignal, QTimer, QBuffer, QIODevice, Qt
from PyQt6.QtGui import QClipboard, QImage
from PyQt6.QtWidgets import QApplication

from config import IMAGES_DIR
from database import add_history, check_hash_exists
from categorizer import categorize, is_image_file, extract_file_path


class ClipboardMonitor(QObject):
    """クリップボード監視クラス"""

    # 新しい履歴が追加されたときのシグナル
    history_added = pyqtSignal(int)  # 追加された履歴のID

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._clipboard: Optional[QClipboard] = None
        self._last_hash: Optional[str] = None
        self._monitoring = False
        self._reads_paused = False
        self._resume_at = 0.0

        # タイマーベースの監視（クリップボードシグナルが不安定な場合のフォールバック）
        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._check_clipboard)
        self._resume_timer = QTimer(self)
        self._resume_timer.setSingleShot(True)
        self._resume_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._resume_timer.timeout.connect(self._resume_reads)

    def start(self) -> None:
        """監視を開始"""
        if self._monitoring:
            return

        app = QApplication.instance()
        if app is None:
            raise RuntimeError("QApplicationが初期化されていません")

        self._clipboard = app.clipboard()
        self._clipboard.dataChanged.connect(self._on_clipboard_changed)
        self._monitoring = True

        # 初回チェック
        self._check_clipboard()

        if not self._reads_paused:
            self._timer.start()

    def stop(self) -> None:
        """監視を停止"""
        if not self._monitoring:
            return

        self._timer.stop()
        self._resume_timer.stop()
        self._reads_paused = False
        self._resume_at = 0.0

        if self._clipboard:
            try:
                self._clipboard.dataChanged.disconnect(self._on_clipboard_changed)
            except Exception:
                pass

        self._monitoring = False

    def pause_reads(self) -> None:
        """貼り付け前から、クリップボード監視による読み取りを止める。"""
        self._reads_paused = True
        self._resume_timer.stop()
        self._timer.stop()

    def resume_reads(self, delay_ms: int = 0) -> None:
        """貼り付け先が読み終えるまで監視の再開を待てるようにする。"""
        if delay_ms:
            # 続けて貼り付けを試みても、前回送信後の待ち時間を短くしない。
            self._resume_at = max(self._resume_at, monotonic() + delay_ms / 1000)
        self._resume_reads()

    def _resume_reads(self) -> None:
        remaining_ms = ceil((self._resume_at - monotonic()) * 1000)
        if self._monitoring and remaining_ms > 0:
            self._resume_timer.start(remaining_ms)
            return
        self._resume_timer.stop()
        self._reads_paused = False
        self._resume_at = 0.0
        if self._monitoring:
            self._timer.start()
            self._check_clipboard()

    def _on_clipboard_changed(self) -> None:
        """クリップボード変更時のコールバック"""
        self._check_clipboard()

    def _check_clipboard(self) -> None:
        """クリップボードの内容をチェック"""
        if not self._monitoring or self._reads_paused or not self._clipboard:
            return

        mime_data = self._clipboard.mimeData()
        if mime_data is None:
            return

        # 画像チェック
        if mime_data.hasImage():
            image = self._clipboard.image()
            if not image.isNull():
                self._process_image(image)
                return

        # テキストチェック
        if mime_data.hasText():
            text = mime_data.text()
            if text and text.strip():
                self._process_text(text)

    def _get_source_app_name(self) -> Optional[str]:
        """現在のフォアグラウンドアプリ名を取得する。"""
        if sys.platform != "win32":
            return None

        try:
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            if not hwnd:
                return None

            pid = ctypes.c_ulong()
            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not pid.value:
                return None

            process = self._open_process(pid.value)
            if not process:
                return None

            try:
                return self._friendly_app_name(self._process_name_from_handle(process))
            finally:
                ctypes.windll.kernel32.CloseHandle(process)
        except Exception:
            return None

    def _open_process(self, pid: int):
        """プロセスハンドルを開く。"""
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        return ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)

    def _process_name_from_handle(self, handle) -> str:
        """プロセスハンドルから実行ファイル名を取得する。"""
        buffer = ctypes.create_unicode_buffer(260)
        size = ctypes.c_ulong(len(buffer))
        if not ctypes.windll.kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return ""
        return Path(buffer.value).stem

    @staticmethod
    def _friendly_app_name(process_name: str) -> Optional[str]:
        """実行ファイル名を人間向けのアプリ名に変換する。"""
        name = process_name.strip()
        if not name:
            return None

        key = name.replace("_", " ").replace("-", " ").lower()
        aliases = {
            "chrome": "Chrome",
            "msedge": "Edge",
            "microsoft edge": "Edge",
            "edge": "Edge",
            "code": "VS Code",
            "visual studio code": "VS Code",
            "devenv": "Visual Studio",
            "explorer": "Explorer",
            "notepad": "Notepad",
            "notepad++": "Notepad++",
            "powershell": "PowerShell",
            "windows terminal": "Windows Terminal",
            "firefox": "Firefox",
            "outlook": "Outlook",
            "mail": "Mail",
            "teams": "Teams",
            "slack": "Slack",
            "datagrip": "DataGrip",
            "datagrip64": "DataGrip",
            "python": "python",
            "pythonw": "python",
        }
        return aliases.get(key, name)

    def _process_text(self, text: str) -> None:
        """テキストを処理"""
        text = text.strip()
        if not text:
            return

        # ハッシュ計算
        content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()

        # 重複チェック（最後のハッシュと比較）
        if content_hash == self._last_hash:
            return

        # データベースで重複確認
        if check_hash_exists(content_hash):
            self._last_hash = content_hash
            return

        # カテゴリ分類
        category = categorize(text)
        source_app = self._get_source_app_name()

        # 画像ファイルパスの場合は特別処理
        if category == "image" and is_image_file(text):
            # file:///形式からパスを抽出、または直接パスとして使用
            file_path = extract_file_path(text)
            if file_path is None:
                file_path = text

            # ファイルが存在するか確認
            if Path(file_path).exists():
                history_id = add_history(
                    content_type="image",
                    content=text,  # 元のURLも保存
                    image_path=file_path,
                    content_hash=content_hash,
                    category="image",
                    app=source_app,
                )
            else:
                # ファイルが存在しない場合はURLとして保存
                history_id = add_history(
                    content_type="text",
                    content=text,
                    content_hash=content_hash,
                    category="url",
                    app=source_app,
                )
        else:
            # 通常のテキスト保存
            history_id = add_history(
                content_type="text",
                content=text,
                content_hash=content_hash,
                category=category,
                app=source_app,
            )

        if history_id:
            self._last_hash = content_hash
            self.history_added.emit(history_id)

    def _process_image(self, image: QImage) -> None:
        """画像を処理"""
        # 画像データをバイト列に変換してハッシュ計算
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buffer, "PNG")
        image_data = buffer.data().data()
        buffer.close()

        content_hash = hashlib.sha256(image_data).hexdigest()

        # 重複チェック
        if content_hash == self._last_hash:
            return

        if check_hash_exists(content_hash):
            self._last_hash = content_hash
            return

        # 画像をファイルに保存
        filename = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.png"
        image_path = IMAGES_DIR / filename
        image.save(str(image_path), "PNG")

        # データベースに保存
        history_id = add_history(
            content_type="image",
            image_path=str(image_path),
            content_hash=content_hash,
            category="image",
            app=self._get_source_app_name(),
        )

        if history_id:
            self._last_hash = content_hash
            self.history_added.emit(history_id)

    def copy_to_clipboard(self, content_type: str, content: Optional[str] = None, image_path: Optional[str] = None) -> bool:
        """内容をクリップボードにコピー"""
        if not self._clipboard:
            return False

        try:
            if content_type == "text" and content:
                # テキストをコピー
                self._clipboard.setText(content)
                # コピーしたものを履歴に追加しないようにハッシュを更新
                self._last_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
                return True

            elif content_type == "image" and image_path:
                # 画像をコピー
                image = QImage(image_path)
                if not image.isNull():
                    self._clipboard.setImage(image)
                    # ハッシュを更新
                    buffer = QBuffer()
                    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
                    image.save(buffer, "PNG")
                    self._last_hash = hashlib.sha256(buffer.data().data()).hexdigest()
                    buffer.close()
                    return True

        except Exception as e:
            print(f"クリップボードへのコピーに失敗: {e}")

        return False
