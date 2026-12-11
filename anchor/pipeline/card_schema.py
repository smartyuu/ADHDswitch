"""断点卡的结构化 Schema —— 硬约束、字段截断、可校验。

这是「接入 LLM 时加上硬约束与降级兜底」的核心实现。

**为什么需要独立的 Schema 层**

LLM 输出是不可靠的：会编造文件名、会超长、会漏字段、会输出散文而不是结构。
如果这些直接流到用户面前，这个系统的可信度就没了。

所以这里定义一个**封闭的结构**：

    {
      "current_point": "正在解决的具体问题",      # 必填，≤ N 字
      "tried":        ["已尝试 1", "已尝试 2"],    # 可选，≤ K 项，每项 ≤ M 字
      "next_step":    "一个可立即执行的动作",       # 必填，≤ N 字
    }

**四道防线**（按顺序）：
1. **Prompt 约束** —— 明确告知 JSON 格式与长度上限
2. **解析容错** —— 从任意输出里抽出 JSON（容忍 markdown 包裹、解释性前言）
3. **字段截断** —— 超长强行截断并标记 `truncated`
4. **Schema 校验** —— 必填缺失则降级；额外字段丢弃

**降级链**（严格有序，每一级都产出可用卡片）：
    LLM JSON  →  LLM Markdown 三段式  →  纯规则模板卡

对应 MVP_SPEC.md §4.3 与用户需求「字段截断与 Schema 校验」。

**prompt_version 的意义**：卡片是缓存的、可复现的。记录用了哪个版本的 prompt，
才能在后续实验里比较「换 prompt 之后卡片质量有没有变化」。
"""

from __future__ import print_function

import json
import re

# 卡片字段的规范名（英文，用于存储与 API）
CURRENT_POINT = "current_point"
TRIED = "tried"
NEXT_STEP = "next_step"

REQUIRED_FIELDS = (CURRENT_POINT, NEXT_STEP)
OPTIONAL_FIELDS = (TRIED,)
ALL_FIELDS = (CURRENT_POINT, TRIED, NEXT_STEP)

# prompt 版本 —— 改动 prompt 时必须 +1，否则误差分析无法归因
PROMPT_VERSION = "v1.3.0"

# 各字段的字数上限（超出即截断）
MAX_FIELD_CHARS = 90
MAX_TRIED_ITEMS = 3
MAX_TRIED_CHARS = 60

# 正文（渲染给人看的）总长上限
MAX_BODY_CHARS = 260


class CardSchemaError(Exception):
    """卡片结构不合法（且无法修复）。"""


# --------------------------------------------------------------------------
# 解析
# --------------------------------------------------------------------------
def parse_llm_output(text):
    """从 LLM 输出中解析出结构化卡片。

    返回 (fields, notes) 或 (None, notes)。
    notes 记录解析过程中的问题，用于误差分析。
    """
    notes = []
    if not text:
        return None, ["empty_output"]

    raw = str(text).strip()

    # --- 第一优先：纯 JSON 或 JSON 包裹在 markdown 里 ---
    fields = _try_json(raw, notes)
    if fields:
        return fields, notes

    # --- 第二优先：三段式 Markdown（兼容旧版 prompt 与降级路径）---
    fields = _try_markdown(raw, notes)
    if fields:
        return fields, notes

    notes.append("unparseable")
    return None, notes


def _try_json(raw, notes):
    """尝试按 JSON 解析。"""
    candidates = [raw]

    # 去掉 ```json ... ``` 包裹
    fenced = re.search(r"```(?:json)?\s*(.+?)```", raw, re.S)
    if fenced:
        candidates.append(fenced.group(1).strip())

    # 抽出第一个 {...} 块（容忍前言与后记）
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        candidates.append(raw[start:end + 1])

    for candidate in candidates:
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except Exception:
            continue
        if isinstance(data, dict):
            normalized = normalize_fields(data)
            if normalized:
                notes.append("json")
                return normalized
    return None


def _try_markdown(raw, notes):
    """尝试按三段式 Markdown 解析（卡点 / 已尝试 / 恢复第一步）。

    要容忍这些写法：
        卡点：xxx
        - 卡点：xxx
        - **卡点**：xxx
        **卡点**: xxx
        ### 卡点：xxx
    """
    mapping = {
        "卡点（刚才）": CURRENT_POINT,
        "恢复第一步（下一步）": NEXT_STEP,
        "卡点": CURRENT_POINT,
        "当前进度": CURRENT_POINT,
        "已尝试": TRIED,
        "尝试过": TRIED,
        "恢复第一步": NEXT_STEP,
        "下一步": NEXT_STEP,
    }
    fields = {}
    tried = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        # 剥掉列表符号、标题符号、加粗标记
        line = re.sub(r"^[-*+\d.\s]+", "", line)
        line = line.strip()
        line = line.replace("**", "").replace("__", "").strip()
        if not line:
            continue
        for label, key in mapping.items():
            if line.startswith(label):
                value = line[len(label):].lstrip("：:").strip()
                value = re.sub(r"^[-*]\s*", "", value).strip()
                if not value:
                    break
                if key == TRIED:
                    # 支持顿号/分号分隔的多项
                    for piece in re.split(r"[；;、]", value):
                        piece = piece.strip()
                        if piece:
                            tried.append(piece)
                else:
                    fields[key] = value
                break
    if not fields:
        return None
    if tried:
        fields[TRIED] = tried
    normalized = normalize_fields(fields)
    if normalized:
        notes.append("markdown")
        return normalized
    return None


def normalize_fields(data):
    """规范化字段：补齐必需项、丢弃未知项、类型纠正。"""
    if not isinstance(data, dict):
        return None

    out = {}

    # current_point
    point = _as_text(data.get(CURRENT_POINT) or data.get("card_point")
                     or data.get("卡点"))
    if point:
        out[CURRENT_POINT] = point

    # next_step
    step = _as_text(data.get(NEXT_STEP) or data.get("next_action")
                    or data.get("恢复第一步") or data.get("下一步"))
    if step:
        out[NEXT_STEP] = step

    # tried
    tried_raw = data.get(TRIED) or data.get("attempts") or data.get("已尝试")
    tried = _as_list(tried_raw)
    if tried:
        out[TRIED] = tried

    if CURRENT_POINT not in out and NEXT_STEP not in out:
        return None
    return out


def _as_text(value):
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = "；".join(str(v) for v in value if v)
    text = " ".join(str(value).split())
    return text.strip()


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, str):
        pieces = re.split(r"[；;]", value)
        return [p.strip() for p in pieces if p.strip()]
    if isinstance(value, (list, tuple)):
        return [_as_text(v) for v in value if _as_text(v)]
    return [_as_text(value)]


# --------------------------------------------------------------------------
# 校验与截断
# --------------------------------------------------------------------------
def validate_and_truncate(fields, max_field_chars=MAX_FIELD_CHARS,
                          max_tried_items=MAX_TRIED_ITEMS,
                          max_tried_chars=MAX_TRIED_CHARS):
    """校验必填项并截断超长字段。

    返回 (clean_fields, issues)。issues 记录每个被截断的字段，
    写入 llm_calls 供误差分析。
    """
    issues = []
    if not fields:
        return None, ["no_fields", "no_required_field"]

    clean = {}

    # --- 必填：current_point ---
    point = fields.get(CURRENT_POINT, "")
    if not point:
        issues.append("missing_current_point")
    else:
        if len(point) > max_field_chars:
            issues.append("truncated_current_point")
            point = point[:max_field_chars].rstrip() + "…"
        clean[CURRENT_POINT] = point

    # --- 必填：next_step ---
    step = fields.get(NEXT_STEP, "")
    if not step:
        issues.append("missing_next_step")
    else:
        if len(step) > max_field_chars:
            issues.append("truncated_next_step")
            step = step[:max_field_chars].rstrip() + "…"
        clean[NEXT_STEP] = step

    # --- 可选：tried ---
    tried = fields.get(TRIED) or []
    if len(tried) > max_tried_items:
        issues.append("dropped_tried_items")
    clipped = []
    for item in tried[:max_tried_items]:
        item = str(item).strip()
        if len(item) > max_tried_chars:
            issues.append("truncated_tried_item")
            item = item[:max_tried_chars].rstrip() + "…"
        if item:
            clipped.append(item)
    if clipped:
        clean[TRIED] = clipped

    # 两个必填都没有 → 不可用
    if CURRENT_POINT not in clean and NEXT_STEP not in clean:
        return None, issues + ["no_required_field"]

    return clean, issues


def fields_to_body_md(fields):
    """结构化字段 → 渲染给人看的 Markdown 正文。"""
    if not fields:
        return ""
    lines = []
    point = fields.get(CURRENT_POINT)
    if point:
        lines.append("卡点（刚才）：%s" % point)
    tried = fields.get(TRIED) or []
    if tried:
        lines.append("已尝试：%s" % "；".join(tried))
    step = fields.get(NEXT_STEP)
    if step:
        lines.append("恢复第一步（下一步）：%s" % step)
    return "\n".join(lines)


def body_to_fields(body_md, next_action=None):
    """从渲染后的 Markdown 反解出结构化字段（用于模板卡与旧卡片）。"""
    if not body_md:
        return None
    parsed, _notes = parse_llm_output(body_md)
    if parsed:
        if next_action and NEXT_STEP not in parsed:
            parsed[NEXT_STEP] = next_action
        return parsed
    return None


def fields_to_payload(fields):
    """结构化字段 → 可直接存进 JSON 列的 dict。"""
    if not fields:
        return {}
    return {
        CURRENT_POINT: fields.get(CURRENT_POINT, ""),
        TRIED: fields.get(TRIED) or [],
        NEXT_STEP: fields.get(NEXT_STEP, ""),
    }
