"""托盘卡片面板：断点卡的查看、一键打开、忽略。

用户需求 §4：「把『断点卡查看/一键打开』做成轻量浮窗或托盘弹窗」。

**双路径设计**（与既有的 Notifier 一致，不引入新依赖）

路径 A（PySide6 可用）：真正的系统托盘 + 右键菜单 + 悬浮卡片面板
路径 B（无 GUI 依赖）：Windows 气泡通知 + 写入 `vault/inbox/`

两条路径都能完成核心动作：
- 查看卡片全文
- **一键打开**（执行重建脚本 —— 打开文件/目录/网址）
- 忽略（记 nudge_dismissed）

**为什么「一键打开」要走脚本而不是直接调 API**

重建脚本是 `.cmd` / `.ps1`，用户可以审查后再执行。
这既是隐私设计（不让 AI 静默执行任意动作），
也让「采纳」这个动作在数据里有明确的可观测痕迹（脚本路径被记录）。
"""

from __future__ import print_function

import os
import subprocess
import sys
import time

from ..config import VAULT_DIR

try:
    from PySide6.QtCore import Qt, QTimer  # noqa: F401
    from PySide6.QtGui import QAction, QFont, QIcon  # noqa: F401
    from PySide6.QtWidgets import (
        QApplication, QFrame, QHBoxLayout, QLabel, QListWidget,
        QListWidgetItem, QMenu, QPushButton, QSystemTrayIcon, QTextBrowser,
        QVBoxLayout, QWidget,
    )
    PYSIDE_AVAILABLE = True
except Exception:  # pragma: no cover
    PYSIDE_AVAILABLE = False


def is_available():
    return PYSIDE_AVAILABLE


# --------------------------------------------------------------------------
# 卡片模型
# --------------------------------------------------------------------------
class CardPanelItem(object):
    """一张待呈现的卡片。"""

    def __init__(self, card_id, title, body, next_action=None,
                 workspace_key="", manifest=None, on_accept=None,
                 on_dismiss=None, on_open_vault=None):
        self.card_id = card_id
        self.title = title
        self.body = body
        self.next_action = next_action or ""
        self.workspace_key = workspace_key
        self.manifest = manifest or {}
        self.on_accept = on_accept
        self.on_dismiss = on_dismiss
        self.on_open_vault = on_open_vault

    def summary(self):
        """一行摘要（用于气泡通知）。"""
        lines = [l for l in self.body.splitlines() if l.strip()]
        text = "\n".join(lines[:2]) if lines else self.body
        if self.next_action and self.next_action not in text:
            text = (text + "\n下一步：" + self.next_action).strip()
        return text


# --------------------------------------------------------------------------
# 通知（轻量）
# --------------------------------------------------------------------------
def _card_html(item):
    """卡片 → 弹窗里的富文本 HTML（易读、带下一步高亮）。"""
    import html as _html

    def esc(text):
        return _html.escape(str(text or ""))

    lines = [l.strip() for l in (item.body or "").splitlines() if l.strip()]
    parts = []
    for line in lines:
        if "：" in line and line.startswith("恢复第一步"):
            _, _, value = line.partition("：")
            parts.append(
                '<p style="margin:10px 0 0 0; background:#eef6ff;'
                'border-left:4px solid #3d8bfd; padding:8px 10px;">'
                '<b>下一步</b><br>%s</p>' % esc(value))
        else:
            parts.append('<p style="margin:4px 0;">%s</p>' % esc(line))
    if not parts:
        parts.append('<p style="margin:4px 0;">%s</p>' % esc(item.body))
    return "".join(parts)


class Notifier(object):
    """跨平台通知。返回是否成功弹出。"""

    def __init__(self, title="Anchor"):
        self.title = title
        self._live = {}
        self._last_tray = None
        self._last_inbox = None
        # 由 daemon 注入：把状态微提醒渲染成统一浮窗
        self.popup_hook = None

    def notify(self, message, on_click=None, card_id=None, state=None):
        # 状态机微提醒：交给宿主渲染成统一风格的浮窗
        hook = getattr(self, "popup_hook", None)
        if state is not None and hook is not None:
            try:
                if hook(message, state):
                    return True
            except Exception:
                pass
        if PYSIDE_AVAILABLE:
            ok = self._notify_qt(message, on_click)
        else:
            ok = self._notify_fallback(message, on_click)
        if ok and card_id is not None:
            self._live[card_id] = {
                "tray": getattr(self, "_last_tray", None),
                "inbox": getattr(self, "_last_inbox", None),
            }
        return ok

    def clear(self, card_id):
        """卡片被处理/自动消失后，关掉对应的通知与 inbox 文件。"""
        entry = self._live.pop(card_id, None)
        if not entry:
            return
        tray = entry.get("tray")
        if tray is not None:
            try:
                tray.hide()
            except Exception:
                pass
        inbox = entry.get("inbox")
        if inbox and os.path.isfile(inbox):
            try:
                os.remove(inbox)
            except Exception:
                pass

    # ------------------------------------------------------------------
    def _notify_qt(self, message, on_click=None):
        try:
            from PySide6.QtWidgets import QApplication, QSystemTrayIcon

            app = QApplication.instance() or QApplication(sys.argv)
            tray = QSystemTrayIcon(QIcon(), app)
            tray.setToolTip(self.title)
            tray.show()
            self._last_tray = tray

            def activated(reason):
                if on_click:
                    on_click()

            tray.activated.connect(activated)
            tray.showMessage(self.title, message, QSystemTrayIcon.Information, 10000)
            return True
        except Exception as exc:
            print("[anchor] Qt 通知失败: %s" % exc)
            return self._notify_fallback(message, on_click)

    def _notify_fallback(self, message, on_click=None):
        """零依赖兜底：Windows 气泡通知 + 写入 inbox。"""
        self._write_inbox(message)
        return self._notify_windows(message)

    def _write_inbox(self, message):
        inbox = os.path.join(VAULT_DIR, "inbox")
        if not os.path.isdir(inbox):
            os.makedirs(inbox)
        path = os.path.join(inbox, "pending_%s.md" % time.strftime("%Y%m%d-%H%M%S"))
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("<!-- 未读提示，点击卡片可展开 -->\n\n%s\n" % message)
            self._last_inbox = path
        except Exception:
            pass

    def _notify_windows(self, message):
        if sys.platform != "win32":
            return False
        script = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            "[System.Windows.Forms.MessageBox]::Show(%r,"
            "'Anchor','OK','Information','Button1')" % message
        )
        try:
            subprocess.Popen(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", script],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return True
        except Exception as exc:
            print("[anchor] Windows 通知失败: %s" % exc)
            return False


# --------------------------------------------------------------------------
# 托盘面板
# --------------------------------------------------------------------------
class TrayApp(object):
    """托盘应用：常驻后台，显示待处理卡片。

    用法：
        app = TrayApp(on_accept=..., on_dismiss=...)
        app.notify_card(item)
        app.run()
    """

    def __init__(self, on_accept=None, on_dismiss=None, on_open_vault=None):
        self.on_accept = on_accept
        self.on_dismiss = on_dismiss
        self.on_open_vault = on_open_vault
        self.notifier = Notifier()
        self._tray = None
        self._cards = []
        self._panel = None

    # ------------------------------------------------------------------
    def notify_card(self, item):
        """呈现一张卡。

        item 可以是 CardPanelItem，也可以是 (text, card_id) 元组。
        """
        if isinstance(item, tuple):
            item = CardPanelItem(card_id=item[1], title="断点卡", body=item[0])
        self._cards.append(item)
        if PYSIDE_AVAILABLE:
            self._notify_qt_card(item)
        else:
            self.notifier.notify(item.summary())
        return item.card_id

    # ------------------------------------------------------------------
    def _notify_qt_card(self, item):
        try:
            from PySide6.QtWidgets import QApplication, QSystemTrayIcon

            app = QApplication.instance() or QApplication(sys.argv)
            self._tray = QSystemTrayIcon(QIcon(), app)
            self._tray.setToolTip("Anchor · 断点卡")

            menu = QMenu()
            view = QAction("查看断点卡", menu)
            view.triggered.connect(lambda: self._show_panel(item))
            accept = QAction("一键打开（继续任务）", menu)
            accept.triggered.connect(lambda: self._accept(item))
            dismiss = QAction("忽略", menu)
            dismiss.triggered.connect(lambda: self._dismiss(item))
            menu.addAction(view)
            menu.addSeparator()
            menu.addAction(accept)
            menu.addAction(dismiss)
            self._tray.setContextMenu(menu)
            self._tray.show()
            self._tray.showMessage("Anchor · 断点卡", item.summary(),
                                  QSystemTrayIcon.Information, 12000)
        except Exception as exc:
            print("[anchor] 托盘卡片失败: %s" % exc)
            self.notifier.notify(item.summary())

    # ------------------------------------------------------------------
    def _show_panel(self, item):
        """弹出轻量浮窗：卡片全文 + 三个按钮。"""
        if not PYSIDE_AVAILABLE:
            self._open_vault()
            return None
        try:
            from PySide6.QtWidgets import QApplication

            app = QApplication.instance() or QApplication(sys.argv)

            if self._panel is not None:
                self._panel.close()

            panel = QWidget()
            panel.setWindowTitle("Anchor · 断点卡")
            panel.setMinimumWidth(460)

            layout = QVBoxLayout(panel)
            layout.setSpacing(10)

            header = QLabel(item.title or "断点卡")
            font = QFont()
            font.setBold(True)
            font.setPointSize(12)
            header.setFont(font)
            layout.addWidget(header)

            body = QLabel(_card_html(item))
            body.setWordWrap(True)
            body.setTextFormat(Qt.RichText)
            body.setTextInteractionFlags(Qt.TextSelectableByMouse)
            body.setStyleSheet(
                "background:#fafafa; border:1px solid #e0e0e0;"
                "border-radius:6px; padding:12px;")
            layout.addWidget(body)

            buttons = QHBoxLayout()
            open_btn = QPushButton("一键打开")
            accept_btn = QPushButton("采纳并重建")
            dismiss_btn = QPushButton("忽略")
            vault_btn = QPushButton("查看全部卡片")

            open_btn.clicked.connect(lambda: self._accept(item))
            accept_btn.clicked.connect(lambda: self._accept(item))
            dismiss_btn.clicked.connect(lambda: self._dismiss(item))
            vault_btn.clicked.connect(self._open_vault)

            buttons.addWidget(open_btn)
            buttons.addWidget(accept_btn)
            buttons.addWidget(dismiss_btn)
            buttons.addWidget(vault_btn)
            layout.addLayout(buttons)

            panel.show()
            self._panel = panel
            return panel
        except Exception as exc:
            print("[anchor] 浮窗失败，降级为打开目录: %s" % exc)
            self._open_vault()
            return None

    # ------------------------------------------------------------------
    def _accept(self, item):
        if self.on_accept and item.card_id:
            try:
                self.on_accept(item.card_id)
            except Exception as exc:
                print("[anchor] 采纳回调失败: %s" % exc)

    def _dismiss(self, item):
        if self.on_dismiss and item.card_id:
            try:
                self.on_dismiss(item.card_id)
            except Exception as exc:
                print("[anchor] 忽略回调失败: %s" % exc)

    def _open_vault(self):
        if self.on_open_vault:
            try:
                self.on_open_vault()
                return
            except Exception:
                pass
        try:
            os.startfile(os.path.join(VAULT_DIR, "cards"))
        except Exception:
            pass

    def run(self):
        if PYSIDE_AVAILABLE:
            app = QApplication.instance() or QApplication(sys.argv)
            app.exec()
        else:
            print("[anchor] 无 GUI 环境，托盘不可用；提示会写入 vault/inbox/")


# --------------------------------------------------------------------------
# 恢复动作
# --------------------------------------------------------------------------
def run_restore_script(script_path, dry_run=False):
    """执行重建脚本。

    dry_run=True 时只打印将要执行的命令，不真跑 —— 供测试与安全审查。
    """
    if not script_path or not os.path.isfile(script_path):
        return False
    if dry_run:
        try:
            with open(script_path, "r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    stripped = line.strip()
                    if stripped and not stripped.startswith("REM"):
                        print("    %s" % stripped)
        except Exception:
            pass
        return True
    try:
        if script_path.lower().endswith(".ps1"):
            subprocess.Popen(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                 "-File", script_path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            subprocess.Popen(["cmd", "/c", script_path],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return True
    except Exception as exc:
        print("[anchor] 重建脚本执行失败: %s" % exc)
        return False
