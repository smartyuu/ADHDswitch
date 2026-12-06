"""LLM 到底在干什么？—— 用跨工种的例子说清楚。

这个脚本做三件事：
1. 展示**纯规则**在跨工种时的失效
2. 展示**规则 + LLM** 如何区分「同一任务的延续」与「新任务」
3. 对照三个工种（程序员 / 律师 / 设计师）走一遍

**结论预告**：规则能处理 80% 的情况（靠结构信号：仓库、域名、文件路径）。
剩下 20% 才是 LLM 的战场 —— 那 20% 恰恰是「跨工种差异」的所在。

用法：
    python scripts/llm_role.py            # 用假端点演示（无需外网）
    python scripts/llm_role.py --real     # 用真实端点
"""

from __future__ import print_function

import argparse
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from anchor.pipeline.scope import ScopeResolver  # noqa: E402

HR = "─" * 70

# 三个工种的「同一任务延续」与「新任务」样本
PROFESSIONS = {
    "程序员": {
        "app": "code",
        "continue": (
            ["在 E:/work/proj/metrics/trl.py 修改 TRL 计算逻辑"],
            ["正在查 Stack Overflow：sqlite WAL 模式会不会丢数据"],
        ),
        "new": (
            ["在 E:/work/proj/metrics/trl.py 修改 TRL 计算逻辑"],
            ["正在看 B 站：Rust 异步编程教程第 3 集"],
        ),
    },
    "律师": {
        "app": "winword",
        "continue": (
            ["在 Word 里起草「技术服务合同」第 7 条违约责任"],
            ["正在查「民法典 合同编 违约金 上限 百分之三十」"],
        ),
        "new": (
            ["在 Word 里起草「技术服务合同」第 7 条违约责任"],
            ["正在看大众点评：附近麻辣烫团购"],
        ),
    },
    "设计师": {
        "app": "figma",
        "continue": (
            ["在 Figma 里设计「会员体系改版」的首页视觉稿"],
            ["正在看 Dribbble：SaaS Dashboard 卡片式布局灵感"],
        ),
        "new": (
            ["在 Figma 里设计「会员体系改版」的首页视觉稿"],
            ["正在看 Pinterest：北欧风卧室布置灵感"],
        ),
    },
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--real", action="store_true", help="用真实端点")
    args = parser.parse_args()

    print(HR)
    print("LLM 在这个系统里到底负责什么？")
    print(HR)
    print("""
系统的判断链条是三层的：

  第一层  采集    →  发生了什么？（窗口、文件、git、浏览）  —— 不用 LLM
  第二层  结构    →  是不是同一个项目/站点？              —— 规则就够
  第三层  语义    →  是不是同一件事的延续？                —— 只有 LLM 能做

绝大多数人以为 LLM 在做第一层（记录发生了什么），其实不是。
记录这件事结构化日志做得比 LLM 又快又准。

LLM 真正不可替代的是第三层：判断两个看起来无关的活动，
在语义上是不是同一件事。规则看不到语义。
""")

    server = None
    if not args.real:
        server = HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        os.environ["ANCHOR_LLM_BASE_URL"] = "http://127.0.0.1:%d" % port
        os.environ["ANCHOR_LLM_API_KEY"] = "sk-fake"
        print("[stub] 使用假端点 http://127.0.0.1:%d\n" % port)

    try:
        run(real=args.real)
    finally:
        if server:
            server.shutdown()
    return 0


def run(real=False):
    from anchor.config import get_config
    from anchor.pipeline.scope import AffinityJudge

    cfg = get_config()
    cfg.set_path("seal.llm_mode", os.environ.get("ANCHOR_LLM_MODE", "cloud"))
    cfg.set_path("scope.affinity_llm_mode", cfg.get_path("seal.llm_mode"))
    if real:
        cfg.set_path("seal.llm_base_url",
                     os.environ.get("ANCHOR_LLM_BASE_URL", ""))
        cfg.set_path("seal.llm_model",
                     os.environ.get("ANCHOR_LLM_MODEL", "claude-sonnet-5-5"))
    cfg.set_path("privacy.allow_upload", True)

    judge = AffinityJudge(cfg)
    resolver = ScopeResolver(cfg)

    print("=" * 70)
    print("【对照】纯规则 vs 规则+LLM")
    print("=" * 70)

    for profession, samples in PROFESSIONS.items():
        print("\n▌ 工种：%s" % profession)
        for label in ("continue", "new"):
            first, second = samples[label]
            print("\n  场景：%s" % ("同一任务的延续" if label == "continue"
                                    else "切换到新任务"))
            print("    前一段：%s" % first[0])
            print("    后一段：%s" % second[0])

            scope_a = resolver.resolve(samples["app"], first[0])
            scope_b = resolver.resolve("chrome", second[0])
            rule = resolver.affinity(scope_a, scope_b)
            print("    规则判断：%s" % _rule_text(rule))

            verdict = judge.judge(scope_a, scope_b, first, second)
            print("    LLM 判断：%s" % _llm_text(verdict))

            ok = (verdict == ("continue" if label == "continue" else "new"))
            print("    → %s" % ("✓ 正确" if ok else "✗ 判断错误"))

    print("\n" + HR)
    print("结论")
    print(HR)
    print("""
  1. 规则在「结构」层面很够用 —— 同一仓库、同一站点、同一 app 都是强信号。
     它解决的是「我是不是还在同一个项目里」。

  2. 规则在「语义」层面必然失效 ——
     律师看合同 → 查违约金条款 vs 律师看合同 → 查麻辣烫团购，
     在规则眼里都是「word 切到了 chrome」，一模一样。

  3. LLM 补的就是这一层。但注意它的使用方式是**克制**的：
     - 只在规则判为 "related"（存疑）时才调用
     - 有缓存 + 冷却，不会每个事件都调
     - 关闭时退回规则判断，实验不中断

  4. 所以「跨工种适配」不是靠穷举 app 名单（那是死路），
     而是靠「结构信号 + 语义判断」这个固定的两层结构。
     工种不同，只是语义层的输入不同，骨架不变。
""")


def _rule_text(verdict):
    return {
        "same": "same（同一个项目/站点，明显延续）",
        "related": "related（可能是延续，存疑 → 值得问 LLM）",
        "different": "different（明显不同）",
    }.get(verdict, verdict)


def _llm_text(verdict):
    return {
        "continue": "continue（同一任务的延续）",
        "new": "new（新任务）",
        "unknown": "unknown（信息不足 → 退回规则判断）",
    }.get(verdict, verdict)


# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    """假端点：按样本里出现过的关键词判断 continue / new。"""

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            payload = {}
        prompt = ""
        for msg in payload.get("messages", []):
            if msg.get("role") == "user":
                prompt = msg.get("content", "")
        text = self._reply(prompt)
        if self.path.endswith("/messages"):
            body = {"content": [{"type": "text", "text": text}]}
        else:
            body = {"choices": [{"message": {"content": text}}]}
        data = json.dumps(body).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _reply(self, prompt):
        # 只看「刚发生的新活动」这一段
        marker = "<<<刚发生的新活动>>>"
        second = prompt.split(marker)[-1] if marker in prompt else prompt
        entertainment = ["bilibili", "哔哩", "b 站", "大众点评", "麻辣烫",
                         "pinterest", "抖音", "微博", "douyin", "taobao",
                         "卧室", "骑行", "攻略"]
        for word in entertainment:
            if word.lower() in second.lower():
                return '{"verdict": "new", "reason": "娱乐性活动，与原任务无关"}'
        related = ["stackoverflow", "dribbble", "民法典", "违约金", "sqlite",
                   "wal", "dashboard", "布局"]
        for word in related:
            if word.lower() in second.lower():
                return ('{"verdict": "continue",'
                        ' "reason": "与原任务直接相关的查证活动"}')
        return '{"verdict": "unknown", "reason": "信息不足"}'


if __name__ == "__main__":
    sys.exit(main())
