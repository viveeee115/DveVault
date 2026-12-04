import ctypes
from ctypes import wintypes
import gc
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import OrderedDict
from datetime import datetime
from urllib.parse import urlparse

try:
    import winreg
except ImportError:
    winreg = None

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QAbstractNativeEventFilter,
    QBuffer,
    QByteArray,
    QIODevice,
    QParallelAnimationGroup,
    QPoint,
    QPropertyAnimation,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QCursor,
    QFont,
    QFontMetrics,
    QIcon,
    QImage,
    QMovie,
    QPainter,
    QPainterPath,
    QPixmap,
    QRegion,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSystemTrayIcon,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

# ==============================================================================
# Константы приложения и Windows API
# ==============================================================================
APP_NAME = "DveVault"
APP_VERSION = "2.0.0"

WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
VK_V = 0x56
HOTKEY_ID = 101

VK_CONTROL = 0x11
KEYEVENTF_KEYUP = 0x0002

MAX_TEXT_BYTES = 512 * 1024       # 512 КБ лимит на одну текстовую запись
MAX_IMAGE_BYTES = 15 * 1024 * 1024  # 15 МБ лимит на картинку из буфера
PAGE_SIZE = 25                    # Ленивая подгрузка карточек для плавности
MAX_UNPINNED_ITEMS = 200          # Максимум незакреплённых записей в базе


def resource_path(relative_path: str) -> str:
    """Возвращает путь к ресурсу (работает и в Python, и внутри PyInstaller .exe)."""
    base_path = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base_path, relative_path)


def app_data_path(filename: str) -> str:
    """Путь для хранения локальной базы данных рядом с исполняемым файлом."""
    if getattr(sys, "frozen", False):
        base_dir = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_dir, filename)


# ==============================================================================
# Нативный эффект матового стекла (macOS Glassmorphism на Windows 10 / 11)
# ==============================================================================
class ACCENT_POLICY(ctypes.Structure):
    _fields_ = [
        ("AccentState", ctypes.c_uint),
        ("AccentFlags", ctypes.c_uint),
        ("GradientColor", ctypes.c_uint),
        ("AnimationId", ctypes.c_uint),
    ]


class WINDOWCOMPOSITIONATTRIBDATA(ctypes.Structure):
    _fields_ = [
        ("Attribute", ctypes.c_int),
        ("Data", ctypes.POINTER(ACCENT_POLICY)),
        ("SizeOfData", ctypes.c_size_t),
    ]


def apply_macos_glass_effect(hwnd: int):
    """Включает нативное размытие фона окна (BlurBehind / Acrylic) на Windows."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        build = sys.getwindowsversion().build
        dwmapi = ctypes.windll.dwmapi

        # Закругление углов на Windows 11 (DWMWA_WINDOW_CORNER_PREFERENCE = 33, DWMWCP_ROUND = 2)
        if build >= 22000:
            corner_pref = ctypes.c_int(2)
            dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd),
                ctypes.c_uint(33),
                ctypes.byref(corner_pref),
                ctypes.sizeof(corner_pref),
            )

        # Классический BlurBehind (AccentState = 3) работает плавно без лагов при движении окна
        user32 = ctypes.windll.user32
        accent = ACCENT_POLICY()
        accent.AccentState = 3  # ACCENT_ENABLE_BLURBEHIND
        accent.AccentFlags = 2
        accent.GradientColor = 0xCC22242A  # Тёмно-серый полупрозрачный оттенок

        data = WINDOWCOMPOSITIONATTRIBDATA()
        data.Attribute = 19  # WCA_ACCENT_POLICY
        data.Data = ctypes.pointer(accent)
        data.SizeOfData = ctypes.sizeof(accent)

        user32.SetWindowCompositionAttribute(wintypes.HWND(hwnd), ctypes.byref(data))
    except Exception:
        # Фолбэк: полупрозрачный CSS-фон всё равно обеспечит вид матового стекла
        pass


# ==============================================================================
# Управление автозапуском в реестре Windows
# ==============================================================================
class AutostartManager:
    RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

    @classmethod
    def is_enabled(cls) -> bool:
        if winreg is None:
            return False
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, cls.RUN_KEY, 0, winreg.KEY_READ) as key:
                val, _ = winreg.QueryValueEx(key, APP_NAME)
                return bool(val)
        except OSError:
            return False

    @classmethod
    def set_enabled(cls, enable: bool) -> bool:
        if winreg is None:
            return False
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, cls.RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                if enable:
                    if getattr(sys, "frozen", False):
                        cmd = f'"{os.path.abspath(sys.executable)}"'
                    else:
                        py_exe = sys.executable.replace("python.exe", "pythonw.exe")
                        if not os.path.exists(py_exe):
                            py_exe = sys.executable
                        script = os.path.abspath(__file__)
                        cmd = f'"{py_exe}" "{script}"'
                    winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, cmd)
                else:
                    try:
                        winreg.DeleteValue(key, APP_NAME)
                    except FileNotFoundError:
                        pass
            return True
        except OSError:
            return False


# ==============================================================================
# Умный классификатор содержимого (Код / Ссылки / Обычные сообщения)
# ==============================================================================
class SmartClassifier:
    URL_RE = re.compile(r"^(https?://|www\.)\S+$", re.IGNORECASE)
    EMAIL_RE = re.compile(r"^[\w.+-]+@[\w-]+\.[\w.-]+$")
    PHONE_RE = re.compile(r"^\+?[\d\s\-()]{7,20}$")

    PY_RE = re.compile(
        r"(^\s*(def|class|from\s+\S+\s+import|import\s+\S+|elif\s+|except\b|async\s+def)\b|self\.|__init__|print\()",
        re.MULTILINE,
    )
    JS_RE = re.compile(
        r"(\b(const|let|var|function|export\s+default|import\s+.*from|console\.log|document\.|window\.)\b|=>|===|!==)",
        re.MULTILINE,
    )
    SQL_RE = re.compile(
        r"^\s*(SELECT\b.*\bFROM|INSERT\s+INTO|UPDATE\b.*\bSET|DELETE\s+FROM|CREATE\s+TABLE|ALTER\s+TABLE|DROP\s+TABLE)\b",
        re.IGNORECASE | re.MULTILINE,
    )
    HTML_RE = re.compile(r"^\s*<(!DOCTYPE|html|div|span|script|style|head|body|p|a|svg|template|View)\b", re.IGNORECASE)
    CLI_RE = re.compile(
        r"^\s*(\$\s+|>\s+|(git|pip|pip3|npm|npx|yarn|pnpm|docker|kubectl|python|python3|node|cargo|go|sudo|cd|ls|mkdir|rm|curl|wget|ffmpeg|pyinstaller)\s+)",
        re.MULTILINE,
    )
    CPP_CS_RE = re.compile(
        r"(#include\s*<|using\s+namespace|public\s+(static\s+)?(void|int|string|class)|std::|fn\s+\w+\(|func\s+\w+\()",
        re.MULTILINE,
    )
    CSS_RE = re.compile(r"([.#]?[\w-]+\s*\{[^}]*:\s*[^}]+\}|@media\s*\()", re.DOTALL)

    @classmethod
    def classify_text(cls, text: str) -> tuple[str, str]:
        """
        Возвращает (category, sub_tag):
        - ('link', 'github.com')
        - ('code', 'Python' | 'JS/TS' | 'JSON' | 'SQL' | 'HTML/XML' | 'Shell' | 'C/C#/Go' | 'CSS' | 'Код')
        - ('text', 'Email' | 'Контакт' | 'Сообщение')
        """
        stripped = text.strip()
        if not stripped:
            return "text", "Сообщение"

        # 1. Проверка на ссылку (одна или несколько ссылок подряд)
        lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
        if len(lines) <= 3 and all(cls.URL_RE.match(ln) for ln in lines):
            first_url = lines[0]
            if not first_url.lower().startswith(("http://", "https://")):
                first_url = "https://" + first_url
            domain = urlparse(first_url).netloc.replace("www.", "") or "Ссылка"
            return "link", domain[:26]

        # 2. Проверка на JSON
        if (stripped.startswith("{") and stripped.endswith("}")) or (
            stripped.startswith("[") and stripped.endswith("]")
        ):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, (dict, list)):
                    return "code", "JSON"
            except Exception:
                pass

        # 3. Явные сигнатуры языков программирования и терминала
        if cls.SQL_RE.search(stripped):
            return "code", "SQL"
        if cls.HTML_RE.search(stripped):
            return "code", "HTML/XML"
        if cls.PY_RE.search(stripped):
            return "code", "Python"
        if cls.JS_RE.search(stripped):
            return "code", "JS/TS"
        if cls.CPP_CS_RE.search(stripped):
            return "code", "C/C#/Go"
        if cls.CLI_RE.match(stripped):
            return "code", "Shell"
        if cls.CSS_RE.search(stripped) and "{" in stripped and ":" in stripped:
            return "code", "CSS"

        # 4. Эвристика плотности синтаксиса кода (скобки, отступы, точки с запятой, операторы)
        score = 0
        if len(lines) >= 2:
            indented_lines = sum(1 for ln in stripped.splitlines() if ln.startswith(("    ", "\t")))
            if indented_lines >= 2:
                score += 2
        if "{" in stripped and "}" in stripped:
            score += 2
        if re.search(r";\s*$", stripped, re.MULTILINE):
            score += 2
        if re.search(r"(\w+\.\w+\(.*\)|\[\w+\]\s*=|==|!=|<=|>=|&&|\|\||->|::)", stripped):
            score += 2
        if re.search(r"^\s*(//|#|/\*|\*)\s+\S+", stripped, re.MULTILINE):
            score += 1

        if score >= 3:
            return "code", "Код"

        # 5. Обычные сообщения и бытовые форматы
        if len(lines) == 1:
            if cls.EMAIL_RE.match(stripped):
                return "text", "Email"
            if cls.PHONE_RE.match(stripped):
                return "text", "Контакт"

        return "text", "Сообщение"


# ==============================================================================
# Локальная база данных SQLite (WAL режим + миграция схемы + индексы)
# ==============================================================================
class VaultDatabase:
    def __init__(self, db_path: str):
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self._configure_pragmas()
        self._init_tables()

    def _configure_pragmas(self):
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self.conn.execute("PRAGMA temp_store=MEMORY;")
        self.conn.execute("PRAGMA cache_size=-4000;")

    def _init_tables(self):
        with self.conn:
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS clips (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_type TEXT NOT NULL,          -- 'text' или 'image'
                    category TEXT NOT NULL DEFAULT 'text', -- 'code', 'text', 'link', 'image'
                    sub_tag TEXT DEFAULT 'Сообщение',
                    content TEXT,
                    image_data BLOB,
                    content_hash TEXT UNIQUE,
                    pinned INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL
                )
                """
            )
            # Безопасная миграция со старой версии БД (если пользователь обновляется с v1)
            cols = {
                row["name"]
                for row in self.conn.execute("PRAGMA table_info(clips)").fetchall()
            }
            needs_backfill = False
            if "category" not in cols:
                self.conn.execute("ALTER TABLE clips ADD COLUMN category TEXT NOT NULL DEFAULT 'text'")
                needs_backfill = True
            if "sub_tag" not in cols:
                self.conn.execute("ALTER TABLE clips ADD COLUMN sub_tag TEXT DEFAULT 'Сообщение'")
                needs_backfill = True
            if needs_backfill:
                old_rows = self.conn.execute("SELECT id, item_type, content FROM clips").fetchall()
                for r in old_rows:
                    if r["item_type"] == "image":
                        cat, tag = "image", "Картинка"
                    else:
                        cat, tag = SmartClassifier.classify_text(r["content"] or "")
                    self.conn.execute(
                        "UPDATE clips SET category = ?, sub_tag = ? WHERE id = ?",
                        (cat, tag, r["id"]),
                    )

            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_clips_pin_id ON clips(pinned DESC, id DESC)"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_clips_cat_pin_id ON clips(category, pinned DESC, id DESC)"
            )

    def add_text(self, text: str) -> bool:
        if not text or not text.strip():
            return False
        if len(text.encode("utf-8", errors="ignore")) > MAX_TEXT_BYTES:
            return False

        h = hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()
        now = datetime.now().strftime("%d.%m %H:%M")
        category, sub_tag = SmartClassifier.classify_text(text)

        with self.conn:
            cur = self.conn.execute(
                "SELECT id FROM clips WHERE content_hash = ?", (h,)
            )
            row = cur.fetchone()
            if row:
                # Поднимаем дубликат наверх без дублирования в базе
                next_id = self.conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM clips").fetchone()[0]
                self.conn.execute(
                    "UPDATE clips SET created_at = ?, id = ? WHERE id = ?",
                    (now, next_id, row["id"]),
                )
            else:
                self.conn.execute(
                    """
                    INSERT INTO clips (item_type, category, sub_tag, content, content_hash, pinned, created_at)
                    VALUES ('text', ?, ?, ?, ?, 0, ?)
                    """,
                    (category, sub_tag, text, h, now),
                )
            self._cleanup()
        return True

    def add_image(self, image: QImage) -> bool:
        if image.isNull():
            return False

        # Оптимизация памяти: ограничиваем сверхбольшие скриншоты до 1600px по длинной стороне
        proc_img = image
        if proc_img.width() > 1600 or proc_img.height() > 1600:
            proc_img = proc_img.scaled(
                1600, 1600, Qt.KeepAspectRatio, Qt.SmoothTransformation
            )

        byte_array = QByteArray()
        buffer = QBuffer(byte_array)
        buffer.open(QIODevice.WriteOnly)
        proc_img.save(buffer, "PNG", quality=85)
        raw_bytes = bytes(byte_array.data())

        if len(raw_bytes) > MAX_IMAGE_BYTES:
            return False

        h = hashlib.sha256(raw_bytes).hexdigest()
        now = datetime.now().strftime("%d.%m %H:%M")
        label = f"Скриншот ({image.width()}×{image.height()})"
        sub_tag = f"{image.width()}×{image.height()}"

        with self.conn:
            cur = self.conn.execute("SELECT id FROM clips WHERE content_hash = ?", (h,))
            if cur.fetchone():
                return False
            self.conn.execute(
                """
                INSERT INTO clips (item_type, category, sub_tag, content, image_data, content_hash, pinned, created_at)
                VALUES ('image', 'image', ?, ?, ?, ?, 0, ?)
                """,
                (sub_tag, label, raw_bytes, h, now),
            )
            self._cleanup()
        return True

    def _cleanup(self, max_unpinned: int = MAX_UNPINNED_ITEMS):
        self.conn.execute(
            """
            DELETE FROM clips
            WHERE pinned = 0 AND id NOT IN (
                SELECT id FROM clips WHERE pinned = 0 ORDER BY id DESC LIMIT ?
            )
            """,
            (max_unpinned,),
        )

    def search(self, query: str = "", filter_mode: str = "all", limit: int = PAGE_SIZE):
        sql = "SELECT * FROM clips WHERE 1=1"
        params = []

        if filter_mode == "pinned":
            sql += " AND pinned = 1"
        elif filter_mode in ("code", "text", "link", "image"):
            sql += " AND category = ?"
            params.append(filter_mode)

        if query.strip():
            q = f"%{query.strip()}%"
            sql += " AND (content LIKE ? OR sub_tag LIKE ?)"
            params.extend([q, q])

        count_sql = sql.replace("SELECT *", "SELECT COUNT(*)", 1)
        total_count = self.conn.execute(count_sql, params).fetchone()[0]

        sql += " ORDER BY pinned DESC, id DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(sql, params).fetchall()
        return rows, total_count

    def toggle_pin(self, clip_id: int):
        with self.conn:
            self.conn.execute(
                "UPDATE clips SET pinned = CASE WHEN pinned = 1 THEN 0 ELSE 1 END WHERE id = ?",
                (clip_id,),
            )

    def set_category(self, clip_id: int, category: str, sub_tag: str):
        with self.conn:
            self.conn.execute(
                "UPDATE clips SET category = ?, sub_tag = ? WHERE id = ?",
                (category, sub_tag, clip_id),
            )

    def delete_clip(self, clip_id: int):
        with self.conn:
            self.conn.execute("DELETE FROM clips WHERE id = ?", (clip_id,))

    def clear_unpinned(self):
        with self.conn:
            self.conn.execute("DELETE FROM clips WHERE pinned = 0")


# ==============================================================================
# Глобальный перехватчик горячей клавиши Alt + V
# ==============================================================================
class HotkeyFilter(QAbstractNativeEventFilter):
    def __init__(self, callback):
        super().__init__()
        self.callback = callback

    def nativeEventFilter(self, event_type, message):
        if event_type == b"windows_generic_MSG":
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                self.callback()
                return True, 0
        return False, 0


# ==============================================================================
# Анимированная заставка при входе (плавное появление/затухание + GIF)
# ==============================================================================
class SplashWindow(QWidget):
    finished = Signal()

    def __init__(self, gif_path: str, duration_ms: int = 2898):
        super().__init__()
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self.label = QLabel()
        self.label.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.label)

        w, h = 480, 270
        if os.path.exists(gif_path):
            self.movie = QMovie(gif_path)
            self.movie.setScaledSize(QSize(w, h))
            self.label.setMovie(self.movie)
            self.movie.start()
            self.resize(w, h)
        else:
            self.label.setText("DveVault")
            self.label.setStyleSheet(
                "background: rgba(34, 36, 42, 235); color: #f8fafc; font-size: 28px; "
                "font-weight: 700; border-radius: 22px; padding: 36px 72px; "
                "border: 1px solid rgba(255, 255, 255, 45);"
            )
            self.resize(340, 130)

        path = QPainterPath()
        path.addRoundedRect(QRectF(0, 0, self.width(), self.height()), 22, 22)
        self.setMask(QRegion(path.toFillPolygon().toPolygon()))

        screen = QApplication.primaryScreen().availableGeometry()
        self.move(
            screen.center().x() - self.width() // 2,
            screen.center().y() - self.height() // 2,
        )

        # Плавное macOS-затухание в конце заставки
        self.fade_anim = QPropertyAnimation(self, b"windowOpacity", self)
        self.fade_anim.setDuration(260)
        self.fade_anim.setStartValue(1.0)
        self.fade_anim.setEndValue(0.0)
        self.fade_anim.setEasingCurve(QEasingCurve.OutCubic)
        self.fade_anim.finished.connect(self._on_fade_done)

        QTimer.singleShot(max(600, duration_ms - 260), self.fade_anim.start)

    def _on_fade_done(self):
        if hasattr(self, "movie"):
            self.movie.stop()
        self.close()
        self.finished.emit()


# ==============================================================================
# Карточка элемента буфера (с поддержкой сворачивания/разворачивания длинного текста)
# ==============================================================================
class ClipCard(QFrame):
    paste_requested = Signal(dict, bool)       # (data, plain_text)
    copy_only_requested = Signal(dict)         # (data)
    pin_requested = Signal(int)                # (clip_id)
    delete_requested = Signal(int)             # (clip_id)
    reclassify_requested = Signal(int, str, str)  # (clip_id, category, sub_tag)
    selected_clicked = Signal(object)          # (self)

    PREVIEW_MAX_LINES = 4
    PREVIEW_MAX_CHARS = 240

    def __init__(self, data: dict, thumb_pixmap: QPixmap | None = None, parent=None):
        super().__init__(parent)
        self.data = data
        self.thumb_pixmap = thumb_pixmap
        self.is_selected = False
        self.is_expanded = False

        self.setObjectName("ClipCard")
        self.setCursor(Qt.PointingHandCursor)

        text = data.get("content") or ""
        lines = text.splitlines()
        self.line_count = len(lines)
        self.char_count = len(text)
        self.is_long = (
            data["item_type"] == "text"
            and (self.line_count > self.PREVIEW_MAX_LINES or self.char_count > self.PREVIEW_MAX_CHARS)
        )

        self._build_ui()
        self._update_card_style()

    def _get_badge_info(self) -> tuple[str, str, str]:
        """Возвращает (label, text_color, bg_color) для бейджа категории."""
        cat = self.data.get("category", "text")
        sub = self.data.get("sub_tag") or ""
        if cat == "code":
            return f"</>  {sub or 'Код'}", "#7dd3fc", "rgba(56, 189, 248, 34)"
        if cat == "link":
            return f"🔗  {sub or 'Ссылка'}", "#93c5fd", "rgba(96, 165, 250, 32)"
        if cat == "image":
            return f"🖼  Картинка ({sub})" if sub else "🖼  Картинка", "#c4b5fd", "rgba(167, 139, 250, 32)"
        return f"💬  {sub or 'Сообщение'}", "#cbd5e1", "rgba(255, 255, 255, 22)"

    @staticmethod
    def _format_size(chars: int) -> str:
        if chars < 1024:
            return f"{chars} симв."
        return f"{chars / 1024:.1f} КБ"

    def _make_collapsed_preview(self, text: str) -> str:
        lines = text.splitlines()
        sliced = lines[: self.PREVIEW_MAX_LINES]
        joined = "\n".join(sliced)
        if len(joined) > self.PREVIEW_MAX_CHARS:
            joined = joined[: self.PREVIEW_MAX_CHARS].rstrip() + "..."
        elif len(lines) > self.PREVIEW_MAX_LINES:
            joined = joined.rstrip() + " ..."
        return joined

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(7)

        # --- Верхняя строка: бейдж категории + размер/дата + кнопки действий ---
        top_row = QHBoxLayout()
        top_row.setSpacing(6)

        if self.data.get("pinned"):
            pin_pill = QLabel("📌")
            pin_pill.setStyleSheet(
                "background: rgba(251, 191, 36, 36); color: #fbbf24; "
                "border-radius: 6px; padding: 2px 5px; font-size: 11px;"
            )
            top_row.addWidget(pin_pill)

        badge_text, fg, bg = self._get_badge_info()
        badge = QLabel(badge_text)
        badge.setStyleSheet(
            f"background: {bg}; color: {fg}; border-radius: 6px; "
            f"padding: 2px 8px; font-size: 11px; font-weight: 600;"
        )
        top_row.addWidget(badge)

        if self.data["item_type"] == "text" and self.is_long:
            meta_lbl = QLabel(f"{self.line_count} стр. • {self._format_size(self.char_count)}")
            meta_lbl.setStyleSheet("color: #9ca3af; font-size: 10px;")
            top_row.addWidget(meta_lbl)

        top_row.addStretch()

        time_lbl = QLabel(self.data.get("created_at", ""))
        time_lbl.setStyleSheet("color: #9ca3af; font-size: 10px;")
        top_row.addWidget(time_lbl)

        # Мини-кнопки управления карточкой
        btn_style = """
            QPushButton {
                background: rgba(255, 255, 255, 14);
                color: #d1d5db;
                border: none;
                border-radius: 6px;
                padding: 2px 6px;
                font-size: 11px;
            }
            QPushButton:hover {
                background: rgba(255, 255, 255, 34);
                color: #ffffff;
            }
        """

        copy_btn = QPushButton("Копировать")
        copy_btn.setToolTip("Скопировать в буфер обмена (без авто-вставки)")
        copy_btn.setStyleSheet(btn_style)
        copy_btn.clicked.connect(lambda: self.copy_only_requested.emit(self.data))
        top_row.addWidget(copy_btn)

        pin_btn = QPushButton("📌")
        pin_btn.setToolTip("Открепить" if self.data.get("pinned") else "Закрепить шаблон")
        pin_btn.setStyleSheet(btn_style)
        pin_btn.clicked.connect(lambda: self.pin_requested.emit(self.data["id"]))
        top_row.addWidget(pin_btn)

        del_btn = QPushButton("✕")
        del_btn.setToolTip("Удалить запись")
        del_btn.setStyleSheet(
            """
            QPushButton {
                background: rgba(255, 255, 255, 12);
                color: #9ca3af;
                border: none;
                border-radius: 6px;
                padding: 2px 6px;
                font-size: 11px;
            }
            QPushButton:hover {
                background: rgba(239, 68, 68, 160);
                color: #ffffff;
            }
            """
        )
        del_btn.clicked.connect(lambda: self.delete_requested.emit(self.data["id"]))
        top_row.addWidget(del_btn)

        layout.addLayout(top_row)

        # --- Основной контент карточки ---
        if self.data["item_type"] == "image":
            img_row = QHBoxLayout()
            img_row.setSpacing(10)
            if self.thumb_pixmap and not self.thumb_pixmap.isNull():
                thumb_lbl = QLabel()
                thumb_lbl.setPixmap(self.thumb_pixmap)
                thumb_lbl.setStyleSheet(
                    "border-radius: 8px; border: 1px solid rgba(255, 255, 255, 28);"
                )
                img_row.addWidget(thumb_lbl)

            desc_lbl = QLabel(self.data.get("content") or "Изображение")
            desc_lbl.setStyleSheet("color: #e5e7eb; font-size: 12px;")
            img_row.addWidget(desc_lbl)
            img_row.addStretch()
            layout.addLayout(img_row)
        else:
            full_text = self.data.get("content") or ""
            is_code = self.data.get("category") == "code"
            is_link = self.data.get("category") == "link"

            # Свёрнутое компактное представление
            self.preview_label = QLabel(
                self._make_collapsed_preview(full_text) if self.is_long else full_text
            )
            self.preview_label.setWordWrap(True)
            self.preview_label.setTextInteractionFlags(Qt.NoTextInteraction)

            if is_code:
                self.preview_label.setStyleSheet(
                    """
                    QLabel {
                        background: rgba(16, 18, 23, 175);
                        color: #e2e8f0;
                        font-family: 'Cascadia Code', 'Consolas', 'Courier New', monospace;
                        font-size: 12px;
                        border: 1px solid rgba(255, 255, 255, 18);
                        border-radius: 8px;
                        padding: 8px 10px;
                    }
                    """
                )
            elif is_link:
                self.preview_label.setStyleSheet(
                    "color: #93c5fd; font-size: 12.5px; padding: 2px 0;"
                )
            else:
                self.preview_label.setStyleSheet(
                    "color: #f3f4f6; font-size: 12.5px; line-height: 1.35; padding: 1px 0;"
                )

            layout.addWidget(self.preview_label)

            # Развёрнутое представление с удобной прокруткой для длинных текстов
            if self.is_long:
                self.expanded_box = QTextEdit()
                self.expanded_box.setReadOnly(True)
                self.expanded_box.setPlainText(full_text)
                self.expanded_box.setVisible(False)

                # Подбираем оптимальную высоту развёрнутого блока (не больше 280px, чтобы окно оставалось компактным)
                doc_height = min(max(110, self.line_count * 19 + 24), 280)
                self.expanded_box.setFixedHeight(doc_height)

                font_family = (
                    "'Cascadia Code', 'Consolas', 'Courier New', monospace"
                    if is_code
                    else "'Segoe UI', sans-serif"
                )
                self.expanded_box.setStyleSheet(
                    f"""
                    QTextEdit {{
                        background: rgba(15, 17, 22, 200);
                        color: #f1f5f9;
                        font-family: {font_family};
                        font-size: 12px;
                        border: 1px solid rgba(255, 255, 255, 28);
                        border-radius: 9px;
                        padding: 8px;
                    }}
                    """
                )
                layout.addWidget(self.expanded_box)

                # Кнопка «Развернуть / Свернуть»
                extra_lines = max(0, self.line_count - self.PREVIEW_MAX_LINES)
                self.expand_hint = (
                    f"Развернуть ▾  (ещё {extra_lines} стр.)"
                    if extra_lines > 0
                    else f"Развернуть ▾  ({self.char_count} симв.)"
                )
                self.toggle_btn = QPushButton(self.expand_hint)
                self.toggle_btn.setCursor(Qt.PointingHandCursor)
                self.toggle_btn.setStyleSheet(
                    """
                    QPushButton {
                        background: rgba(255, 255, 255, 16);
                        color: #cbd5e1;
                        border: 1px solid rgba(255, 255, 255, 20);
                        border-radius: 7px;
                        padding: 4px 10px;
                        font-size: 11px;
                        font-weight: 600;
                        text-align: center;
                    }
                    QPushButton:hover {
                        background: rgba(255, 255, 255, 32);
                        color: #ffffff;
                    }
                    """
                )
                self.toggle_btn.clicked.connect(self.toggle_expand)
                layout.addWidget(self.toggle_btn)

    def toggle_expand(self):
        if not self.is_long:
            return
        self.is_expanded = not self.is_expanded
        self.preview_label.setVisible(not self.is_expanded)
        self.expanded_box.setVisible(self.is_expanded)
        if self.is_expanded:
            self.toggle_btn.setText("Свернуть ▴")
        else:
            self.toggle_btn.setText(self.expand_hint)

    def set_selected(self, selected: bool):
        if self.is_selected == selected:
            return
        self.is_selected = selected
        self._update_card_style()

    def _update_card_style(self):
        if self.is_selected:
            self.setStyleSheet(
                """
                #ClipCard {
                    background-color: rgba(255, 255, 255, 34);
                    border: 1px solid rgba(255, 255, 255, 95);
                    border-radius: 13px;
                }
                """
            )
        else:
            self.setStyleSheet(
                """
                #ClipCard {
                    background-color: rgba(255, 255, 255, 16);
                    border: 1px solid rgba(255, 255, 255, 24);
                    border-radius: 13px;
                }
                #ClipCard:hover {
                    background-color: rgba(255, 255, 255, 25);
                    border: 1px solid rgba(255, 255, 255, 48);
                }
                """
            )

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.selected_clicked.emit(self)
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.paste_requested.emit(self.data, False)
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event):
        menu = QMenu(self)
        menu.setStyleSheet(
            """
            QMenu {
                background-color: rgba(34, 36, 42, 245);
                color: #f3f4f6;
                border: 1px solid rgba(255, 255, 255, 45);
                border-radius: 10px;
                padding: 5px;
            }
            QMenu::item {
                padding: 6px 14px;
                border-radius: 6px;
            }
            QMenu::item:selected {
                background-color: rgba(255, 255, 255, 34);
            }
            """
        )
        paste_act = menu.addAction("⚡ Вставить (Enter)")
        plain_act = None
        if self.data["item_type"] == "text":
            plain_act = menu.addAction("📄 Вставить чистый текст (Shift+Enter)")
        copy_act = menu.addAction("📋 Скопировать в буфер")
        menu.addSeparator()

        pin_act = menu.addAction(
            "Открепить шаблон" if self.data.get("pinned") else "📌 Закрепить шаблон"
        )

        reclass_code = None
        reclass_text = None
        if self.data["item_type"] == "text":
            if self.data.get("category") != "code":
                reclass_code = menu.addAction("</> Пометить как Код")
            else:
                reclass_text = menu.addAction("💬 Пометить как Сообщение")

        menu.addSeparator()
        del_act = menu.addAction("🗑 Удалить")

        # Уведомляем главное окно, что открыто меню (чтобы не сработало авто-скрытие по потере фокуса)
        win = self.window()
        if hasattr(win, "_menu_open"):
            win._menu_open = True
        chosen = menu.exec(event.globalPos())
        if hasattr(win, "_menu_open"):
            win._menu_open = False

        if chosen == paste_act:
            self.paste_requested.emit(self.data, False)
        elif plain_act and chosen == plain_act:
            self.paste_requested.emit(self.data, True)
        elif chosen == copy_act:
            self.copy_only_requested.emit(self.data)
        elif chosen == pin_act:
            self.pin_requested.emit(self.data["id"])
        elif reclass_code and chosen == reclass_code:
            self.reclassify_requested.emit(self.data["id"], "code", "Код")
        elif reclass_text and chosen == reclass_text:
            self.reclassify_requested.emit(self.data["id"], "text", "Сообщение")
        elif chosen == del_act:
            self.delete_requested.emit(self.data["id"])


# ==============================================================================
# Главное всплывающее окно DveVault (macOS Frosted Gray Glass)
# ==============================================================================
class DveVaultWindow(QWidget):
    def __init__(self, db: VaultDatabase, app_icon: QIcon):
        super().__init__()
        self.db = db
        self.app_icon = app_icon
        self.filter_mode = "all"
        self.current_limit = PAGE_SIZE
        self.is_paused = False
        self.stay_open = False
        self._ignore_next_clipboard = False
        self._is_closing = False
        self._menu_open = False

        self.cards: list[ClipCard] = []
        self.selected_index = -1
        self._thumb_cache: OrderedDict[int, QPixmap] = OrderedDict()

        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(app_icon)
        self.setFixedSize(500, 620)
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground)

        self._build_ui()
        self._setup_animations()
        self._setup_clipboard()
        self.refresh_list()

    def showEvent(self, event):
        super().showEvent(event)
        apply_macos_glass_effect(int(self.winId()))

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)

        # Полупрозрачный серый контейнер в стиле macOS Glass
        self.glass_frame = QFrame()
        self.glass_frame.setObjectName("GlassFrame")
        root.addWidget(self.glass_frame)

        layout = QVBoxLayout(self.glass_frame)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(10)

        # --- Шапка в стиле macOS (светофор + заголовок + управление) ---
        header = QHBoxLayout()
        header.setSpacing(7)

        # Кнопки «светофора» macOS
        btn_close = QPushButton()
        btn_close.setFixedSize(12, 12)
        btn_close.setToolTip("Свернуть в трей (Esc)")
        btn_close.setStyleSheet(
            "QPushButton { background: #ff5f57; border-radius: 6px; border: none; }"
            "QPushButton:hover { background: #ff7b74; }"
        )
        btn_close.clicked.connect(self.hide_animated)
        header.addWidget(btn_close)

        btn_min = QPushButton()
        btn_min.setFixedSize(12, 12)
        btn_min.setToolTip("Свернуть в трей")
        btn_min.setStyleSheet(
            "QPushButton { background: #febc2e; border-radius: 6px; border: none; }"
            "QPushButton:hover { background: #ffd061; }"
        )
        btn_min.clicked.connect(self.hide_animated)
        header.addWidget(btn_min)

        self.btn_pin_win = QPushButton()
        self.btn_pin_win.setFixedSize(12, 12)
        self.btn_pin_win.setCheckable(True)
        self.btn_pin_win.setToolTip("Закрепить окно поверх экрана (не скрывать при клике вне окна)")
        self.btn_pin_win.setStyleSheet(
            "QPushButton { background: #28c840; border-radius: 6px; border: none; }"
            "QPushButton:checked { background: #38bdf8; border: 2px solid #ffffff; }"
        )
        self.btn_pin_win.clicked.connect(self._toggle_stay_open)
        header.addWidget(self.btn_pin_win)

        header.addSpacing(6)

        title = QLabel(APP_NAME)
        title.setObjectName("AppTitle")
        header.addWidget(title)

        hotkey_pill = QLabel("Alt + V")
        hotkey_pill.setObjectName("HotkeyPill")
        header.addWidget(hotkey_pill)

        header.addStretch()

        self.stay_open_badge = QLabel("📌 Закреплено")
        self.stay_open_badge.setVisible(False)
        self.stay_open_badge.setStyleSheet(
            "background: rgba(56, 189, 248, 35); color: #7dd3fc; "
            "border-radius: 7px; padding: 3px 8px; font-size: 11px; font-weight: 600;"
        )
        header.addWidget(self.stay_open_badge)

        self.pause_btn = QPushButton("● Запись")
        self.pause_btn.setObjectName("RecordBtn")
        self.pause_btn.setCursor(Qt.PointingHandCursor)
        self.pause_btn.setToolTip("Поставить перехват буфера на паузу (например, для паролей)")
        self.pause_btn.clicked.connect(self.toggle_pause)
        header.addWidget(self.pause_btn)

        layout.addLayout(header)

        # --- Строка поиска (macOS Spotlight style) ---
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("🔍  Поиск по тексту, коду, ссылкам и тегам...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._on_search_changed)
        layout.addWidget(self.search_input)

        # --- Segmented Control с умными подгруппами ---
        seg_container = QFrame()
        seg_container.setObjectName("SegmentBar")
        seg_layout = QHBoxLayout(seg_container)
        seg_layout.setContentsMargins(4, 4, 4, 4)
        seg_layout.setSpacing(4)

        self.filter_buttons: dict[str, QPushButton] = {}
        tabs = [
            ("all", "Все"),
            ("pinned", "📌 Закрепы"),
            ("code", "</> Код"),
            ("text", "💬 Сообщения"),
            ("link", "🔗 Ссылки"),
            ("image", "🖼 Фото"),
        ]
        for key, label in tabs:
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setObjectName("SegBtn")
            btn.clicked.connect(lambda checked, m=key: self.set_filter(m))
            seg_layout.addWidget(btn)
            self.filter_buttons[key] = btn

        self.filter_buttons["all"].setChecked(True)
        layout.addWidget(seg_container)

        # --- Область плавной прокрутки карточек ---
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        self.cards_host = QWidget()
        self.cards_host.setObjectName("CardsHost")
        self.cards_layout = QVBoxLayout(self.cards_host)
        self.cards_layout.setContentsMargins(0, 2, 4, 4)
        self.cards_layout.setSpacing(8)
        self.cards_layout.addStretch()

        self.scroll_area.setWidget(self.cards_host)
        layout.addWidget(self.scroll_area)

        # --- Нижняя панель статуса и подсказок ---
        footer = QHBoxLayout()
        self.status_label = QLabel("Enter — вставить  •  Shift+Enter — чистый текст")
        self.status_label.setObjectName("FooterText")
        footer.addWidget(self.status_label)
        footer.addStretch()

        clear_btn = QPushButton("Очистить историю")
        clear_btn.setObjectName("ClearBtn")
        clear_btn.setCursor(Qt.PointingHandCursor)
        clear_btn.clicked.connect(self.clear_history)
        footer.addWidget(clear_btn)

        layout.addLayout(footer)

        # --- QSS стилизатор (полупрозрачный серый macOS Glass) ---
        self.setStyleSheet(
            """
            #GlassFrame {
                background-color: rgba(36, 38, 44, 214);
                border: 1px solid rgba(255, 255, 255, 42);
                border-radius: 18px;
            }
            #AppTitle {
                color: #f9fafb;
                font-size: 16px;
                font-weight: 700;
                letter-spacing: 0.2px;
            }
            #HotkeyPill {
                background-color: rgba(255, 255, 255, 20);
                color: #d1d5db;
                border: 1px solid rgba(255, 255, 255, 28);
                border-radius: 6px;
                padding: 2px 7px;
                font-size: 11px;
                font-weight: 600;
            }
            #RecordBtn {
                background-color: rgba(52, 211, 153, 30);
                color: #6ee7b7;
                border: 1px solid rgba(52, 211, 153, 60);
                border-radius: 8px;
                padding: 3px 9px;
                font-size: 11px;
                font-weight: 600;
            }
            QLineEdit {
                background-color: rgba(22, 24, 29, 175);
                color: #f3f4f6;
                border: 1px solid rgba(255, 255, 255, 28);
                border-radius: 11px;
                padding: 8px 12px;
                font-size: 13px;
                selection-background-color: rgba(96, 165, 250, 120);
            }
            QLineEdit:focus {
                border: 1px solid rgba(255, 255, 255, 85);
                background-color: rgba(20, 22, 27, 205);
            }
            #SegmentBar {
                background-color: rgba(22, 24, 29, 155);
                border: 1px solid rgba(255, 255, 255, 20);
                border-radius: 11px;
            }
            #SegBtn {
                background-color: transparent;
                color: #9ca3af;
                border: none;
                border-radius: 8px;
                padding: 5px 7px;
                font-size: 11.5px;
                font-weight: 500;
            }
            #SegBtn:hover {
                color: #e5e7eb;
                background-color: rgba(255, 255, 255, 14);
            }
            #SegBtn:checked {
                background-color: rgba(255, 255, 255, 36);
                color: #ffffff;
                font-weight: 600;
            }
            QScrollArea, #CardsHost {
                background: transparent;
            }
            QScrollBar:vertical {
                background: transparent;
                width: 6px;
                margin: 2px 0 2px 0;
            }
            QScrollBar::handle:vertical {
                background: rgba(255, 255, 255, 48);
                border-radius: 3px;
                min-height: 28px;
            }
            QScrollBar::handle:vertical:hover {
                background: rgba(255, 255, 255, 90);
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
                background: none;
                height: 0px;
            }
            #FooterText {
                color: #9ca3af;
                font-size: 11px;
            }
            #ClearBtn {
                background: transparent;
                color: #fca5a5;
                border: none;
                font-size: 11px;
                font-weight: 500;
            }
            #ClearBtn:hover {
                color: #f87171;
                text-decoration: underline;
            }
            """
        )

    def _setup_animations(self):
        # Плавная macOS-анимация появления (прозрачность + лёгкий выезд вверх)
        self._show_group = QParallelAnimationGroup(self)
        self._show_opacity = QPropertyAnimation(self, b"windowOpacity", self)
        self._show_opacity.setDuration(190)
        self._show_opacity.setEasingCurve(QEasingCurve.OutCubic)

        self._show_pos = QPropertyAnimation(self, b"pos", self)
        self._show_pos.setDuration(210)
        self._show_pos.setEasingCurve(QEasingCurve.OutCubic)

        self._show_group.addAnimation(self._show_opacity)
        self._show_group.addAnimation(self._show_pos)

        # Плавная анимация скрытия в трей
        self._hide_opacity = QPropertyAnimation(self, b"windowOpacity", self)
        self._hide_opacity.setDuration(140)
        self._hide_opacity.setEasingCurve(QEasingCurve.InQuad)
        self._hide_opacity.finished.connect(self._finish_hide)

    def _setup_clipboard(self):
        self.clipboard = QApplication.clipboard()
        self.clipboard.dataChanged.connect(self._on_clipboard_changed)

    def _on_clipboard_changed(self):
        if self.is_paused or self._ignore_next_clipboard:
            self._ignore_next_clipboard = False
            return

        try:
            mime = self.clipboard.mimeData()
            if mime is None:
                return
            changed = False
            if mime.hasImage():
                img = self.clipboard.image()
                if not img.isNull():
                    changed = self.db.add_image(img)
            elif mime.hasText():
                text = mime.text()
                if text and text.strip():
                    changed = self.db.add_text(text)

            if changed and self.isVisible():
                self.refresh_list()
        except Exception:
            # Защита на случай, если другое приложение временно заблокировало буфер Windows
            pass

    def _toggle_stay_open(self):
        self.stay_open = self.btn_pin_win.isChecked()
        self.stay_open_badge.setVisible(self.stay_open)

    def toggle_pause(self):
        self.is_paused = not self.is_paused
        if self.is_paused:
            self.pause_btn.setText("⏸ Пауза")
            self.pause_btn.setStyleSheet(
                """
                QPushButton {
                    background-color: rgba(251, 191, 36, 34);
                    color: #fcd34d;
                    border: 1px solid rgba(251, 191, 36, 75);
                    border-radius: 8px;
                    padding: 3px 9px;
                    font-size: 11px;
                    font-weight: 600;
                }
                """
            )
        else:
            self.pause_btn.setText("● Запись")
            self.pause_btn.setStyleSheet("")

    def _on_search_changed(self):
        self.current_limit = PAGE_SIZE
        self.refresh_list()

    def set_filter(self, mode: str):
        self.filter_mode = mode
        self.current_limit = PAGE_SIZE
        for key, btn in self.filter_buttons.items():
            btn.setChecked(key == mode)
        self.refresh_list()

    def _get_cached_thumbnail(self, clip_id: int, raw_bytes: bytes | None) -> QPixmap | None:
        if not raw_bytes:
            return None
        if clip_id in self._thumb_cache:
            self._thumb_cache.move_to_end(clip_id)
            return self._thumb_cache[clip_id]

        pix = QPixmap()
        if not pix.loadFromData(raw_bytes, "PNG"):
            return None
        scaled = pix.scaled(120, 68, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self._thumb_cache[clip_id] = scaled
        if len(self._thumb_cache) > 48:
            self._thumb_cache.popitem(last=False)
        return scaled

    def refresh_list(self):
        # Очищаем текущие карточки без утечек памяти
        while self.cards_layout.count() > 1:
            item = self.cards_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        self.cards.clear()
        self.selected_index = -1

        rows, total_count = self.db.search(
            self.search_input.text(), self.filter_mode, self.current_limit
        )

        if not rows:
            empty_lbl = QLabel("Здесь пока пусто.\nСкопируйте текст, код, ссылку или скриншот.")
            empty_lbl.setAlignment(Qt.AlignCenter)
            empty_lbl.setStyleSheet("color: #9ca3af; font-size: 13px; padding: 60px 20px;")
            self.cards_layout.insertWidget(0, empty_lbl)
            return

        for idx, row in enumerate(rows):
            data = dict(row)
            thumb = None
            if data["item_type"] == "image":
                thumb = self._get_cached_thumbnail(data["id"], data.get("image_data"))

            card = ClipCard(data, thumb_pixmap=thumb)
            card.paste_requested.connect(self.paste_data)
            card.copy_only_requested.connect(self.copy_only_data)
            card.pin_requested.connect(self._handle_pin)
            card.delete_requested.connect(self._handle_delete)
            card.reclassify_requested.connect(self._handle_reclassify)
            card.selected_clicked.connect(self._on_card_clicked)

            self.cards_layout.insertWidget(idx, card)
            self.cards.append(card)

        if total_count > len(rows):
            more_btn = QPushButton(f"Показать ещё ({total_count - len(rows)})")
            more_btn.setCursor(Qt.PointingHandCursor)
            more_btn.setStyleSheet(
                """
                QPushButton {
                    background: rgba(255, 255, 255, 20);
                    color: #e5e7eb;
                    border: 1px solid rgba(255, 255, 255, 30);
                    border-radius: 10px;
                    padding: 8px;
                    font-size: 12px;
                    font-weight: 600;
                }
                QPushButton:hover {
                    background: rgba(255, 255, 255, 35);
                }
                """
            )
            more_btn.clicked.connect(self._load_more)
            self.cards_layout.insertWidget(len(rows), more_btn)

        self._select_card(0)

    def _load_more(self):
        self.current_limit += PAGE_SIZE
        self.refresh_list()

    def _select_card(self, index: int):
        if not self.cards:
            self.selected_index = -1
            return
        index = max(0, min(index, len(self.cards) - 1))
        for i, card in enumerate(self.cards):
            card.set_selected(i == index)
        self.selected_index = index
        self.scroll_area.ensureWidgetVisible(self.cards[index], 0, 24)

    def _on_card_clicked(self, card: ClipCard):
        if card in self.cards:
            self._select_card(self.cards.index(card))

    def _handle_pin(self, clip_id: int):
        self.db.toggle_pin(clip_id)
        self.refresh_list()

    def _handle_delete(self, clip_id: int):
        self._thumb_cache.pop(clip_id, None)
        self.db.delete_clip(clip_id)
        self.refresh_list()

    def _handle_reclassify(self, clip_id: int, category: str, sub_tag: str):
        self.db.set_category(clip_id, category, sub_tag)
        self.refresh_list()

    def clear_history(self):
        self.db.clear_unpinned()
        self._thumb_cache.clear()
        self.refresh_list()

    def _put_in_clipboard(self, data: dict, plain_text: bool = False):
        self._ignore_next_clipboard = True
        if data["item_type"] == "text":
            txt = data.get("content") or ""
            if plain_text:
                # Очистка лишних пробелов по краям при вставке чистого текста
                txt = "\n".join(line.rstrip() for line in txt.strip().splitlines())
            self.clipboard.setText(txt)
        elif data["item_type"] == "image" and data.get("image_data"):
            img = QImage()
            img.loadFromData(data["image_data"], "PNG")
            self.clipboard.setImage(img)

    def copy_only_data(self, data: dict):
        self._put_in_clipboard(data, plain_text=False)
        self.status_label.setText("✅ Скопировано в буфер обмена!")
        QTimer.singleShot(
            1800,
            lambda: self.status_label.setText("Enter — вставить  •  Shift+Enter — чистый текст"),
        )

    def paste_data(self, data: dict, plain_text: bool = False):
        self._put_in_clipboard(data, plain_text=plain_text)
        self.hide_animated(after_hide_paste=True)

    @staticmethod
    def _send_paste_shortcut():
        user32 = ctypes.windll.user32
        user32.keybd_event(VK_CONTROL, 0, 0, 0)
        user32.keybd_event(VK_V, 0, 0, 0)
        user32.keybd_event(VK_V, 0, KEYEVENTF_KEYUP, 0)
        user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)

    def toggle_popup(self):
        if self.isVisible() and not self._is_closing:
            self.hide_animated()
        else:
            self.show_animated()

    def show_animated(self):
        self._hide_opacity.stop()
        self._show_group.stop()
        self._is_closing = False

        self.search_input.clear()
        self.current_limit = PAGE_SIZE
        self.refresh_list()

        cursor_pos = QCursor.pos()
        screen = QApplication.screenAt(cursor_pos) or QApplication.primaryScreen()
        geo = screen.availableGeometry()

        target_x = min(
            max(cursor_pos.x() - self.width() // 2, geo.left() + 14),
            geo.right() - self.width() - 14,
        )
        target_y = min(
            max(cursor_pos.y() - 36, geo.top() + 14),
            geo.bottom() - self.height() - 14,
        )

        start_pos = QPoint(target_x, target_y + 14)
        end_pos = QPoint(target_x, target_y)

        self.setWindowOpacity(0.0)
        self.move(start_pos)
        self.show()
        self.raise_()
        self.activateWindow()
        self.search_input.setFocus()

        self._show_opacity.setStartValue(0.0)
        self._show_opacity.setEndValue(1.0)
        self._show_pos.setStartValue(start_pos)
        self._show_pos.setEndValue(end_pos)
        self._show_group.start()

    def hide_animated(self, after_hide_paste: bool = False):
        if not self.isVisible() or self._is_closing:
            return
        self._is_closing = True
        self._pending_paste = after_hide_paste
        self._show_group.stop()

        self._hide_opacity.setStartValue(self.windowOpacity())
        self._hide_opacity.setEndValue(0.0)
        self._hide_opacity.start()

    def _finish_hide(self):
        self.hide()
        self._is_closing = False
        if getattr(self, "_pending_paste", False):
            self._pending_paste = False
            QTimer.singleShot(65, self._send_paste_shortcut)
        # Освобождаем неиспользуемую память при сворачивании в трей
        gc.collect()

    def changeEvent(self, event):
        # Авто-скрытие при клике вне окна (как Spotlight / Raycast на macOS)
        if (
            event.type() == QEvent.ActivationChange
            and not self.isActiveWindow()
            and not self.stay_open
            and not self._menu_open
            and not self._is_closing
        ):
            self.hide_animated()
        super().changeEvent(event)

    def keyPressEvent(self, event):
        key = event.key()
        mods = event.modifiers()

        if key == Qt.Key_Escape:
            if self.search_input.text():
                self.search_input.clear()
            else:
                self.hide_animated()
        elif key in (Qt.Key_Return, Qt.Key_Enter):
            if 0 <= self.selected_index < len(self.cards):
                is_plain = bool(mods & Qt.ShiftModifier)
                self.paste_data(self.cards[self.selected_index].data, plain_text=is_plain)
        elif key == Qt.Key_Down:
            self._select_card(self.selected_index + 1)
        elif key == Qt.Key_Up:
            self._select_card(self.selected_index - 1)
        else:
            super().keyPressEvent(event)


# ==============================================================================
# Загрузка иконки приложения
# ==============================================================================
def load_app_icon(ico_path: str) -> QIcon:
    if os.path.exists(ico_path):
        icon = QIcon(ico_path)
        if not icon.isNull():
            return icon

    pix = QPixmap(64, 64)
    pix.fill(Qt.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(4, 4, 56, 56, 14, 14)
    painter.fillPath(path, QColor("#24262c"))
    painter.setPen(QColor("#38bdf8"))
    painter.setFont(QFont("Segoe UI", 26, QFont.Bold))
    painter.drawText(pix.rect(), Qt.AlignCenter, "D")
    painter.end()
    return QIcon(pix)


# ==============================================================================
# Точка входа
# ==============================================================================
def main():
    # Поддержка High-DPI экранов (4K / 2K мониторы)
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    app.setQuitOnLastWindowClosed(False)

    gif_file = resource_path("splash.gif")
    ico_file = resource_path("icon.ico")
    app_icon = load_app_icon(ico_file)

    db = VaultDatabase(app_data_path("dvevault.db"))
    vault_window = DveVaultWindow(db, app_icon)

    # Системный трей
    tray = QSystemTrayIcon(app_icon, parent=app)
    tray.setToolTip("DveVault — Нажмите Alt + V")

    tray_menu = QMenu()
    tray_menu.setStyleSheet(
        """
        QMenu {
            background-color: #24262c;
            color: #f3f4f6;
            border: 1px solid #3f434e;
            border-radius: 8px;
            padding: 4px;
        }
        QMenu::item {
            padding: 6px 16px;
            border-radius: 5px;
        }
        QMenu::item:selected {
            background-color: #373a44;
        }
        """
    )

    open_action = QAction("Открыть DveVault (Alt + V)", tray_menu)
    open_action.triggered.connect(vault_window.toggle_popup)
    tray_menu.addAction(open_action)

    pause_action = QAction("Пауза / Возобновить запись", tray_menu)
    pause_action.triggered.connect(vault_window.toggle_pause)
    tray_menu.addAction(pause_action)

    tray_menu.addSeparator()

    autostart_action = QAction("Запускать вместе с Windows", tray_menu)
    autostart_action.setCheckable(True)
    autostart_action.setChecked(AutostartManager.is_enabled())
    autostart_action.triggered.connect(
        lambda checked: AutostartManager.set_enabled(checked)
    )
    tray_menu.addAction(autostart_action)

    clear_action = QAction("Очистить незакреплённую историю", tray_menu)
    clear_action.triggered.connect(vault_window.clear_history)
    tray_menu.addAction(clear_action)

    tray_menu.addSeparator()

    quit_action = QAction("Выход из DveVault", tray_menu)
    quit_action.triggered.connect(app.quit)
    tray_menu.addAction(quit_action)

    tray.setContextMenu(tray_menu)
    tray.activated.connect(
        lambda reason: vault_window.toggle_popup()
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick)
        else None
    )
    tray.show()

    # Регистрация глобальной горячей клавиши Alt + V через Windows API
    ctypes.windll.user32.RegisterHotKey(None, HOTKEY_ID, MOD_ALT, VK_V)
    hotkey_filter = HotkeyFilter(vault_window.toggle_popup)
    app.installNativeEventFilter(hotkey_filter)

    # Запуск с анимированной заставкой -> плавное открытие окна
    splash = SplashWindow(gif_file, duration_ms=2898)
    splash.finished.connect(vault_window.show_animated)
    splash.show()

    exit_code = app.exec()
    ctypes.windll.user32.UnregisterHotKey(None, HOTKEY_ID)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
