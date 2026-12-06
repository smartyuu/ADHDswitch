"""LLM 完整链路验证（假服务端，模拟真实中转站的行为特性）。

假服务端刻意复刻了真实端点暴露出来的三个坑：
1. 模型 id 带版本后缀（claude-sonnet-5-5），写错返回 404 model_not_found
2. 新模型不接受非默认 temperature，返回 400
3. 认证无效返回 401

这样可以在不依赖外网的情况下，验证：
- 模型名自动对齐
- temperature 自动省略
- 端点形态自动识别（Anthropic vs OpenAI）
- 压缩与语义判别两条 LLM 路径
- 幻觉拦截
- 失败时的降级

用法：
    python scripts/llm_e2e.py
"""

from __future__ import print_function

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from anchor.pipeline.compress import CardCompressor  # noqa: E402
from anchor.pipeline.judge import SemanticClassifier  # noqa: E402
from anchor.pipeline.llm_client import LLMClient  # noqa: E402
from anchor.storage.privacy import PrivacyFilter  # noqa: E402

MODELS = ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"]

CARD_REPLY = (
    "卡点：修复 metrics/trl.py 第 88 行的 TRL 边界判断\n"
    "已尝试：查询 sqlite WAL 行为；提交 abc123 修复 TRL boundary\n"
    "恢复第一步：打开 E:/work/anchor/metrics/trl.py 第 88 行"
)
HALLUCINATED_REPLY = (
    "卡点：重写 quantum_kernel.rs 中的调度器\n"
    "已尝试：调试 kubernetes 部署脚本\n"
    "恢复第一步：打开 E:/work/anchor/distributed/quantum_kernel.rs"
)
JUDGE_REPLY = '{"verdict": "work", "reason": "在查 SQLite WAL 的技术问题"}'

MODE = {"card": "grounded", "judge": "work"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.endswith("/models"):
            self._send(200, {"object": "list", "data": [
                {"id": m, "type": "model"} for m in MODELS]})
        else:
            self._send(404, {"error": {"message": "not found"}})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            payload = {}

        auth = (self.headers.get("x-api-key")
                or self.headers.get("Authorization", "").replace("Bearer ", ""))
        if auth != "sk-test-token-123456":
            self._send(401, {"error": {"message": "invalid api key"}})
            return

        model = payload.get("model", "")
        if model not in MODELS:
            self._send(404, {"error": {
                "message": 'Model "%s" is not available for this group' % model,
                "type": "not_found_error"}})
            return

        # 复刻真实端点：新模型不接受非默认 temperature
        if "temperature" in payload and payload["temperature"] != 1.0:
            self._send(400, {"error": {
                "message": "%s does not support non-default temperature" % model}})
            return

        is_anthropic = self.path.endswith("/messages")
        prompt = ""
        if is_anthropic:
            for msg in payload.get("messages", []):
                if msg.get("role") == "user":
                    prompt = msg.get("content", "")
        else:
            for msg in payload.get("messages", []):
                if msg.get("role") == "user":
                    prompt = msg.get("content", "")

        if "断点卡" in prompt or "卡点" in prompt:
            content = (HALLUCINATED_REPLY if MODE["card"] == "hallucinated"
                       else CARD_REPLY)
        else:
            content = JUDGE_REPLY

        if is_anthropic:
            self._send(200, {"content": [{"type": "text", "text": content}]})
        else:
            self._send(200, {"choices": [{"message": {"content": content}}]})

    def _send(self, status, obj):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


FAILURES = []


def check(label, condition, detail=""):
    print("  [%s] %s%s" % ("PASS" if condition else "FAIL", label,
                           ("  → " + detail) if detail else ""))
    if not condition:
        FAILURES.append(label)


def main():
    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % port
    print("[stub] 假端点: %s（复刻了模型后缀 / temperature 限制 / 401）" % base)

    cfg = {
        "seal": {"llm_mode": "cloud", "llm_model": "claude-sonnet-5",
                 "llm_base_url": base, "llm_api_key_env": "ANCHOR_TEST_KEY",
                 "llm_timeout_sec": 15},
        "judge": {"llm_mode": "cloud"},
        "privacy": {"allow_upload": True, "blacklist": [], "redact_patterns": []},
        "episode": {"work_apps": ["code"], "distractor_apps": ["bilibili"]},
    }
    os.environ["ANCHOR_TEST_KEY"] = "sk-test-token-123456"
    privacy = PrivacyFilter(cfg)

    pack = {
        "files": [{"path": "E:/work/anchor/metrics/trl.py", "basename": "trl.py",
                   "last_ts": 1000.0, "changes": 4, "repo": "E:/work/anchor"}],
        "git": {"repo": "E:/work/anchor", "commits": [
            {"commit": "abc123", "subject": "fix: TRL boundary"}], "uncommitted": None},
        "web": [{"url": "https://stackoverflow.com/q/1234", "title": "sqlite WAL"}],
        "voice_notes": [],
        "editor": {"path": "E:/work/anchor/metrics/trl.py", "line": 88, "col": 3},
        "app_sequence": [{"app": "code", "title": "trl.py", "ts": 900.0}],
        "evidence_ids": [1, 2, 3],
    }

    print("\n[1] 客户端：模型名自动对齐")
    client = LLMClient(cfg)
    check("配置的模型被自动改写",
          client.resolve_model() == "claude-sonnet-5-5",
          "claude-sonnet-5 → %s" % client.model)

    print("\n[2] 客户端：端点形态自动识别")
    try:
        text = client.complete("说：好", max_tokens=16)
        check("推理成功", bool(text), text[:40])
        check("识别为 Anthropic 形态", client.shape == "anthropic", client.shape)
    except Exception as exc:
        check("推理成功", False, str(exc))

    print("\n[3] 压缩：合法输出被接受")
    compressor = CardCompressor(cfg, privacy)
    MODE["card"] = "grounded"
    card = compressor.compress(pack)
    check("方法标记为 llm", str(card.get("method", "")).startswith("llm"),
          card.get("method", ""))
    check("三段齐全", all(k in card["body_md"]
                          for k in ("卡点", "已尝试", "恢复第一步")))
    check("保真度达标", card.get("fidelity", 0) >= 0.5,
          "fidelity=%.2f" % card.get("fidelity", 0))

    print("\n[4] 压缩：幻觉被拦截")
    MODE["card"] = "hallucinated"
    card = compressor.compress(pack)
    check("降级为模板卡", card.get("method") == "template", card.get("method", ""))
    check("不含幻觉文件", "quantum_kernel" not in card["body_md"])

    print("\n[5] 语义判别：LLM 路径")
    judge = SemanticClassifier(cfg, privacy=privacy)
    verdict = judge.judge_activity([
        {"ts": 1, "app": "chrome", "window_title": "sqlite WAL",
         "url": "https://stackoverflow.com/q/1"}])
    check("使用 LLM 判别", verdict.get("source") == "llm", verdict.get("source"))
    check("判定为工作", verdict.get("verdict") == "work", verdict.get("verdict"))
    check("给出理由", bool(verdict.get("reason")), verdict.get("reason", "")[:50])

    print("\n[6] 认证失败 → 正确分类并降级")
    os.environ["ANCHOR_TEST_KEY"] = "sk-wrong-token"
    bad_client = LLMClient(cfg)
    bad_client._available_models = MODELS
    from anchor.pipeline.llm_client import LLMError

    try:
        bad_client.complete("说：好", max_tokens=16)
        check("应抛出分类错误", False, "未抛错")
    except LLMError as exc:
        check("应抛出分类错误", True, exc.category)
        check("分类为认证失败", exc.category == "auth_failed", exc.category)
    os.environ["ANCHOR_TEST_KEY"] = "sk-test-token-123456"

    print("\n[7] 压缩：认证失败时降级而非崩溃")
    bad_compressor = CardCompressor(cfg, privacy)
    bad_compressor._client = LLMClient(cfg)
    bad_compressor._client._available_models = MODELS
    os.environ["ANCHOR_TEST_KEY"] = "sk-wrong-token"
    bad_compressor._client.api_key = "sk-wrong-token"
    result = bad_compressor.compress(pack)
    check("降级为模板卡", result.get("method") == "template", result.get("method"))
    os.environ["ANCHOR_TEST_KEY"] = "sk-test-token-123456"

    server.shutdown()
    print()
    if FAILURES:
        print("失败 %d 项: %s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("LLM 完整链路全部通过 ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
