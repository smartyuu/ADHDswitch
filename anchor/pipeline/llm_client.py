"""LLM 客户端：统一的 Anthropic / OpenAI 兼容调用。

设计要点：
1. **端点形态自动识别** —— 同一个 base url 下尝试 Anthropic 与 OpenAI 两种，
   记住成功的那个（见 `scripts/llm_matrix.py` 的诊断结论）。
2. **尊重 Anthropic 官方环境变量** —— `ANTHROPIC_BASE_URL` / `ANTHROPIC_AUTH_TOKEN` /
   `ANTHROPIC_API_KEY`，这样 Claude Code、Anthropic SDK 生态的现有配置可以直接复用。
3. **失败可诊断** —— 区分认证失败(401/403)、模型不可用(404)、上游不可用(502)、
   账号池耗尽(403 exhausted)、限流(429)，给出不同的建议。
4. **不打印 token** —— 所有错误信息都经过脱敏。

依据 THEORY.md：本模块是「N1 语义压缩」与「N2 语义判别」共用的推理后端。
"""

from __future__ import print_function

import json
import os
import re
import urllib.error
import urllib.request

# 端点形态
SHAPE_ANTHROPIC = "anthropic"
SHAPE_OPENAI = "openai"
SHAPE_NONE = "none"


class LLMError(Exception):
    """带分类的 LLM 调用错误。"""

    def __init__(self, message, category="unknown", status=None, hint=None):
        Exception.__init__(self, message)
        self.message = message
        self.category = category
        self.status = status
        self.hint = hint

    def __str__(self):
        text = "[%s] %s" % (self.category, self.message)
        if self.hint:
            text += "\n       建议: %s" % self.hint
        return text


def classify_error(status, body):
    """把 HTTP 状态 + 响应体映射成 (category, hint)。"""
    text = ""
    try:
        data = json.loads(body)
        err = data.get("error") or {}
        text = str(err.get("message") or data.get("message") or "")
    except Exception:
        text = str(body)
    low = text.lower()

    if status in (401,):
        return ("auth_failed", "检查 API key / auth token 是否正确、是否已过期")
    if status == 403:
        if "exhausted" in low or "quota" in low:
            return ("pool_exhausted",
                    "服务端账号池耗尽或额度用尽 —— 联系供应商充值/换节点，或改用其他端点")
        return ("auth_forbidden",
                "权限不足：key 无权访问该模型，或上游账号被封禁")
    if status == 404:
        if "not available" in low or "model_not_found" in low:
            return ("model_unavailable",
                    "模型名不存在或未开通 —— 用 GET /v1/models 查看可用列表")
        return ("not_found", "路径不存在 —— 检查 base url 是否需要 /v1 前缀")
    if status == 429:
        return ("rate_limited", "触发限流 —— 退避重试或降低并发")
    if status == 502:
        return ("upstream_unavailable",
                "上游服务不可用/被拒（502）—— 多为供应商侧账号问题，重试或换节点")
    if status == 503:
        return ("overloaded", "服务过载 —— 稍后重试")
    if status is None:
        return ("network", "网络不可达 —— 检查代理、防火墙、域名解析")
    return ("http_%s" % status, "查看原始响应排查")


class LLMClient(object):
    """统一的 LLM 调用封装。"""

    def __init__(self, cfg=None, shape=None, model=None, timeout=None):
        from ..config import as_config

        self.cfg = as_config(cfg)
        seal_cfg = self.cfg.get_path("seal", {}) or {}

        # 端点解析：显式配置 > 环境变量
        self.base_url = (
            seal_cfg.get("llm_base_url")
            or os.environ.get("ANTHROPIC_BASE_URL")
            or os.environ.get("ANCHOR_LLM_BASE_URL")
            or ""
        ).rstrip("/")

        # 去掉结尾的 /v1 —— 本客户端自己会拼 /v1/messages 与 /v1/models。
        # 用户在配置里写 ".../v1"（Ollama 文档的写法）时，
        # 不去重就会变成 /v1/v1/messages → 404，且很难看出原因。
        if self.base_url.endswith("/v1"):
            self.base_url = self.base_url[:-len("/v1")].rstrip("/")

        key_env = seal_cfg.get("llm_api_key_env", "ANCHOR_LLM_API_KEY")
        self.api_key = (
            os.environ.get(key_env)
            or os.environ.get("ANTHROPIC_AUTH_TOKEN")
            or os.environ.get("ANTHROPIC_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or self._read_key_file()
            or ""
        )

        self.model = (
            model
            or seal_cfg.get("llm_model")
            or os.environ.get("ANCHOR_LLM_MODEL")
            or "claude-sonnet-5-5"
        )

        # 端点形态：auto（默认，按 anthropic→openai 顺序试探）
        # / openai / anthropic。有些网关两种形态都支持，但只有 OpenAI 形态
        # 接受 `thinking` 开关 —— 对带 reasoning 的模型（deepseek/glm/qwen）
        # 这是掐掉思考 token、压延迟与成本的关键。
        shape_pref = (
            seal_cfg.get("llm_shape")
            or os.environ.get("ANCHOR_LLM_SHAPE")
            or "auto"
        ).lower()

        # 关闭 reasoning：仅对已知会思考的模型族生效，
        # 因为 `thinking` 字段对普通模型（如 gpt-4o-mini）会直接 400。
        self.disable_thinking = bool(
            seal_cfg.get("llm_disable_thinking", True))

        # ------------------------------------------------------------------
        self.timeout = timeout or float(seal_cfg.get("llm_timeout_sec", 30))
        if shape_pref in (SHAPE_OPENAI, SHAPE_ANTHROPIC):
            self.shape = shape_pref
        else:
            self.shape = shape or SHAPE_NONE
        self._available_models = None
        self._temp_restricted = None
        self._temp_restricted_model = None

    # ------------------------------------------------------------------
    def resolve_model(self):
        """若配置的模型不在端点列表里，自动挑一个可用的。

        中转站的模型 id 常带版本后缀（如 claude-sonnet-5-5），
        硬编码很容易对不上 —— 这里做一次自动对齐。
        """
        if self._available_models is None:
            self._available_models = self.list_models()
        models = self._available_models
        if not models:
            return self.model
        if self.model in models:
            return self.model
        # 优先找同前缀的（claude-sonnet-* ← claude-sonnet-5）
        prefix = self.model.rsplit("-", 1)[0]
        candidates = [m for m in models if m.startswith(prefix)]
        if candidates:
            chosen = sorted(candidates)[0]
            print("[anchor] 模型 '%s' 不可用，自动改用 '%s'" % (self.model, chosen))
            self.model = chosen
            return chosen
        # 其次找 sonnet/haiku 级别
        for keyword in ("sonnet", "haiku"):
            candidates = [m for m in models if keyword in m.lower()]
            if candidates:
                chosen = sorted(candidates)[0]
                print("[anchor] 模型 '%s' 不可用，自动改用 '%s'" % (self.model, chosen))
                self.model = chosen
                return chosen
        return self.model

    @property
    def available(self):
        return bool(self.base_url and self.api_key)

    def _headers(self, shape):
        if shape == SHAPE_ANTHROPIC:
            return {
                "Content-Type": "application/json",
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
                # 部分中转站同时接受 Bearer
                "Authorization": "Bearer %s" % self.api_key,
            }
        return {
            "Content-Type": "application/json",
            "Authorization": "Bearer %s" % self.api_key,
        }

    def _url(self, shape):
        if shape == SHAPE_ANTHROPIC:
            return self.base_url + "/v1/messages"
        return self.base_url + "/v1/chat/completions"

    def _payload(self, shape, prompt, system=None, max_tokens=400, temperature=0.2):
        messages = [{"role": "user", "content": prompt}]
        if shape == SHAPE_ANTHROPIC:
            payload = {
                "model": self.model,
                "max_tokens": max_tokens,
                "messages": messages,
            }
            if system:
                payload["system"] = system
        else:
            payload = {
                "model": self.model,
                "max_tokens": max_tokens,
                "messages": messages,
            }
            if system:
                payload["messages"] = ([{"role": "system", "content": system}]
                                       + messages)
        # 关闭 reasoning：带思考的模型（deepseek / glm / qwen 系）
        # 默认会烧掉大量 reasoning token —— 既拖慢延迟又推高成本，
        # 而断点卡是「抽取式」任务，不需要思考。
        # 注意：对不支持该字段的模型（如 gpt-4o-mini）传 thinking 会直接 400，
        # 所以只对已知会思考的模型族下发。
        if (shape == SHAPE_OPENAI and self.disable_thinking
                and self._supports_thinking_switch()):
            # `thinking` 是部分网关的自定义字段；Qwen 系走 vLLM/SGLang
            # 部署时只认 chat_template_kwargs.enable_thinking。两个都发，
            # 不认的那个字段会被服务端忽略（实测 openhub 网关即如此）。
            payload["thinking"] = {"type": "disabled"}
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        # 某些新模型（如 claude-sonnet-5-x）只接受默认 temperature，
        # 传了反而 400。默认不传，需要时由调用方显式开启。
        if temperature is not None and not self._default_temperature_only():
            payload["temperature"] = temperature
        return payload

    def _read_key_file(self):
        """从本地密钥文件读取 API key。

        为什么不直接把 key 写进 config.yaml —— 那个文件是 **git 跟踪**的，
        key 一旦提交就等于公开泄露。密钥单独放
        `~/.anchor/llm_key`（用户目录，不进版本库），优先级低于环境变量。
        """
        import os as _os

        path = _os.path.join(_os.path.expanduser("~"), ".anchor", "llm_key")
        try:
            if _os.path.exists(path):
                with open(path, "r", encoding="utf-8") as handle:
                    key = handle.read().strip()
                return key
        except Exception:
            pass
        return ""

    def _supports_thinking_switch(self):
        """该模型是否需要 `thinking: {type: disabled}` 才不产生 reasoning token。

        只对已知会思考的模型族下发 —— 其它模型收到这个字段会 400。
        """
        name = (self.model or "").lower()
        if "deepseek" in name or "glm" in name or "qwen" in name:
            return True
        return False

    def _default_temperature_only(self):
        """检测该模型是否只接受默认 temperature。

        结果按 model 缓存 —— 因为 resolve_model() 可能在运行期改模型名。
        """
        if self._temp_restricted_model != self.model:
            self._temp_restricted_model = self.model
            self._temp_restricted = bool(
                re.search(r"(sonnet|opus|haiku|fable)-5", self.model or ""))
        return bool(self._temp_restricted)

    # ------------------------------------------------------------------
    def complete(self, prompt, system=None, max_tokens=400, temperature=0.2,
                 shape=None):
        """调用 LLM，返回文本。失败抛 LLMError。"""
        if not self.available:
            raise LLMError("未配置 base url 或 API key", "not_configured",
                           hint="设置 ANTHROPIC_BASE_URL + ANTHROPIC_AUTH_TOKEN，"
                                "或在 config.yaml 填 seal.llm_base_url")

        candidates = [shape] if shape else (
            [self.shape] if self.shape != SHAPE_NONE else [])
        # auto 模式下把 OpenAI 形态放前面：
        # 现在很多网关同时支持两种形态，而只有 OpenAI 形态能下发
        # `thinking: {type:'disabled'}` 来掐掉 reasoning token。
        # Anthropic 形态仍作为回退保留。
        if not shape and self.shape == SHAPE_NONE:
            candidates = [SHAPE_OPENAI, SHAPE_ANTHROPIC]
        candidates += [s for s in (SHAPE_ANTHROPIC, SHAPE_OPENAI)
                       if s not in candidates]

        self.resolve_model()

        last_error = None
        for candidate in candidates:
            url = self._url(candidate)
            headers = self._headers(candidate)
            payload = self._payload(candidate, prompt, system, max_tokens, temperature)
            status, body = self._request(url, payload, headers)
            if status == 200:
                self.shape = candidate
                text = self._extract(candidate, body)
                if text:
                    return text
                last_error = LLMError("响应中没有文本内容", "empty_response")
                continue
            category, hint = classify_error(status, body)
            last_error = LLMError(_redact(body), category, status, hint)
            # 形态不匹配导致的 404 值得换形态重试；其它错误（502/403）不换
            if status == 404 and candidate != SHAPE_ANTHROPIC:
                continue
            if status == 404 and candidate == SHAPE_ANTHROPIC:
                continue
            break
        raise last_error or LLMError("未知错误", "unknown")

    def _request(self, url, payload, headers):
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(url, data=body, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")
        except Exception as exc:
            return None, str(exc)

    def _extract(self, shape, body):
        try:
            data = json.loads(body)
        except Exception:
            return None
        try:
            if shape == SHAPE_ANTHROPIC:
                parts = [b.get("text", "") for b in data.get("content", [])
                         if b.get("type") == "text"]
                return "".join(parts).strip() or None
            return data["choices"][0]["message"]["content"].strip() or None
        except Exception:
            return None

    # ------------------------------------------------------------------
    def list_models(self):
        """GET /v1/models —— 端点诊断用。"""
        if not self.base_url:
            return []
        url = self.base_url + "/v1/models"
        headers = {"Authorization": "Bearer %s" % self.api_key}
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:
            return []
        items = data.get("data") if isinstance(data, dict) else data
        return [i.get("id") if isinstance(i, dict) else str(i)
                for i in (items or [])]

    def diagnose(self):
        """端点健康检查，返回可读诊断报告。"""
        report = {
            "base_url": self.base_url,
            "model": self.model,
            "has_key": bool(self.api_key),
            "models": [],
            "inference": None,
            "verdict": "",
        }
        report["models"] = self.list_models()
        if not report["models"]:
            report["verdict"] = "拿不到模型列表：检查 base url 是否可达、token 是否有效"
            return report
        try:
            self.complete("回复两个字：好", max_tokens=16)
            report["inference"] = "ok"
            report["verdict"] = "端点可用（形态: %s）" % self.shape
        except LLMError as exc:
            report["inference"] = exc.category
            report["verdict"] = str(exc)
        return report


def _redact(text):
    """确保错误信息里不含 token。"""
    if not text:
        return ""
    import re

    text = re.sub(r"sk-[A-Za-z0-9_\-]{8,}", "sk-***", text)
    text = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}", r"\1***", text)
    return " ".join(str(text).split())[:300]
