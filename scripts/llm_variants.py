"""请求变体穷举：确认服务端到底支持哪种调用形态。

同一个模型，不同路径 / 认证头 / body 变体，逐个试，
目的是区分「我们请求写错了」和「服务端账号池不可用」。

用法：
    python scripts/llm_variants.py --base-url https://host --model claude-sonnet-5-5
"""

from __future__ import print_function

import argparse
import json
import sys
import urllib.error
import urllib.request


def try_request(url, payload, headers, timeout=45):
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:
        return None, str(exc)


def brief(text):
    try:
        data = json.loads(text)
        err = data.get("error") or {}
        msg = err.get("message") or data.get("message") or text
    except Exception:
        msg = text
    return " ".join(str(msg).split())[:100]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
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
    msg = [{"role": "user", "content": "回复：好"}]

    bearer = {"Authorization": "Bearer %s" % token, "Content-Type": "application/json"}
    xkey = {"x-api-key": token, "anthropic-version": "2023-06-01",
            "Content-Type": "application/json"}
    both = dict(bearer)
    both.update({"x-api-key": token, "anthropic-version": "2023-06-01"})

    variants = [
        # (标签, url, headers, payload)
        ("POST /v1/messages  x-api-key",
         base + "/v1/messages", xkey,
         {"model": args.model, "max_tokens": 32, "messages": msg}),
        ("POST /v1/messages  Bearer",
         base + "/v1/messages", bearer,
         {"model": args.model, "max_tokens": 32, "messages": msg}),
        ("POST /v1/messages  both",
         base + "/v1/messages", both,
         {"model": args.model, "max_tokens": 32, "messages": msg}),
        ("POST /v1/messages  stream",
         base + "/v1/messages", xkey,
         {"model": args.model, "max_tokens": 32, "messages": msg, "stream": True}),
        ("POST /v1/messages  无 max_tokens",
         base + "/v1/messages", xkey,
         {"model": args.model, "messages": msg}),
        ("POST /v1/messages  system",
         base + "/v1/messages", xkey,
         {"model": args.model, "max_tokens": 32,
          "system": "you are helpful", "messages": msg}),
        ("POST /v1/chat/completions Bearer",
         base + "/v1/chat/completions", bearer,
         {"model": args.model, "max_tokens": 32, "messages": msg}),
        ("POST /v1/chat/completions 无 max_tokens",
         base + "/v1/chat/completions", bearer,
         {"model": args.model, "messages": msg}),
        ("POST /v1/chat/completions stream",
         base + "/v1/chat/completions", bearer,
         {"model": args.model, "max_tokens": 32, "messages": msg, "stream": True}),
        ("POST /v1/completions (legacy)",
         base + "/v1/completions", bearer,
         {"model": args.model, "max_tokens": 32, "prompt": "说：好"}),
        ("POST /v1/responses",
         base + "/v1/responses", bearer,
         {"model": args.model, "max_tokens": 32, "input": "说：好"}),
    ]

    print("base=%s  model=%s" % (base, args.model))
    print("=" * 72)
    ok = []
    for label, url, headers, payload in variants:
        code, text = try_request(url, payload, headers)
        mark = "OK " if code == 200 else "x  "
        print("[%s] %-38s %s" % (mark, label, code if code else "ERR"))
        if code != 200:
            print("       %s" % brief(text))
        else:
            ok.append((label, url, headers, payload))
            print("       %s" % text[:220].replace("\n", " "))

    print()
    if ok:
        print("可用变体: %s" % ", ".join(v[0] for v in ok))
        return 0
    print("全部失败 —— 若错误均为 502/403 账号类错误，则是服务端账号池问题，非请求格式问题")
    return 1


if __name__ == "__main__":
    sys.exit(main())
