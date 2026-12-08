# -*- coding: utf-8 -*-
"""对比候选模型在「断点卡压缩」任务上的表现：延迟 / token / 保真度。

用法: python scripts/llm_cost_bench.py
"""
from __future__ import print_function

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from anchor.config import load_config
from anchor.pipeline.compress import CardCompressor
from anchor.pipeline.llm_client import LLMClient
from anchor.storage.privacy import PrivacyFilter

PACK = {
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

CANDIDATES = [
    "deepseek-v4-flash",
    "deepseek-v4-flash-0731",
    "deepseek-v3.2",
    "glm-4.7",
    "gpt-4o-mini",
]


def raw_call(client, prompt):
    """绕开 complete()，直接抓 usage 以确认 reasoning token 是否被掐掉。"""
    body = json.dumps({
        "model": client.model,
        "max_tokens": 400,
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")
    if client._supports_thinking_switch():
        body = json.dumps({
            "model": client.model,
            "max_tokens": 400,
            "messages": [{"role": "user", "content": prompt}],
            "thinking": {"type": "disabled"},
        }).encode("utf-8")
    req = __import__("urllib.request", fromlist=["request"]).Request(
        client._url("openai"), data=body, headers=client._headers("openai"))
    started = time.time()
    with __import__("urllib.request", fromlist=["request"]).urlopen(
            req, timeout=client.timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    elapsed = int((time.time() - started) * 1000)
    usage = data.get("usage") or {}
    detail = usage.get("completion_tokens_details") or {}
    return elapsed, usage, detail.get("reasoning_tokens"), \
        (data["choices"][0]["message"].get("content") or "")


def main():
    cfg = load_config()
    cfg.set_path("privacy.allow_upload", True)
    privacy = PrivacyFilter(cfg)

    print("model                  ms   pt   ct  reason  method      fidelity")
    print("-" * 70)
    for name in CANDIDATES:
        client = LLMClient(cfg, model=name)
        client.timeout = 90
        try:
            elapsed, usage, reasoning, raw = raw_call(
                client, "回复两个字：好")
        except Exception as exc:
            print("%-22s ERR %s" % (name, exc))
            continue

        # 走完整压缩链路拿 fidelity
        cfg.set_path("seal.llm_model", name)
        compressor = CardCompressor(cfg, privacy)
        compressor._client = LLMClient(cfg, model=name)
        started = time.time()
        card = compressor.compress(PACK)
        chain_ms = int((time.time() - started) * 1000)

        print("%-22s %4d %4d %4d %6s  %-11s %.2f  (chain %dms)" % (
            name, chain_ms, usage.get("prompt_tokens") or 0,
            usage.get("completion_tokens") or 0,
            "-" if reasoning is None else reasoning,
            card.get("method"), card.get("fidelity") or 0, chain_ms))

        if card.get("method") != "template":
            print("      " + card.get("body_md", "").replace("\n", "\n      "))


if __name__ == "__main__":
    main()
