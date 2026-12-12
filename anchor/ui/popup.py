"""断点卡 Popup：非模态、不抢焦点、置顶的轻量提示窗。

设计原则（见 PROPOSAL / 用户规格）：
- **零阅读摩擦**：恢复第一步置顶、字号最大；卡点/已尝试压缩成一行。
- **非模态不劫持焦点**：`Qt.Tool | Qt.WindowDoesNotAcceptFocus`，
  弹出时用户正在输入也不会误触按钮。
- **无痛忽略**：点 × 只记 dismissed，不标红、不追问原因。
- **温和自动消失**：默认 N 秒后自动淡出（记 auto_hidden，不算负面拒斥），
  鼠标悬停时暂停倒计时。
- 右下角放置，可拖拽，位置记在 settings 里。

所有展示/点击/忽略/自动消失都通过回调交给 daemon 统一埋点，
本模块不直接写数据库。
"""

from __future__ import print_function

import os
import sys
import time

try:
    from PySide6.QtCore import QPoint, QRectF, Qt, QTimer
    from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
    from PySide6.QtWidgets import (
        QApplication, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
    )
    PYSIDE_AVAILABLE = True
except Exception:  # pragma: no cover
    PYSIDE_AVAILABLE = False


AUTO_HIDE_SEC = 20.0
FADE_MS = 260


def clean_md(text):
    """去掉 Markdown 记号：**粗体**、`代码`、_斜体_、# 标题、列表前缀。

    卡片正文本来就是给人直接读的，弹窗里不该看到原始符号。
    """
    if not text:
        return ""
    import re

    out = text
    out = re.sub(r"^\s*[-*+]\s+", "", out)
    out = re.sub(r"^\s*#+\s*", "", out)
    out = re.sub(r"\*\*(.+?)\*\*", r"\1", out)
    out = re.sub(r"__(.+?)__", r"\1", out)
    out = re.sub(r"(?<!\w)\*(.+?)\*(?!\w)", r"\1", out)
    out = re.sub(r"(?<!\w)_(.+?)_(?!\w)", r"\1", out)
    out = re.sub(r"`([^`]+)`", r"\1", out)
    out = re.sub(r"\[(.+?)\]\((.+?)\)", r"\1", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    return out.strip()


def extract_path(text):
    """从一句话里提取可打开的 Windows 路径（文件或目录）。"""
    if not text:
        return None
    import re

    # 优先带盘符的路径，允许中英文与空格直到行尾/标点
    match = re.search(r"([A-Za-z]:[\\/][^，。；;、\n\"'<>|]+?\.\w{1,8})(?=[\s，。；;、]|$)",
                      text)
    if match:
        return match.group(1).strip()
    match = re.search(r"([A-Za-z]:[\\/][^，。；;、\n\"'<>|]+)", text)
    if match:
        candidate = match.group(1).strip().rstrip("，。；;、")
        return candidate
    return None


class PopupCard(QWidget):
    """一张断点卡的浮窗。

    回调签名（全部可选）：
        on_accept(card_id)      主按钮「一键恢复现场」
        on_later(card_id)       次按钮「稍后」
        on_dismiss(card_id)     × 按钮
        on_auto_hide(card_id)   自动消失
    """

    def __init__(self, item, on_accept=None, on_later=None, on_dismiss=None,
                 on_auto_hide=None, corner=None, auto_hide_sec=AUTO_HIDE_SEC):
        QWidget.__init__(self)
        self.item = item
        self.on_accept = on_accept
        self.on_later = on_later
        self.on_dismiss = on_dismiss
        self.on_auto_hide = on_auto_hide
        self._closed = False
        self._hovering = False
        # 是否被用户「看过」：悬停过或窗口曾被激活过。
        # 自动消失时用它区分「没看见」与「看见了但没采取行动」。
        self._seen = False
        self._remaining_ms = int(auto_hide_sec * 1000)

        self.setWindowFlags(
            Qt.Tool | Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint
            | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedWidth(400)

        self._build_ui()
        self._place(corner)

        # 自动消失：每秒扣一次，悬停时暂停
        self._ticker = QTimer(self)
        self._ticker.setInterval(1000)
        self._ticker.timeout.connect(self._tick)
        self._ticker.start()

    def showEvent(self, event):  # noqa: N802
        """显示时抬到最上层：Tool 窗口不抢焦点，但可能被其它窗口遮住。"""
        QWidget.showEvent(self, event)
        self.raise_()

    # ------------------------------------------------------------------
    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(8)

        # --- 顶部元信息条 ---
        meta_row = QHBoxLayout()
        meta = QLabel(self._meta_text())
        meta.setStyleSheet("color:#8a8f98; font-size:11px;")
        meta_row.addWidget(meta, 1)
        badge = QLabel(self._badge_text())
        badge.setStyleSheet(
            "color:#5b6270; font-size:10px; border:1px solid #d6dae1;"
            "border-radius:7px; padding:1px 7px;")
        meta_row.addWidget(badge)
        close_btn = QPushButton("×")
        close_btn.setFixedSize(20, 20)
        close_btn.setCursor(Qt.PointingHandCursor)
        close_btn.setStyleSheet(
            "QPushButton{border:none;color:#9aa0a8;font-size:15px;}"
            "QPushButton:hover{color:#333;}")
        close_btn.clicked.connect(self._dismiss)
        meta_row.addWidget(close_btn)
        layout.addLayout(meta_row)

        # --- 核心行动区：恢复第一步置顶 ---
        action_text = clean_md(self.item.next_action or self._fallback_action())
        if getattr(self.item, "card_id", None) is None:
            # 漂移微提醒：正文第一行是观察，第二行才是动作
            lines = [clean_md(l.strip()) for l in (self.item.body or "").splitlines()
                     if l.strip()]
            if lines:
                action_text = lines[-1]
        action = QLabel(action_text)
        action.setWordWrap(True)
        action.setTextFormat(Qt.PlainText)
        font = QFont()
        font.setPointSize(11)
        font.setBold(True)
        action.setFont(font)
        action.setStyleSheet("color:#1b1f24;")
        layout.addWidget(action)

        # --- 卡点 / 已尝试 压缩行 ---
        detail_text = self._detail_text()
        if detail_text:
            detail = QLabel(detail_text)
            detail.setWordWrap(True)
            detail.setTextFormat(Qt.PlainText)
            detail.setStyleSheet("color:#5b6270; font-size:12px;")
            layout.addWidget(detail)

        # --- 底部操作栏：只有两个主动作 ---
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        if getattr(self.item, "card_id", None) is None:
            ok_btn = QPushButton("知道了")
            ok_btn.setCursor(Qt.PointingHandCursor)
            ok_btn.setStyleSheet(
                "QPushButton{border:none;border-radius:5px;padding:6px 14px;"
                "color:#fff;background:#3d8bfd;font-weight:bold;}"
                "QPushButton:hover{background:#2f7ae5;}")
            ok_btn.clicked.connect(self._dismiss)
            buttons.addWidget(ok_btn)
            layout.addLayout(buttons)
            return
        later_btn = QPushButton("稍后")
        later_btn.setCursor(Qt.PointingHandCursor)
        later_btn.setStyleSheet(
            "QPushButton{border:1px solid #d6dae1;border-radius:5px;"
            "padding:5px 12px;color:#5b6270;background:#fff;}"
            "QPushButton:hover{background:#f3f4f6;}")
        later_btn.clicked.connect(self._later)
        restore_btn = QPushButton("一键恢复现场")
        restore_btn.setCursor(Qt.PointingHandCursor)
        restore_btn.setStyleSheet(
            "QPushButton{border:none;border-radius:5px;padding:6px 14px;"
            "color:#fff;background:#3d8bfd;font-weight:bold;}"
            "QPushButton:hover{background:#2f7ae5;}")
        restore_btn.clicked.connect(self._accept)
        buttons.addWidget(later_btn)
        buttons.addWidget(restore_btn)
        layout.addLayout(buttons)

    # ------------------------------------------------------------------
    def _meta_text(self):
        if getattr(self.item, "card_id", None) is None:
            return getattr(self.item, "title", "") or "Anchor 提醒"
        workspace = self.item.workspace_key or "工作区"
        return "%s · 刚刚" % workspace

    def _badge_text(self):
        if getattr(self.item, "card_id", None) is None:
            return "微提醒"
        granularity = getattr(self.item, "granularity", "") or ""
        if granularity == "micro":
            return "极简"
        if getattr(self.item, "degraded", False):
            return "模板兜底"
        return "自适应"

    def _detail_text(self):
        lines = []
        for line in (self.item.body or "").splitlines():
            line = clean_md(line.strip())
            if not line or line.startswith("恢复第一步"):
                continue
            lines.append(line)
        if getattr(self.item, "card_id", None) is None and lines:
            # 漂移微提醒：最后一行是动作，上面的是观察
            return "\n".join(lines[:-1])
        return "\n".join(lines[:2])

    def _fallback_action(self):
        for line in (self.item.body or "").splitlines():
            if line.strip().startswith("恢复第一步"):
                return clean_md(line.split("：", 1)[-1].strip())
        return "打开最近修改的文件查看"

    # ------------------------------------------------------------------
    def _place(self, corner=None):
        """放到屏幕右下角（或记住的位置）。"""
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        self.adjustSize()
        size = self.sizeHint()
        width = max(self.width(), size.width())
        height = size.height()
        if corner:
            x, y = corner
        else:
            x = geo.right() - width - 24
            y = geo.bottom() - height - 24
        self.move(QPoint(x, y))

    def position(self):
        point = self.pos()
        return [point.x(), point.y()]

    # ------------------------------------------------------------------
    def _tick(self):
        if self._hovering or self._closed:
            return
        self._remaining_ms -= 1000
        if self._remaining_ms <= 0:
            self._auto_hide()

    def enterEvent(self, event):  # noqa: N802
        self._hovering = True
        self._seen = True
        QWidget.enterEvent(self, event)

    def leaveEvent(self, event):  # noqa: N802
        self._hovering = False
        QWidget.leaveEvent(self, event)

    # 拖拽移动
    def mousePressEvent(self, event):  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.pos()
        QWidget.mousePressEvent(self, event)

    def mouseMoveEvent(self, event):  # noqa: N802
        if (event.buttons() & Qt.LeftButton) and hasattr(self, "_drag_offset"):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
        QWidget.mouseMoveEvent(self, event)

    # ------------------------------------------------------------------
    def _accept(self):
        self._finish()
        if self.on_accept and self.item.card_id is not None:
            self.on_accept(self.item.card_id)

    def _later(self):
        self._finish()
        if self.on_later and self.item.card_id is not None:
            self.on_later(self.item.card_id)

    def _dismiss(self):
        self._finish()
        if self.on_dismiss and self.item.card_id is not None:
            self.on_dismiss(self.item.card_id)

    def _auto_hide(self):
        self._finish()
        if self.on_auto_hide and self.item.card_id is not None:
            try:
                self.on_auto_hide(self.item.card_id, seen=self._seen)
            except TypeError:
                # 兼容旧回调（只接收 card_id）
                self.on_auto_hide(self.item.card_id)

    def _finish(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._ticker.stop()
        except Exception:
            pass
        self.close()

    # ------------------------------------------------------------------
    def paintEvent(self, event):  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 8, 8)
        painter.fillPath(path, QColor("#ffffff"))
        painter.setPen(QPen(QColor("#e3e6ea"), 1))
        painter.drawPath(path)


# --------------------------------------------------------------------------
# 后台 GUI 宿主：守护进程里没有主事件循环，弹窗需要自己的 Qt 循环
# --------------------------------------------------------------------------
class PopupHost(object):
    """在后台线程跑一个 Qt 事件循环，并把弹窗排队投递进去。

    守护进程是纯命令行进程，不能阻塞在 `app.exec()` 上；
    这里既保证弹窗有事件循环，又不影响采集主线程。
    """

    def __init__(self, on_accept=None, on_later=None, on_dismiss=None,
                 on_auto_hide=None):
        self.on_accept = on_accept
        self.on_later = on_later
        self.on_dismiss = on_dismiss
        self.on_auto_hide = on_auto_hide
        self._queue = []
        self._lock = __import__("threading").Lock()
        self._app = None
        self._thread = None
        self._live = []
        self.corner = None

    def available(self):
        return PYSIDE_AVAILABLE

    def start(self):
        if not PYSIDE_AVAILABLE or self._thread is not None:
            return self.available()
        import threading

        self._thread = threading.Thread(target=self._loop, name="anchor-popup")
        self._thread.daemon = True
        self._thread.start()
        return True

    def _loop(self):
        self._app = QApplication.instance() or QApplication(sys.argv)
        timer = QTimer()
        timer.setInterval(250)
        timer.timeout.connect(self._drain)
        timer.start()
        self._app.exec()

    def show(self, item):
        """线程安全：从任意线程投递一张卡。"""
        if not self.start():
            return False
        with self._lock:
            self._queue.append(item)
        return True

    def _drain(self):
        with self._lock:
            items, self._queue = self._queue, []
        for item in items:
            try:
                popup = PopupCard(
                    item, on_accept=self.on_accept, on_later=self.on_later,
                    on_dismiss=self.on_dismiss, on_auto_hide=self.on_auto_hide,
                    corner=self.corner)
                popup.destroyed.connect(
                    lambda *_: self._prune())
                self._live.append(popup)
                popup.show()
            except Exception as exc:  # pragma: no cover
                print("[anchor] 弹窗失败: %s" % exc)

    def _prune(self):
        self._live = [p for p in self._live if p is not None and not p._closed]

    def last_position(self):
        for popup in reversed(self._live):
            try:
                return popup.position()
            except Exception:
                continue
        return None

    def stop(self):
        if self._app is not None:
            try:
                self._app.quit()
            except Exception:
                pass
        self._thread = None
