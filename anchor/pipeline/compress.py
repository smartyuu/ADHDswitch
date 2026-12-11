"""LLM 语义压缩：把上下文包压成结构化断点卡。

**硬约束与降级兜底**（用户需求 §2）：

1. **强约束输出 Schema**
   优先让 LLM 直接输出 JSON（`current_point` / `tried` / `next_step`），
   由 `card_schema.py` 校验与截断。JSON 比 Markdown 好在：
   - 可机器校验（缺字段、超长、类型错都能检出）
   - 不受「先写一句话再写正文」这类散文污染

2. **字段截断**
   每个字段有独立字数上限，超出强行截断并记录 issue。
   截断会写进 `llm_calls.issues`，误差分析时能看到「模型老是想写长」。

3. **Schema 校验 → 自动降级**
   降级链（严格有序，每一级都产出可用卡片）：
       LLM JSON → LLM Markdown 三段式 → 纯规则模板卡
   任何一级失败都不会让实验中断。

4. **异步 + 缓存**
   LLM 调用在后台线程进行，主链路只读本地缓存。
   **切回时不做网络请求** —— 否则网络耗时就会污染 TRL 测量。
   这是本文件与 `flow.py` 配合的关键契约。

5. **完整留存调用元信息**
   每次调用记录：prompt_version、脱敏后的输入摘要、原始输出、
   耗时、是否采纳、失败原因。全部写进 `llm_calls` 表。

**为什么不用「一次性把所有事做完」**：
LLM 压缩必须发生在「你离开任务」的时刻 —— 那时上下文还在。
但 LLM 调用有网络延迟（几百 ms 到几秒），不能阻塞采集主循环，
更不能让「切回」这件事等它。所以：**离开时异步生成并落盘，
切回时直接读缓存**。
"""

from __future__ import print_function

import json
import os
import re
import time

from .card_schema import (
    CURRENT_POINT, MAX_BODY_CHARS, MAX_FIELD_CHARS, MAX_TRIED_CHARS,
    MAX_TRIED_ITEMS, NEXT_STEP, PROMPT_VERSION, TRIED,
    body_to_fields, fields_to_body_md, fields_to_payload,
    parse_llm_output, validate_and_truncate,
)

# --------------------------------------------------------------------------
# Prompt
# --------------------------------------------------------------------------
JSON_PROMPT_TEMPLATE = """你是任务断点记录器，要写一张给用户马上看的「断点卡」。

用户刚离开这个任务，稍后会回来。卡片会以弹窗形式出现，所以请用自然、简短、
像助手汇报一样的中文写，而不是术语堆砌。用户有注意力困难，因此：
- 一句话只说一件事，具体名词优先（文件名、函数名、命令、网址）；
- 不要评价、不要说教、不要鼓励语；
- 下一步必须是「立刻能做的一个动作」。

根据下面的工作轨迹摘要，只输出一个 JSON 对象，不要解释、不要 markdown 代码块：
{{"current_point": "你刚才在做什么（一句话）", "tried": ["已经做过的事1", "已经做过的事2"], "next_step": "接下来要做的第一件事"}}

硬性规则：
1. current_point 与 next_step 必填，各不超过 {max_field} 字。
2. tried 最多 {max_tried} 项，每项不超过 {max_tried_chars} 字；没有就写 []。
3. next_step 必须可立即执行，并尽量带上具体文件名/行号/命令/网址。
4. 只能写摘要中确实出现过的内容，不得编造文件或命令。
5. 若摘要信息不足：current_point 写"信息不足，先看看最近改动的文件"，
   next_step 写"打开最近修改的文件查看"。

工作轨迹摘要：
{payload}
"""

MARKDOWN_PROMPT_TEMPLATE = """你是任务断点记录器，要写一张给用户马上看的「断点卡」。
用户刚离开任务、稍后会回来，卡片会以弹窗出现。请用自然简短的中文，
像助手汇报一样写，不要术语堆砌，不要评价或鼓励语。

严格输出 Markdown，恰好三个字段，每个字段一行：
- 卡点：你刚才在做什么（一句话）
- 已尝试：已经做过的事（最多 2 项，用；分隔）
- 恢复第一步：接下来立刻能做的一个动作（含文件名/行号/命令/URL）

硬性规则：
1. 只写给定摘要中确实出现过的内容，不得编造。
2. 若信息不足，只写卡点与恢复第一步，恢复第一步写成"打开某文件并查看"。

工作轨迹摘要：
{payload}
"""

LEGACY_PROMPT_TEMPLATE = MARKDOWN_PROMPT_TEMPLATE


class CardCompressor(object):
    """上下文包 → 结构化断点卡。

    输出结构：
    {
      "body_md": "渲染给人看的三行",
      "next_action": "下一步动作",
      "fields": {"current_point":..., "tried":[...], "next_step":...},
      "granularity": "text",
      "fidelity": 0.0–1.0,
      "confidence": 0.0–1.0,
      "method": "llm:json" | "llm:markdown" | "template",
      "prompt_version": "v1.2.0",
      "issues": [...],       # 解析/截断问题
      "latency_ms": 1234,   # LLM 耗时（纯规则路径为 0）
      "degraded": False,    # 是否走了降级
      "degrade_reason": "",
    }
    """

    def __init__(self, cfg=None, privacy=None, client=None):
        from ..config import as_config
        from ..storage.privacy import PrivacyFilter

        self.cfg = as_config(cfg)
        self.privacy = privacy or PrivacyFilter(self.cfg)
        self.mode = self.cfg.get_path("seal.llm_mode", "none")
        self._client = client
        self.last_error = None
        # 最近一次 LLM 的原始输出（供误差分析）
        self.last_raw_output = ""

        self.max_field_chars = int(
            self.cfg.get_path("seal.max_field_chars", MAX_FIELD_CHARS))
        self.max_tried_items = int(
            self.cfg.get_path("seal.max_tried_items", MAX_TRIED_ITEMS))
        self.max_tried_chars = int(
            self.cfg.get_path("seal.max_tried_chars", MAX_TRIED_CHARS))

    @property
    def client(self):
        """惰性创建 LLM 客户端（避免无 LLM 配置时也去读环境变量）。"""
        if self._client is None:
            from .llm_client import LLMClient

            self._client = LLMClient(self.cfg)
        return self._client

    # ------------------------------------------------------------------
    def compress(self, pack):
        """上下文包 → 卡片 dict。**永不抛异常**。

        降级契约（规格硬要求）：
            「解析失败或无外网/关闭上传时，自动退化为
              『最近窗口标题 + 最近修改文件 + 时间戳』的纯规则卡片，
              保证实验不中断。」

        所以 PermissionError（未授权出网）**不能**往上抛 ——
        抛出去会让整张卡片消失，A1/A2 臂直接没有提示可发，
        实验直接崩。必须降级成模板卡，并把原因记进 issues。
        """
        if self.mode in ("cloud", "local"):
            try:
                result = self._llm_compress(pack)
                if result:
                    return result
            except PermissionError as exc:
                # 未授权出网 → 降级为纯规则卡片（实验不中断）
                self.last_error = exc
                print("[anchor] 未授权出网，降级为纯规则卡片: %s" % exc)
                card = self.template_card(pack)
                card["issues"] = list(card.get("issues") or []) + [
                    "upload_not_allowed"]
                card["degraded"] = True
                card["degrade_reason"] = "upload_not_allowed"
                card["latency_ms"] = 0
                return card
            except Exception as exc:
                self.last_error = exc
                print("[anchor] LLM 压缩失败，降级为模板卡: %s" % exc)
        return self.template_card(pack)

    # ------------------------------------------------------------------
    def _llm_compress(self, pack):
        """走 LLM，逐级降级。"""
        payload = json.dumps(pack, ensure_ascii=False, indent=1)
        payload = self.privacy.prepare_for_llm(payload, mode=self.mode)

        issues = []
        latency_ms = 0
        raw_output = ""

        # --- 第一级：JSON 模式 ---
        prompt = JSON_PROMPT_TEMPLATE.format(
            payload=payload,
            max_field=self.max_field_chars,
            max_tried=self.max_tried_items,
            max_tried_chars=self.max_tried_chars,
        )
        text, elapsed = self._call(prompt)
        latency_ms += elapsed
        if text:
            raw_output = text
            self.last_raw_output = text
            fields, notes = parse_llm_output(text)
            issues.extend(notes)
            if fields:
                clean, field_issues = validate_and_truncate(
                    fields, self.max_field_chars, self.max_tried_items,
                    self.max_tried_chars)
                issues.extend(field_issues)
                if clean:
                    fidelity = self._verify(clean, pack)
                    if fidelity >= self._fidelity_threshold:
                        return self._make_card(
                            clean, fidelity, "llm:json", issues, latency_ms)
                    issues.append("fidelity_below_threshold")
                    # 溯源校验没过 → 试第二级
                    if self.mode == "cloud":
                        strict = prompt + (
                            "\n\n再次强调：只写摘要中确实出现过的内容，"
                            "文件名与命令必须逐字来自摘要。\n")
                        text2, elapsed2 = self._call(strict)
                        latency_ms += elapsed2
                        if text2:
                            fields2, notes2 = parse_llm_output(text2)
                            issues.extend(notes2)
                            if fields2:
                                clean2, fi2 = validate_and_truncate(
                                    fields2, self.max_field_chars,
                                    self.max_tried_items, self.max_tried_chars)
                                issues.extend(fi2)
                                if clean2:
                                    fidelity2 = self._verify(clean2, pack)
                                    if fidelity2 >= self._fidelity_threshold:
                                        return self._make_card(
                                            clean2, fidelity2, "llm:json",
                                            issues, latency_ms)
                    # LLM 路径彻底失败 → 降级到模板卡
                    card = self.template_card(pack)
                    card["issues"] = issues
                    card["latency_ms"] = latency_ms
                    card["degraded"] = True
                    card["degrade_reason"] = "llm_fidelity_failed"
                    card["raw_output"] = raw_output
                    return card

        # --- 第二级：Markdown 三段式 ---
        md_prompt = MARKDOWN_PROMPT_TEMPLATE.format(payload=payload)
        text, elapsed = self._call(md_prompt)
        latency_ms += elapsed
        if text:
            if not raw_output:
                raw_output = text
                self.last_raw_output = text
            fields, notes = parse_llm_output(text)
            issues.extend(notes)
            if fields:
                clean, field_issues = validate_and_truncate(
                    fields, self.max_field_chars, self.max_tried_items,
                    self.max_tried_chars)
                issues.extend(field_issues)
                if clean:
                    fidelity = self._verify(clean, pack)
                    if fidelity >= self._fidelity_threshold:
                        return self._make_card(
                            clean, fidelity, "llm:markdown", issues, latency_ms)

        # --- 全部 LLM 路径失败 → 纯规则模板卡 ---
        card = self.template_card(pack)
        card["issues"] = issues
        card["latency_ms"] = latency_ms
        card["degraded"] = True
        card["degrade_reason"] = "llm_unavailable_or_unparseable"
        card["raw_output"] = raw_output
        return card

    @property
    def _fidelity_threshold(self):
        return float(self.cfg.get_path("seal.fidelity_threshold", 0.5))

    def _call(self, prompt):
        """调用 LLM，返回 (text, elapsed_ms)。失败返回 (None, 0)。"""
        from .llm_client import LLMError

        started = time.time()
        try:
            if self.mode == "cloud":
                text = self.client.complete(prompt, max_tokens=400)
            elif self.mode == "local":
                text = self._call_local(prompt)
            else:
                return None, 0
        except LLMError as exc:
            self.last_error = exc
            print("[anchor] LLM 调用失败: %s" % exc)
            return None, int((time.time() - started) * 1000)
        except Exception as exc:
            self.last_error = exc
            print("[anchor] LLM 调用异常: %s" % exc)
            return None, int((time.time() - started) * 1000)
        elapsed = int((time.time() - started) * 1000)
        return text, elapsed

    def _call_local(self, prompt):
        """调用本地端点（Ollama 等 OpenAI 兼容服务）。"""
        from .llm_client import LLMClient

        client = self._client
        if client is None or "localhost" not in client.base_url:
            client = LLMClient(self.cfg, shape="openai")
            client.base_url = (self.cfg.get_path("seal.llm_base_url", "")
                               or "http://localhost:11434/v1").rstrip("/")
            client.model = self.cfg.get_path("seal.llm_model", "qwen2.5:7b")
            client.timeout = 120
            self._client = client
        return client.complete(prompt, shape="openai", max_tokens=400)

    # ------------------------------------------------------------------
    def _make_card(self, fields, fidelity, method, issues, latency_ms):
        """组装最终卡片。"""
        fields = dict(fields)
        # 三段固定结构：即使 LLM 没给「已尝试」也要保留这一段。
        # 与模板卡路径保持一致 —— 卡片是固定 schema，
        # 字段缺失会让下游解析与统计口径不一致。
        if not fields.get(TRIED):
            fields[TRIED] = ["无记录"]
        body = fields_to_body_md(fields)
        if len(body) > MAX_BODY_CHARS:
            # 正文过长 → 再截一轮（保证展示时不超过三行）
            issues.append("body_too_long")
            fields = dict(fields)
            fields[TRIED] = (fields.get(TRIED) or [])[:1]
            body = fields_to_body_md(fields)
            if len(body) > MAX_BODY_CHARS:
                fields[CURRENT_POINT] = fields.get(CURRENT_POINT, "")[:60]
                fields[NEXT_STEP] = fields.get(NEXT_STEP, "")[:60]
                body = fields_to_body_md(fields)
        return {
            "body_md": body,
            "next_action": fields.get(NEXT_STEP, ""),
            "fields": fields_to_payload(fields),
            "granularity": "text",
            "fidelity": fidelity,
            "confidence": min(1.0, fidelity),
            "method": method,
            "prompt_version": PROMPT_VERSION,
            "issues": issues,
            "latency_ms": latency_ms,
            "degraded": False,
            "degrade_reason": "",
        }

    # ------------------------------------------------------------------
    def _verify(self, fields, pack):
        """溯源校验：卡片中的文件名 / URL 是否出现在上下文包中。返回 0–1 保真度。

        这是防幻觉的最后一道闸门 —— LLM 很容易编造一个看起来合理的文件名。
        """
        text = " ".join([
            str(fields.get(CURRENT_POINT) or ""),
            " ".join(fields.get(TRIED) or []),
            str(fields.get(NEXT_STEP) or ""),
        ])
        if not text.strip():
            return 0.0

        corpus = json.dumps(pack, ensure_ascii=False).lower()
        tokens = set(re.findall(r"[A-Za-z0-9_\-]{3,}\.[A-Za-z0-9]{1,6}", text))
        tokens |= set(re.findall(r"https?://[^\s，。；）)]+", text))
        tokens |= set(re.findall(r"[A-Za-z0-9_\-]{4,}", text))
        tokens = set(t for t in tokens if t.lower() not in ("http", "https", "the"))

        if not tokens:
            return 0.5  # 没有可验证的具体断言，给中性分

        hit = 0
        for token in tokens:
            if token.lower() in corpus:
                hit += 1
        return max(0.0, min(1.0, float(hit) / float(len(tokens))))

    # ------------------------------------------------------------------
    def template_card(self, pack):
        """纯规则模板卡（无 LLM 时的确定性降级路径）。

        严格对应用户需求：「自动退化为『最近窗口标题 + 最近修改文件 + 时间戳』的纯规则卡片」。
        """
        files = pack.get("files") or []
        voice = pack.get("voice_notes") or []
        editor = pack.get("editor") or {}
        git = pack.get("git") or {}
        app_seq = pack.get("app_sequence") or []

        # --- 卡点 ---
        point = ""
        if voice and voice[-1].get("text"):
            point = str(voice[-1]["text"])[:self.max_field_chars]
        elif files:
            point = "在 %s 上进行中" % files[0].get("basename", "未知文件")
        elif app_seq:
            point = "在 %s 上进行中" % app_seq[-1].get("app", "未知应用")
        else:
            point = "信息不足"

        # --- 已尝试 ---
        attempts = []
        if git.get("commits"):
            subject = (git["commits"][-1].get("subject") or "")[:40]
            if subject:
                attempts.append("提交 %s" % subject)
        if git.get("uncommitted"):
            attempts.append("修改了 %d 个文件"
                            % (git["uncommitted"].get("count") or 0))
        if len(files) > 1:
            attempts.append("触碰 %d 个文件" % len(files))
        if not attempts and app_seq:
            attempts.append("最近使用 %s" % app_seq[-1].get("app", ""))

        # --- 恢复第一步 ---
        if editor.get("path"):
            location = editor["path"]
            if editor.get("line"):
                location += " 第 %s 行" % editor["line"]
            step = "打开 %s" % location
        elif files:
            step = "打开 %s" % files[0].get("path", "")
        elif app_seq:
            step = "回到 %s" % app_seq[-1].get("app", "上次的工作区")
        else:
            step = "回到上次的工作区"

        fields = {
            CURRENT_POINT: point[:self.max_field_chars],
            TRIED: [a[:self.max_tried_chars] for a in attempts[:self.max_tried_items]],
            NEXT_STEP: step[:self.max_field_chars],
        }
        # 三段固定结构：即使没有尝试记录也要保留「已尝试」这一段
        # （卡片是固定 schema，字段缺失会让下游解析与统计口径不一致）
        if not fields[TRIED]:
            fields[TRIED] = ["无记录"]
        body = fields_to_body_md(fields)
        return {
            "body_md": body,
            "next_action": fields[NEXT_STEP],
            "fields": fields_to_payload(fields),
            "granularity": "text",
            "fidelity": 0.5,
            "confidence": 0.4,
            "method": "template",
            "prompt_version": PROMPT_VERSION,
            "issues": ["degraded_to_template"],
            "latency_ms": 0,
            "degraded": True,
            "degrade_reason": "llm_unavailable_or_unparseable",
        }
