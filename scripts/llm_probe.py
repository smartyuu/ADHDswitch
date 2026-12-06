"""LLM 端点探测器：确认供应商支持的接口形态。

用法：
    python scripts/llm_probe.py --base-url https://host --token sk-xxx

检测三种形态并报告哪些可用：
1. Anthropic Messages   POST {base}/v1/messages
2. OpenAI Chat          POST {base}/v1/chat/completions
3. 模型列表             GET  {base}/v1/models

只打印接口形态与状态码，**绝不打印 token**。
"""

from __future__ import print_function

import argparse
import json
import sys
import urllib.error
import urllib.request


def _post(url, payload, headers, timeout=30):
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:
        return None, str(exc)


def _get(url, headers, timeout=20):
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:
        return None, str(exc)


def probe(base, token, model):
    base = base.rstrip("/")
    auth_bearer = {"Authorization": "Bearer %s" % token}
    x_api_key = {"x-api-key": token, "anthropic-version": "2023-06-01"}

    print("=" * 62)
    print("端点探测: %s" % base)
    print("=" * 62)

    # --- 模型列表 ---
    print("\n[1] GET /v1/models")
    status, text = _get(base + "/v1/models", auth_bearer)
    print("    状态: %s" % status)
    models = []
    if status == 200:
        try:
            data = json.loads(text)
            items = data.get("data") if isinstance(data, dict) else data
            for item in (items or [])[:20]:
                name = item.get("id") if isinstance(item, dict) else str(item)
                models.append(name)
                print("      - %s" % name)
        except Exception as exc:
            print("    解析失败: %s" % exc)
            print("    原文: %s" % text[:300])
    else:
        print("    响应: %s" % text[:200])

    # --- Anthropic Messages ---
    print("\n[2] POST /v1/messages  (Anthropic 形态)")
    for label, headers in (("Bearer", auth_bearer), ("x-api-key", x_api_key)):
        status, text = _post(base + "/v1/messages", {
            "model": model,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "回复两个字：可用"}],
        }, headers)
        ok = status == 200
        print("    [%s] 状态=%s %s" % (label, status, "✓" if ok else "✗"))
        if ok:
            try:
                data = json.loads(text)
                parts = [b.get("text", "") for b in data.get("content", [])
                         if b.get("type") == "text"]
                print("        响应: %s" % "".join(parts).strip()[:80])
            except Exception:
                print("        原文: %s" % text[:200])
            return True, models
        else:
            print("        错误: %s" % text[:200].replace("\n", " "))

    # --- OpenAI Chat ---
    print("\n[3] POST /v1/chat/completions  (OpenAI 形态)")
    status, text = _post(base + "/v1/chat/completions", {
        "model": model,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "回复两个字：可用"}],
    }, auth_bearer)
    print("    状态=%s %s" % (status, "✓" if status == 200 else "✗"))
    if status == 200:
        try:
            data = json.loads(text)
            print("        响应: %s" % data["choices"][0]["message"]["content"].strip()[:80])
        except Exception:
            print("        原文: %s" % text[:200])
        return True, models
    print("    错误: %s" % text[:200].replace("\n", " "))
    return False, models


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--token", default=None)
    parser.add_argument("--model", default="claude-sonnet-5")
    args = parser.parse_args()

    token = args.token
    if not token:
        import os
        token = (os.environ.get("ANTHROPIC_AUTH_TOKEN")
                 or os.environ.get("ANTHROPIC_API_KEY")
                 or os.environ.get("ANCHOR_LLM_API_KEY"))
    if not token:
        print("未找到 token（--token 或环境变量 ANTHROPIC_AUTH_TOKEN）")
        return 1

    ok, models = probe(args.base_url, token, args.model)
    print()
    if ok:
        print("可用模型: %s" % (", ".join(models) if models else "（未列出，按 --model 试）"))
        print("结论: 端点可用")
        return 0
    print("结论: 所有形态都失败")
    return 1


if __name__ == "__main__":
    sys.exit(main())
