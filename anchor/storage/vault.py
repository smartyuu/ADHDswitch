"""卡片存储（Markdown vault）与 N3 重建脚本生成。

为什么用 Markdown 而不只用数据库：
- 人能读、能手改、能被 Obsidian 消费（符合 PKM 场景）。
- 卡片里的每一行都要能被用户核对与删除（隐私要求）。
- 数据库只是索引，Markdown 是真相来源。

重建脚本：生成 .cmd / .ps1，用户可审查后再执行 —— 避免「AI 自动执行任意命令」的观感。
"""

from __future__ import print_function

import json
import os
import re
import time

from ..config import VAULT_DIR


def _safe_name(text, max_len=60):
    """把任意文本转成安全的文件名。"""
    if not text:
        return "card"
    cleaned = re.sub(r"[^\w\-\u4e00-\u9fff]+", "_", str(text)).strip("_")
    return (cleaned or "card")[:max_len]


class CardVault(object):
    """断点卡的 Markdown 存储。"""

    def __init__(self, vault_dir=None):
        self.vault_dir = vault_dir or VAULT_DIR
        self.cards_dir = os.path.join(self.vault_dir, "cards")
        if not os.path.isdir(self.cards_dir):
            os.makedirs(self.cards_dir)

    # ------------------------------------------------------------------
    def write(self, card, card_id=None):
        """写入卡片 Markdown，返回文件路径。"""
        created = card.get("created_at") or time.time()
        title = self._title(card)
        filename = "%s_%s.md" % (
            time.strftime("%Y%m%d-%H%M%S", time.localtime(created)),
            _safe_name(title),
        )
        path = os.path.join(self.cards_dir, filename)

        lines = []
        lines.append("---")
        lines.append("created: %s" % time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(created)))
        lines.append("workspace: %s" % card.get("workspace_key", ""))
        lines.append("granularity: %s" % card.get("granularity", "text"))
        lines.append("fidelity: %s" % card.get("fidelity"))
        lines.append("method: %s" % card.get("method", ""))
        if card_id:
            lines.append("card_id: %s" % card_id)
        lines.append("---")
        lines.append("")
        lines.append("## %s" % title)
        lines.append("")
        lines.append(card.get("body_md", ""))
        lines.append("")
        lines.append("### 重建清单")
        lines.append("")
        manifest = card.get("restore_manifest") or {}
        files = manifest.get("files") or []
        if files:
            for item in files:
                location = item.get("path", "")
                if item.get("line"):
                    location += ":%s" % item["line"]
                lines.append("- [ ] `%s`" % location)
        for url in manifest.get("urls") or []:
            lines.append("- [ ] %s" % url)
        if not files and not manifest.get("urls"):
            lines.append("- （无）")
        lines.append("")
        lines.append("---")
        lines.append("")
        lines.append("<!-- 该卡片由 Anchor 自动生成。所有断言均可溯源至本地日志。 -->")
        lines.append("<!-- 溯源事件 ID：%s -->" % json.dumps(
            (card.get("evidence") or [])[:40], ensure_ascii=False))

        with open(path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines))
        return path

    def _title(self, card):
        next_action = card.get("next_action") or ""
        if next_action:
            return next_action[:60]
        body = card.get("body_md") or ""
        for line in body.splitlines():
            if "卡点" in line:
                return line.split("：", 1)[-1].strip()[:60]
        return "断点卡"

    # ------------------------------------------------------------------
    def list_cards(self, limit=50):
        """列出卡片文件（按修改时间倒序）。"""
        if not os.path.isdir(self.cards_dir):
            return []
        files = []
        for name in os.listdir(self.cards_dir):
            if not name.endswith(".md"):
                continue
            full = os.path.join(self.cards_dir, name)
            try:
                files.append((os.path.getmtime(full), full))
            except OSError:
                continue
        files.sort(reverse=True)
        return [path for _, path in files[:limit]]

    def read_card(self, path):
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()

    def delete_card(self, path):
        try:
            os.remove(path)
            return True
        except OSError:
            return False


class RestoreScriptBuilder(object):
    """根据重建清单生成可审查的恢复脚本。"""

    def __init__(self, script_dir=None):
        self.script_dir = script_dir or os.path.join(VAULT_DIR, "restore_scripts")
        if not os.path.isdir(self.script_dir):
            os.makedirs(self.script_dir)

    def _detect_editor(self):
        """探测可用的编辑器 CLI：cursor > code > subl，找不到则返回空。"""
        import shutil

        for name in ("cursor", "code", "code-insiders", "subl"):
            if shutil.which(name):
                return name
        return ""

    def build(self, manifest, card_id=None, app_hint=None):
        """生成 .cmd 脚本，返回路径。"""
        files = manifest.get("files") or []
        urls = manifest.get("urls") or []
        dirs = manifest.get("dirs") or []
        focus = manifest.get("focus") or {}

        stamp = time.strftime("%Y%m%d-%H%M%S")
        path = os.path.join(self.script_dir, "restore_%s.cmd" % stamp)
        editor_cmd = os.environ.get("ANCHOR_EDITOR_CMD") or self._detect_editor()

        lines = [
            "@echo off",
            "REM ============================================================",
            "REM Anchor 工作区重建脚本（自动生成，可自由修改后再执行）",
            "REM 生成时间: %s" % time.strftime("%Y-%m-%d %H:%M:%S"),
            "REM 卡片: %s" % (card_id or "-"),
            "REM 说明: 仅打开文件/目录/网址，不做任何网络上传或内容修改",
            "REM ============================================================",
            "",
        ]

        if focus.get("path"):
            lines.append("REM [焦点] %s" % focus["path"])
            if focus.get("line"):
                lines.append("REM [行号] %s" % focus["line"])
            lines.append("")

        if files:
            lines.append("REM --- 打开文件 ---")
            for item in files:
                target = item.get("path")
                if not target:
                    continue
                line = item.get("line")
                app = (item.get("open_with") or app_hint or "").lower()
                if editor_cmd and ("code" in app or "cursor" in app) and line:
                    lines.append('start "" "%s" --goto "%s:%s"' % (editor_cmd, target, line))
                elif editor_cmd and ("code" in app or "cursor" in app):
                    lines.append('start "" "%s" "%s"' % (editor_cmd, target))
                else:
                    lines.append('start "" "%s"' % target)
            lines.append("")

        if dirs:
            lines.append("REM --- 打开目录 ---")
            for directory in dirs:
                lines.append('explorer "%s"' % directory)
            lines.append("")

        if urls:
            lines.append("REM --- 打开网址 ---")
            for url in urls:
                lines.append('start "" "%s"' % url)
            lines.append("")

        if not (files or urls or dirs):
            lines.append("REM (重建清单为空)")
            lines.append("")

        lines.append("echo 重建完成。")
        lines.append("")

        with open(path, "w", encoding="utf-8", errors="replace") as handle:
            handle.write("\n".join(lines))
        return path

    def build_powershell(self, manifest, card_id=None):
        """生成 .ps1 脚本（支持 VS Code 光标定位更精确）。"""
        files = manifest.get("files") or []
        urls = manifest.get("urls") or []
        stamp = time.strftime("%Y%m%d-%H%M%S")
        path = os.path.join(self.script_dir, "restore_%s.ps1" % stamp)

        lines = [
            "# Anchor 工作区重建脚本（自动生成，可自由修改后再执行）",
            "# 生成时间: %s" % time.strftime("%Y-%m-%d %H:%M:%S"),
            "# 卡片: %s" % (card_id or "-"),
            "",
            "$ErrorActionPreference = 'SilentlyContinue'",
            "",
        ]
        for item in files:
            path_value = item.get("path")
            if not path_value:
                continue
            line = item.get("line")
            if line:
                lines.append(
                    "Start-Process code -ArgumentList '--goto', '%s:%s'"
                    % (path_value.replace("'", "''"), line))
            else:
                lines.append(
                    "Start-Process code -ArgumentList '%s'" % path_value.replace("'", "''"))
        for url in urls:
            lines.append("Start-Process '%s'" % url.replace("'", "''"))
        if not (files or urls):
            lines.append("# (重建清单为空)")
        lines.append("")
        lines.append("Write-Host '重建完成。'")
        lines.append("")

        with open(path, "w", encoding="utf-8", errors="replace") as handle:
            handle.write("\n".join(lines))
        return path
