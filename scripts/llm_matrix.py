"""逐模型 × 逐形态矩阵探测。

用法：
    python scripts/llm_matrix.py --base-url https://host [--token sk-xxx]

对 /v1/models 列出的每个模型，尝试 Anthropic 与 OpenAI 两种形态，
输出一张可用性矩阵。**不打印 token**。
"""

from __future__ import print_function

import argparse
import json
import sys
import urllib.error
import urllib.request


def _post(url, payload, headers, timeout=45):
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


def brief(text):
    """把错误压成一行短语。"""
    try:
        data = json.loads(text)
        err = data.get("error") or {}
        msg = err.get("message") or data.get("message") or text
    except Exception:
        msg = text
    msg = " ".join(str(msg).split())
    return msg[:110]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--token", default=None)
    args = parser.parse_args()

    token = args.token
    if not token:
        import os
        token = (os.environ.get("ANTHROPIC_AUTH_TOKEN")
                 or os.environ.get("ANTHROPIC_API_KEY"))
    if not token:
        print("未找到 token")
        return 1

    base = args.base_url.rstrip("/")
    bearer = {"Authorization": "Bearer %s" % token}
    xkey = {"x-api-key": token, "anthropic-version": "2023-06-01"}

    status, text = _get(base + "/v1/models", bearer)
    models = []
    if status == 200:
        try:
            data = json.loads(text)
            items = data.get("data") if isinstance(data, dict) else data
            models = [i.get("id") if isinstance(i, dict) else str(i)
                      for i in (items or [])]
        except Exception:
            pass
    if not models:
        print("拿不到模型列表（状态 %s）" % status)
        return 1

    print("模型: %s" % ", ".join(models))
    print()
    print("%-24s %-12s %-12s" % ("模型", "anthropic", "openai"))
    print("-" * 50)

    winners = []
    for model in models:
        results = {}
        for label, url, headers, payload in (
            ("anthropic", base + "/v1/messages", xkey, {
                "model": model, "max_tokens": 32,
                "messages": [{"role": "user", "content": "说：好"}]}),
            ("openai", base + "/v1/chat/completions", bearer, {
                "model": model, "max_tokens": 32,
                "messages": [{"role": "user", "content": "说：好"}]}),
        ):
            code, body = _post(url, payload, headers)
            results[label] = (code, brief(body))
            if code == 200:
                winners.append((model, label, url, headers))

        def fmt(label):
            code, msg = results[label]
            return ("%s %s" % (code, "OK" if code == 200 else "x")).ljust(12)

        print("%-24s %-12s %-12s" % (model, fmt("anthropic"), fmt("openai")))
        for label in ("anthropic", "openai"):
            code, msg = results[label]
            if code != 200:
                print("      %s → %s" % (label, msg))

    print()
    if winners:
        print("可用组合:")
        for model, label, url, headers in winners:
            print("  %s via %s (%s)" % (model, label, url))
        return 0
    print("没有可用组合")
    return 1


if __name__ == "__main__":
    sys.exit(main())
