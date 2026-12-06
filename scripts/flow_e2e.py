"""主链路端到端验证：断点封存 → 卡片生成 → 切回唤醒 → 埋点 → 精确 TRL。

这个脚本模拟一个完整的使用周期：
    1. 在工作区 A 干活（产生文件变更）
    2. 切走 → 触发封存（异步生成卡片）
    3. 切回工作区 A → 唤醒（读缓存卡片，零网络）
    4. 干活（产生文件变更）→ 隐式采纳 + 精确 TRL
    5. 检查埋点与 LLM 调用元信息是否齐全

用假端点（复刻真实中转站行为），因此**不需要外网与真实 API key**。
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

from anchor.pipeline.flow import AnchorFlow  # noqa: E402
from anchor.pipeline.schema import (  # noqa: E402
    FOCUS_CHANGE, FILE_CHANGE, GIT_COMMIT, NUDGE_ACCEPTED, NUDGE_SHOWN,
    make_event,
)
from anchor.storage.db import Database  # noqa: E402

MODELS = ["claude-haiku-5-5", "claude-sonnet-5-5"]
TOKEN = "sk-fake-token-flow-test"

FAILURES = []


def check(label, condition, detail=""):
    print("  [%s] %s%s" % ("PASS" if condition else "FAIL", label,
                           ("  → " + detail) if detail else ""))
    if not condition:
        FAILURES.append(label)


class Handler(BaseHTTPRequestHandler):
    """复刻真实端点：模型后缀 + temperature 限制 + 401。"""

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
        content = self._reply(prompt)
        if self.path.endswith("/messages"):
            self._send(200, {"content": [{"type": "text", "text": content}]})
        else:
            self._send(200, {"choices": [{"message": {"content": content}}]})

    def _reply(self, prompt):
        """只引用上下文包里真实出现的文件（保证能过溯源校验）。"""
        if "断点卡" in prompt or "current_point" in prompt:
            return self._grounded_card(prompt)
        return '{"verdict": "work", "reason": "在推进代码任务"}'

    def _grounded_card(self, prompt):
        files = []
        commits = []
        # 注意：prompt 里前面有 JSON 格式示例（含 {}），
        # 所以必须从「工作轨迹摘要：」之后开始找 JSON
        marker = prompt.find("工作轨迹摘要：")
        payload = prompt[marker:] if marker >= 0 else prompt
        start = payload.find("{")
        end = payload.rfind("}")
        try:
            data = json.loads(payload[start:end + 1]) if start >= 0 else {}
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
            return ('{"current_point": "信息不足", "tried": [],'
                    ' "next_step": "打开最近修改的文件查看"}')
        target = files[0]
        path = target.get("path", "")
        name = target.get("basename") or path.split("/")[-1]
        tried = "、".join(c.get("subject", "") for c in commits) or ("编辑了 " + name)
        return json.dumps({
            "current_point": "正在 %s 上推进工作" % name,
            "tried": [tried],
            "next_step": "打开 %s" % path,
        }, ensure_ascii=False)

    def _send(self, status, obj):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


HR = "─" * 68


def step(title):
    print("\n%s\n%s\n%s" % (HR, title, HR))


def main():
    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % port
    print("[stub] 假端点: %s" % base)

    os.environ["ANCHOR_LLM_API_KEY"] = TOKEN
    os.environ["ANCHOR_LLM_BASE_URL"] = base

    tmpdir = tempfile.mkdtemp(prefix="anchor_flow_")
    try:
        run(base, tmpdir)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        server.shutdown()

    print()
    if FAILURES:
        print("失败 %d 项: %s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("主链路端到端全部通过 ✓")
    return 0


def run(base, tmpdir):
    from anchor.config import get_config
    from anchor.storage.vault import CardVault, RestoreScriptBuilder

    cfg = get_config()
    cfg.set_path("seal.llm_mode", "cloud")
    cfg.set_path("seal.llm_model", "claude-sonnet-5")
    cfg.set_path("seal.llm_base_url", base)
    cfg.set_path("privacy.allow_upload", True)
    cfg.set_path("flow.mode", "adaptive_card")
    cfg.set_path("flow.leave_threshold_sec", 10)
    cfg.set_path("flow.wake_threshold_sec", 1)

    db = Database(os.path.join(tmpdir, "flow.db"))
    vault = CardVault(vault_dir=os.path.join(tmpdir, "vault"))
    restorer = RestoreScriptBuilder(script_dir=os.path.join(tmpdir, "vault", "rs"))

    flow = AnchorFlow(cfg, db, vault=vault, restorer=restorer)
    flow.start()

    base_ts = time.time() - 3600
    ws = "code:anchorproj"

    # --------------------------------------------------------------
    step("① 在工作区干活")
    # 先让工作区成为当前焦点
    focus0 = make_event(FOCUS_CHANGE, base_ts, app="code",
                        window_title="trl.py - anchorproj - VS Code",
                        workspace_key=ws)
    db.insert_event(focus0)
    flow.on_focus_change(focus0)
    for index in range(3):
        event = make_event(FILE_CHANGE, base_ts + index * 10, app="file",
                           path="E:/work/anchorproj/metrics/trl.py",
                           repo="E:/work/anchorproj",
                           workspace_key=ws)
        db.insert_event(event)
        flow.on_productive_event(event)
    db.insert_episode(ws, base_ts, base_ts + 60, anchor_app="code",
                      exit_reason="switch", productive_events=3)
    print("  工作区 %s：3 次文件变更" % ws)

    # --------------------------------------------------------------
    step("② 切走 → 触发封存")
    away = base_ts + 300
    focus = make_event(FOCUS_CHANGE, away, app="chrome",
                       window_title="Stack Overflow",
                       workspace_key="web:stackoverflow.com")
    db.insert_event(focus)
    flow.on_focus_change(focus)
    # 离开 20 秒后再来一个事件 → 超过阈值，触发封存
    flow.tick(away + 20)

    anchors = db.anchors_between(0, time.time() + 1)
    check("离开触发了锚点", len(anchors) >= 1, "%d 个锚点" % len(anchors))
    check("锚点记录了 mode", bool(anchors and anchors[0]["mode"]),
          anchors[0]["mode"] if anchors else "-")

    # 等待异步封存完成
    deadline = time.time() + 15
    while time.time() < deadline:
        if db.query_one("SELECT id FROM cards LIMIT 1"):
            break
        time.sleep(0.2)

    cards = db.recent_cards(10)
    check("异步生成了卡片", len(cards) >= 1, "%d 张" % len(cards))
    if not cards:
        return
    card = cards[0]
    print("  卡片正文:")
    for line in (card["body_md"] or "").splitlines():
        print("    %s" % line)
    check("走的是 LLM 路径", (card["method"] or "").startswith("llm:"),
          card["method"] or "-")
    check("记录了 prompt_version", bool(card["prompt_version"]),
          card["prompt_version"] or "-")
    check("未降级", not card["degraded"], card["degrade_reason"] or "-")
    check("有结构化字段", bool(card["fields"]), list((card["fields"] or "").keys())
          if isinstance(card["fields"], dict) else "-")

    md_files = [f for f in os.listdir(vault.cards_dir) if f.endswith(".md")]
    check("Markdown 卡片已落盘", len(md_files) >= 1, ", ".join(md_files))
    rs_files = os.listdir(restorer.script_dir)
    check("重建脚本已生成", len(rs_files) >= 1, ", ".join(rs_files))

    # --------------------------------------------------------------
    step("③ LLM 调用元信息")
    calls = db.llm_calls()
    check("记录了调用元信息", len(calls) >= 1, "%d 条" % len(calls))
    if calls:
        call = calls[0]
        check("有 prompt_version", bool(call["prompt_version"]),
              call["prompt_version"] or "-")
        check("有耗时", call["latency_ms"] is not None,
              "%s ms" % call["latency_ms"])
        check("标记为成功", bool(call["ok"]))
        check("有原始输出", bool(call["raw_output"]),
              (call["raw_output"] or "")[:40])
        try:
            summary = json.loads(call["input_summary"] or "{}")
        except Exception:
            summary = {}
        check("输入摘要是脱敏的统计量",
              "n_files" in summary and "n_evidence" in summary,
              json.dumps(summary, ensure_ascii=False)[:70])
        check("输入摘要不含明文路径",
              "E:/work" not in (call["input_summary"] or ""),
              "确认无路径泄漏")

    # --------------------------------------------------------------
    step("④ 切回工作区 → 唤醒")
    wake = base_ts + 900
    back = make_event(FOCUS_CHANGE, wake, app="code",
                      window_title="trl.py - anchorproj - VS Code",
                      workspace_key=ws)
    db.insert_event(back)
    started = time.time()
    flow.on_focus_change(back)
    elapsed_ms = (time.time() - started) * 1000
    print("  唤醒耗时 %.2f ms（应 < 50ms，零网络）" % elapsed_ms)
    check("唤醒是即时的", elapsed_ms < 50, "%.2f ms" % elapsed_ms)

    shown = db.query("SELECT * FROM events WHERE kind = ?", (NUDGE_SHOWN,))
    check("记录了 nudge_shown", len(shown) >= 1, "%d 条" % len(shown))
    if shown:
        payload = json.loads(shown[0]["payload"] or "{}")
        check("标记了来源为 cache", payload.get("source") == "cache",
              payload.get("source", "-"))
        check("带上了结构化字段", "fields" in payload)

    woken = db.query_one(
        "SELECT * FROM anchors WHERE workspace_key = ? AND wake_at IS NOT NULL", (ws,))
    check("锚点记录了唤醒时刻", bool(woken),
          "wake_at=%s" % (woken["wake_at"] if woken else "-"))

    # --------------------------------------------------------------
    step("⑤ 产出 → 隐式采纳 + 精确 TRL")
    output_ts = wake + 45
    output = make_event(FILE_CHANGE, output_ts, app="file",
                        path="E:/work/anchorproj/metrics/trl.py",
                        repo="E:/work/anchorproj", workspace_key=ws)
    db.insert_event(output)
    flow.on_productive_event(output)

    anchors = db.anchors_between(0, time.time() + 1)
    completed = [a for a in anchors if a["trl_exact"] is not None]
    check("记录了精确 TRL", len(completed) >= 1, "%d 条" % len(completed))
    if completed:
        trl_exact = completed[0]["trl_exact"]
        trl_total = completed[0]["trl_total"]
        print("  trl_exact = %.0f 秒（唤醒→产出）" % trl_exact)
        print("  trl_total = %.0f 秒（离开→产出）" % trl_total)
        check("精确 TRL 正确", abs(trl_exact - 45.0) < 1.0, "%.1f" % trl_exact)
        check("标记为隐式采纳",
              completed[0]["adopted"] == 1 and completed[0]["adopt_kind"] == "implicit",
              "%s / %s" % (completed[0]["adopted"], completed[0]["adopt_kind"]))

    accepted = db.query("SELECT * FROM events WHERE kind = ?", (NUDGE_ACCEPTED,))
    check("记录了 nudge_accepted", len(accepted) >= 1, "%d 条" % len(accepted))
    if accepted:
        payload = json.loads(accepted[0]["payload"] or "{}")
        check("采纳事件带精确 TRL", payload.get("trl_exact") is not None,
              "%.0f" % (payload.get("trl_exact") or 0))
        check("采纳事件带实验臂", bool(payload.get("mode")), payload.get("mode"))

    calls = db.llm_calls()
    if calls:
        check("LLM 调用回填了采纳状态", bool(calls[0]["accepted"]),
              "accepted=%s" % calls[0]["accepted"])

    # --------------------------------------------------------------
    step("⑥ baseline 臂不封存不呈现")
    db2 = Database(os.path.join(tmpdir, "baseline.db"))
    flow2 = AnchorFlow(cfg, db2, vault=vault, restorer=restorer)
    flow2.mode.set("baseline")
    b_ts = time.time() - 3600
    flow2.on_focus_change(make_event(
        FOCUS_CHANGE, b_ts, app="code", window_title="a.py",
        workspace_key=ws))
    for index in range(3):
        flow2.on_productive_event(make_event(
            FILE_CHANGE, b_ts + index * 10, app="file",
            path="E:/work/anchorproj/a.py", workspace_key=ws))
    flow2.on_focus_change(make_event(
        FOCUS_CHANGE, b_ts + 300, app="chrome", window_title="x",
        workspace_key="web:x.com"))
    flow2.tick(b_ts + 400)
    time.sleep(0.5)
    check("baseline 不生成卡片", len(db2.recent_cards(10)) == 0,
          "%d 张" % len(db2.recent_cards(10)))
    check("baseline 不开锚点", len(db2.anchors_between(0, time.time() + 1)) == 0)
    flow2.stop()

    flow.stop()


if __name__ == "__main__":
    sys.exit(main())
