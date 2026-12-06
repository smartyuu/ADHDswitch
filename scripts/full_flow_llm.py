"""全流程演示（LLM 路径）：用假端点跑通**带大模型**的完整链路。

与 `full_flow.py` 的区别：
- `full_flow.py` 打真实 API（当前端点额度耗尽 → 走降级路径）
- 本脚本起一个假端点，**复刻真实端点的行为特性**，走完整 LLM 路径

这样能证明：只要 key 额度恢复，整条链路（含 LLM 压缩 + 语义判别）是通的。

用法：
    python scripts/full_flow_llm.py
"""

from __future__ import print_function

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from anchor.config import get_config  # noqa: E402
from anchor.metrics.entropy import entropy_by_duration  # noqa: E402
from anchor.metrics.trl import summarize_trl, trl_series  # noqa: E402
from anchor.pipeline.compress import CardCompressor  # noqa: E402
from anchor.pipeline.episode import EpisodeTracker  # noqa: E402
from anchor.pipeline.judge import SemanticClassifier  # noqa: E402
from anchor.pipeline.ledger import LedgerBuilder  # noqa: E402
from anchor.pipeline.scheduler import Scheduler  # noqa: E402
from anchor.pipeline.schema import FOCUS_CHANGE, WEB_VISIT  # noqa: E402
from anchor.pipeline.seal import ContextBuilder, build_restore_manifest  # noqa: E402
from anchor.storage.db import Database  # noqa: E402
from anchor.storage.privacy import PrivacyFilter  # noqa: E402
from anchor.storage.vault import CardVault, RestoreScriptBuilder  # noqa: E402

MODELS = ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"]
TOKEN = "sk-fake-token-for-offline-test"

CARD_REPLY = (
    "卡点：把 THEORY.md 里的 T_goal/T_state 分解补完，并核对 trl.py 第 88 行\n"
    "已尝试：查询 sqlite WAL 行为；提交 abc123 修复 TRL boundary\n"
    "恢复第一步：打开 E:/work/anchor/metrics/trl.py 第 88 行"
)

JUDGE_REPLIES = {
    "stackoverflow": '{"verdict": "work", "reason": "在查 SQLite WAL 的技术问题，属于任务推进"}',
    "bilibili": '{"verdict": "distraction", "reason": "看纪录片，与手头的理论文档无关"}',
    "generic": '{"verdict": "ambiguous", "reason": "只有应用名，无法判断具体内容"}',
}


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
        if auth != TOKEN:
            self._send(401, {"error": {"message": "invalid api key"}})
            return
        model = payload.get("model", "")
        if model not in MODELS:
            self._send(404, {"error": {
                "message": 'Model "%s" is not available' % model}})
            return
        if "temperature" in payload and payload["temperature"] != 1.0:
            self._send(400, {"error": {
                "message": "%s does not support non-default temperature" % model}})
            return

        prompt = ""
        for msg in payload.get("messages", []):
            if msg.get("role") == "user":
                prompt = msg.get("content", "")

        if "断点卡" in prompt or "卡点" in prompt:
            content = self._grounded_card(prompt)
        elif "stackoverflow" in prompt.lower():
            content = JUDGE_REPLIES["stackoverflow"]
        elif "bilibili" in prompt.lower() or "纪录片" in prompt:
            content = JUDGE_REPLIES["bilibili"]
        else:
            content = JUDGE_REPLIES["generic"]

        if self.path.endswith("/messages"):
            self._send(200, {"content": [{"type": "text", "text": content}]})
        else:
            self._send(200, {"choices": [{"message": {"content": content}}]})

    def _grounded_card(self, prompt):
        """从提示里的上下文包生成一张**有据可依**的卡片。

        故意只引用上下文包里真实出现过的文件与提交，
        这样才能通过系统的溯源校验（fidelity 校验）。
        """
        files = []
        commits = []
        start = prompt.find("{")
        end = prompt.rfind("}")
        try:
            data = json.loads(prompt[start:end + 1]) if start >= 0 else {}
            for item in (data.get("files") or [])[:3]:
                if isinstance(item, dict) and item.get("path"):
                    files.append(item)
            git = data.get("git") or {}
            for item in (git.get("commits") or [])[:2]:
                if isinstance(item, dict) and item.get("subject"):
                    commits.append(item)
        except Exception:
            pass

        if not files:
            return ("卡点：正在处理当前任务\n"
                    "已尝试：暂无记录\n"
                    "恢复第一步：回到刚才的窗口")

        target = files[0]
        path = target.get("path", "")
        name = target.get("basename") or path.split("/")[-1]
        lines = ["卡点：正在 %s 上推进工作" % name]
        if commits:
            lines.append("已尝试：提交 %s" % commits[0].get("subject"))
        else:
            lines.append("已尝试：编辑 %s" % name)
        lines.append("恢复第一步：打开 %s" % path)
        return "\n".join(lines)

    def _send(self, status, obj):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


HR = "─" * 68


def step(n, title):
    print("\n%s\n[%d] %s\n%s" % (HR, n, title, HR))


def main():
    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % port
    print("[stub] 假端点已启动: %s" % base)
    print("[stub] 复刻了真实端点的行为：模型后缀 / temperature 限制 / 401")

    os.environ["ANCHOR_LLM_API_KEY"] = TOKEN
    os.environ["ANCHOR_LLM_BASE_URL"] = base

    cfg = get_config()
    cfg.set_path("seal.llm_mode", "cloud")
    cfg.set_path("judge.llm_mode", "cloud")
    cfg.set_path("privacy.allow_upload", True)
    cfg.set_path("seal.llm_model", "claude-sonnet-5")
    cfg.set_path("seal.llm_base_url", base)

    tmpdir = tempfile.mkdtemp(prefix="anchor_flow_llm_")
    try:
        run(cfg, tmpdir)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        server.shutdown()

    print("\n%s\n全流程（含 LLM）演示结束" % HR)
    return 0


def run(cfg, tmpdir):
    db = Database(os.path.join(tmpdir, "flow.db"))

    step(1, "采集")
    import simulate

    count = simulate.simulate(db, hours=8, seed=42, chaos_prob=0.3)
    rows = db.events_between(0, 9e9)
    print("  采集到 %d 条事件" % count)

    step(2, "Episode 切分")
    tracker = EpisodeTracker(cfg=cfg, db=None)
    closed = []
    for row in rows:
        event = dict(row)
        event["payload"] = json.loads(row["payload"] or "{}")
        result = tracker.observe(event)
        if result:
            closed.append(result)
    final = tracker.flush()
    if final:
        closed.append(final)
    print("  切出 %d 个 episode" % len(closed))

    step(3, "指标派生")
    episodes = []
    for episode in closed:
        episode_id = db.insert_episode(
            episode["workspace_key"], episode["started_at"], episode["ended_at"],
            anchor_app=episode["app"], exit_reason=episode["exit_reason"],
            productive_events=episode["productive"])
        episode["id"] = episode_id
        episodes.append(episode)
    summary = summarize_trl(trl_series(db, 0, 9e9, cfg))
    print("  TRL_prod 均值 : %.0f 秒   中位 %.0f 秒"
          % (summary["trl_prod_mean"] or 0, summary["trl_prod_median"] or 0))
    attention = [dict(r) for r in rows if r["kind"] in (FOCUS_CHANGE, WEB_VISIT)]
    for event in attention:
        event["duration"] = 60.0
    print("  归一化切换熵  : %.3f" % entropy_by_duration(attention))

    step(4, "N1 上下文包")
    privacy = PrivacyFilter(cfg)
    builder = ContextBuilder(db, cfg, privacy)
    sample = max(episodes, key=lambda e: e.get("productive", 0))
    pack = builder.build(sample)
    print("  工作区        : %s" % pack["episode"]["workspace_key"])
    print("  证据条数      : %d" % len(pack["evidence_ids"]))

    step(5, "N1 LLM 压缩（真·大模型路径）")
    compressor = CardCompressor(cfg, privacy)
    card = compressor.compress(pack)
    print("  生成方式      : %s" % card.get("method"))
    print("  保真度        : %s" % card.get("fidelity"))
    print("  卡片正文:")
    for line in (card.get("body_md") or "").splitlines():
        print("    %s" % line)

    step(6, "N2 语义判别（真·大模型路径）")
    judge = SemanticClassifier(cfg, privacy=privacy)
    cases = [
        ("查技术文档", [{"ts": 1, "app": "chrome",
                         "window_title": "Python sqlite WAL - Stack Overflow",
                         "url": "https://stackoverflow.com/q/1234"}]),
        ("刷纪录片", [{"ts": 2, "app": "bilibili",
                       "window_title": "【纪录片】深海 5 集", "url": None}]),
        ("信息不足", [{"ts": 3, "app": "someapp", "window_title": "x",
                       "url": None}]),
    ]
    for label, events in cases:
        verdict = judge.judge_activity(events)
        print("  %-8s → %-12s (来源 %s)"
              % (label, verdict["verdict"], verdict["source"]))
        print("           理由: %s" % verdict.get("reason", "")[:72])

    step(7, "N2 择时（三种 regime）")
    manifest = build_restore_manifest(pack)
    scheduler = Scheduler(db, cfg, regime="adaptive")
    for regime in ("off", "fixed", "adaptive"):
        scheduler.set_regime(regime)
        decisions = [scheduler.decide({
            "created_at": e["ended_at"], "departed_at": e["ended_at"],
            "workspace_key": e["workspace_key"], "restore_manifest": manifest,
        }) for e in episodes[:8]]
        shows = [d for d in decisions if d.action == "show"]
        print("  %-9s → 展示 %d/%d" % (regime, len(shows), len(decisions)))
        for decision in shows[:2]:
            print("             颗粒度 %-12s %s" % (decision.granularity,
                                                  decision.reason))

    step(8, "卡片落盘 + N3 重建脚本")
    card.update({"workspace_key": sample["workspace_key"],
                 "created_at": time.time(), "restore_manifest": manifest,
                 "evidence": pack["evidence_ids"]})
    card_id = db.insert_card(card)
    vault = CardVault(vault_dir=os.path.join(tmpdir, "vault"))
    card_path = vault.write(card, card_id)
    restorer = RestoreScriptBuilder(
        script_dir=os.path.join(tmpdir, "vault", "restore_scripts"))
    script = restorer.build(manifest, card_id)
    print("  卡片          : %s" % os.path.basename(card_path))
    print("  重建脚本      : %s" % os.path.basename(script))
    with open(script, "r", encoding="utf-8") as handle:
        for line in handle.read().splitlines():
            if line.strip() and not line.startswith("REM ==="):
                print("    %s" % line)

    step(9, "N4 产出账本")
    ledger = LedgerBuilder(db, cfg)
    print(ledger.render(ledger.build(0, 9e9)))


if __name__ == "__main__":
    sys.exit(main())
