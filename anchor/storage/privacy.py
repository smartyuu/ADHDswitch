"""隐私与数据治理：语境完整性过滤、脱敏、留存。

对应 MVP_SPEC.md §9 与 PROPOSAL.md §6：
- local-first：默认无出网
- 语境完整性：命中黑名单的片段整段剔除
- 可解释：剔除动作本身记入审计日志（只记类型，不记内容）
"""

from __future__ import print_function

import hashlib
import os
import re
import time

from ..config import as_config


class PrivacyFilter(object):
    """对事件与文本做脱敏与语境完整性过滤。"""

    def __init__(self, cfg=None):
        self.cfg = as_config(cfg)
        privacy = self.cfg.get_path("privacy", {}) or {}
        self.allow_upload = bool(privacy.get("allow_upload", False))
        self.blacklist = [str(x).lower() for x in (privacy.get("blacklist") or [])]
        patterns = privacy.get("redact_patterns") or []
        self._patterns = []
        for pattern in patterns:
            try:
                self._patterns.append(re.compile(pattern))
            except re.error:
                continue
        self.audit = []  # 最近的审计记录（只记类型，不记内容）

    # ------------------------------------------------------------------
    def is_blacklisted(self, text):
        """文本是否命中语境完整性黑名单。"""
        if not text:
            return False
        low = str(text).lower()
        for token in self.blacklist:
            if token and token in low:
                return True
        return False

    def redact(self, text):
        """对单个字符串做 token 脱敏。"""
        if not text:
            return text
        out = str(text)
        for pattern in self._patterns:
            out = pattern.sub("[REDACTED]", out)
        return out

    def redact_url(self, url):
        """剥离 URL 中的查询参数与片段（常含 token）。"""
        if not url:
            return url
        try:
            from urllib.parse import urlsplit, urlunsplit

            parts = urlsplit(url)
            if not parts.query and not parts.fragment:
                return url
            return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
        except Exception:
            return url

    def scrub_event(self, event):
        """对单个事件就地脱敏。返回是否被判定为敏感。"""
        sensitive = False
        app = event.get("app") or ""
        title = event.get("window_title") or ""
        url = event.get("url") or ""

        if self.is_blacklisted(app) or self.is_blacklisted(title) or self.is_blacklisted(url):
            sensitive = True
            event["sensitivity"] = 2
            self._audit("blacklist_hit", event.get("kind"))
            # 敏感事件不保留可识别内容
            event["window_title"] = "[sensitive]"
            if event.get("url"):
                event["url"] = "[sensitive]"
            return sensitive

        if title:
            event["window_title"] = self.redact(title)
        if url:
            event["url"] = self.redact_url(self.redact(url))
        if sensitive:
            event["sensitivity"] = 1
        return sensitive

    def scrub_events(self, events):
        for event in events:
            self.scrub_event(event)
        return events

    # ------------------------------------------------------------------
    def prepare_for_llm(self, payload, mode=None):
        """LLM 调用前的最后一道闸：若未授权出网则直接拒绝。

        **本地端点不算出网。**
        `allow_upload` 管的是「内容会不会离开这台机器」，
        而本地 Ollama / LM Studio 的内容根本不出网。
        如果这里一刀切，本地模式也会被拦下，
        卡片会静默降级成模板卡 —— A1/A2 臂拿到的就不是真卡片了。

        所以按端点性质区分：
        - mode == "local"（回环地址）→ 放行，内容不出网
        - mode == "cloud"            → 必须显式 allow_upload
        """
        if mode == "local" and self._is_loopback():
            return payload
        if not self.allow_upload:
            raise PermissionError(
                "未开启 privacy.allow_upload，拒绝任何出网调用。"
                "如需使用云端压缩，请设置 ANCHOR_ALLOW_UPLOAD=1 或在 config.yaml 中开启。"
            )
        return payload

    def _is_loopback(self):
        """LLM 端点是否指向本机回环地址。"""
        try:
            from urllib.parse import urlsplit

            base = (self.cfg.get_path("seal.llm_base_url", "") or "")
            if not base:
                base = os.environ.get("ANCHOR_LLM_BASE_URL", "") or ""
            base = base.strip()
            if not base:
                return False
            host = urlsplit(base).hostname or ""
            return host in ("127.0.0.1", "localhost", "::1", "0.0.0.0")
        except Exception:
            return False

    def _audit(self, action, kind=None):
        self.audit.append({
            "ts": time.time(),
            "action": action,
            "kind": kind,
        })
        if len(self.audit) > 500:
            self.audit = self.audit[-500:]

    def audit_summary(self):
        """按动作类型聚合的审计摘要（不含任何内容）。"""
        counts = {}
        for record in self.audit:
            counts[record["action"]] = counts.get(record["action"], 0) + 1
        return counts


def hash_title(text):
    """对标题做不可逆短哈希（留存策略降级用）。"""
    if not text:
        return None
    return "h:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
