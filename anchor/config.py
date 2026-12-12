"""全局配置：路径、阈值、隐私开关。

配置加载顺序：内置默认值 < config/config.yaml < 环境变量 ANCHOR_* < ~/.anchor/config.yaml
所有路径都相对于项目根（anchor/ 的上级），保证「拷贝即用」。
"""

from __future__ import print_function

import os

try:
    import yaml
except ImportError:  # pragma: no cover - yaml 为可选依赖
    yaml = None


# --------------------------------------------------------------------------
# 路径
# --------------------------------------------------------------------------
PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(PACKAGE_DIR)

DATA_DIR = os.path.join(ROOT_DIR, "data")
VAULT_DIR = os.path.join(ROOT_DIR, "vault")
CONFIG_DIR = os.path.join(ROOT_DIR, "config")
LOG_DIR = os.path.join(ROOT_DIR, "logs")
DB_PATH = os.path.join(DATA_DIR, "anchor.db")

USER_CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".anchor", "config.yaml")
# 项目登记写回的目标（优先用户配置，其次项目内配置）
PROJECT_CONFIG_PATH = os.path.join(CONFIG_DIR, "config.yaml")


# --------------------------------------------------------------------------
# 默认配置
# --------------------------------------------------------------------------
DEFAULTS = {
    # ---- 采集 ----
    "collect": {
        # ActivityWatch 服务地址；不可用时自动降级为纯 Win32 采集
        "activitywatch_url": "http://localhost:5600",
        "activitywatch_enabled": True,
        # 前台窗口钩子（Windows only）
        "win_focus_enabled": True,
        # 文件系统事件监听（产出事件的主要来源）
        "fs_events_enabled": True,
        # 需要监听的文件扩展名（留空表示全部）
        "watched_extensions": [
            ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".go", ".rs", ".c",
            ".cpp", ".h", ".cs", ".rb", ".php", ".swift", ".kt", ".md", ".txt",
            ".tex", ".bib", ".json", ".yaml", ".yml", ".toml", ".csv", ".html",
            ".css", ".scss", ".vue", ".ipynb", ".sql", ".sh", ".ps1",
        ],
        # 需要监听但绝对忽略的目录名（隐私与性能）
        "ignored_dirs": [
            ".git", "node_modules", "__pycache__", ".venv", "venv", "env",
            "dist", "build", ".idea", ".vscode", "target", ".mypy_cache",
            ".pytest_cache", "site-packages", ".next", ".cache",
        ],
        # Git 事件
        "git_enabled": True,
        # 语音备注（本地 faster-whisper）
        "voice_enabled": False,
        "voice_model": "base",
        "voice_max_seconds": 15,
        # 轮询间隔（秒）
        "poll_interval": 5.0,
        # 日志保留天数（按天切分，超期自动删除）
        "log_keep_days": 14,
        # 最多监听多少个 git 仓库（避免大目录树全量 walk 过慢）
        "max_git_repos": 20,
    },

    # ---- 重建（N3）----
    "restore": {
        # 点「一键恢复现场」时是否直接执行生成的脚本（False = 只生成）
        "auto_run": True,
        # 两次自动执行之间的最短间隔（秒），防止连环拉起窗口
        "cooldown_sec": 60,
    },

    # ---- 工作区归属与 episode 切分 ----
    "episode": {
        # 视为「主工作区」的应用名（小写匹配）。空列表 = 用默认集合
        "work_apps": [
            "code", "code - insiders", "pycharm", "pycharm64", "intellij",
            "idea64", "webstorm", "rider", "goland", "clion", "datagrip",
            "notepad++", "notepad", "word", "winword", "libreoffice writer",
            "obsidian", "typora", "marktext", "zed", "sublime_text",
            "visual studio", "android studio", "devenv",
        ],
        # 视为「干扰源」的应用（小写匹配）。不打断工作区，但计入切换熵
        "distractor_apps": [
            "bilibili", "哔哩哔哩", "bilibili.exe", "weibo", "微博",
            "douyin", "抖音", "qq", "wechat", "微信", "steam",
            "spotify", "netflix", "youtube", "tiktok", "zhihu", "知乎",
            "taobao", "淘宝", "jd", "京东", "amazon", "instagram",
        ],
        # 离开主工作区多久算一次「切换」（秒）
        "switch_threshold_sec": 480,
        # 空闲多久算 episode 结束（秒）
        "idle_threshold_sec": 1800,
        # --- 短切不断裂（修「频繁切窗就失效」）---
        # 切走不到这个时长就切回来 → 视为同一任务延续，不切 episode
        "switch_grace_sec": 90,
        # 比这更短的碎片 episode 直接丢弃（不算独立任务，也不封存）
        "min_episode_sec": 120,
        # 触发封存的前置条件：该工作区内至少要有产出事件
        "require_productive_event": True,
        # 封存时回看的窗口长度（秒）
        "seal_window_sec": 900,
        # --- 语义判别（机制变量，见 judge.py）---
        # 是否用 LLM 判别工作/干扰与任务边界（none=纯规则）
        "semantic_judge": False,
        # 用语义判别结果覆盖 app 黑名单（True=以 LLM 判定为准）
        "semantic_override": False,
        # 语义判别的最小活动片段长度（事件数），太短不值得调 LLM
        "semantic_min_events": 3,
        # 语义判别的冷却（秒）：同一 workspace 内多久才允许再判一次
        "semantic_cooldown_sec": 300,
    },

    # --- N2 语义判别器 ---
    "judge": {
        # none | cloud | local —— 复用 seal 的端点配置
        "llm_mode": "none",
    },

    # --- 任务身份解析（跨工种适配的核心）---
    "scope": {
        # 启用稳定的作用域解析（按仓库根而非窗口标题识别任务）
        "enabled": True,
        # 标题里最长的可用段长度（超过说明是长文档标题，不适合做身份）
        "max_title_segment": 48,
        # 学习窗口：多久以内的文件事件可以用于反查仓库
        "learn_window_sec": 86400,
        # --- 指定项目目录（「主工作区」）---
        # 登记后这些目录的身份绝对稳定，不依赖窗口标题。
        # 形如：{"path": "E:/work/anchorproj", "name": "anchorproj"}
        "projects": [],
        # 语义亲和度：none | cloud | local
        # none 时完全用规则亲和度（跨工种适配能力下降，但实验不中断）
        "affinity_llm_mode": "none",
        # 同一 scope 的 LLM 调用冷却（秒）
        "affinity_cooldown_sec": 300,
    },

    # --- 主链路：断点封存 → 卡片生成 → 切回唤醒 ---
    "flow": {
        # 实验条件开关（对照实验三臂）
        #   baseline      —— 只采集、只测量、从不打扰（A0 基线臂）
        #   static_card   —— 固定时机弹卡（A1 对照臂）
        #   adaptive_card —— 自适应择时与颗粒度（A2 实验臂）
        "mode": "adaptive_card",
        # 离开工作区多久触发封存（秒）
        "leave_threshold_sec": 180,
        # 离开后至少多久回来才算「切回」（秒）
        "wake_threshold_sec": 5,
        # 异步封存线程数（1 = 串行，保证同一时刻只有一个 LLM 调用）
        "workers": 1,
        # 隐式采纳：卡片呈现后有产出即视为采纳（零摩擦）
        "implicit_adopt": True,
        # 切回时自动呈现卡片
        "show_on_wake": True,
        # 同一卡片再次弹出的冷却（秒）
        "popup_cooldown_sec": 600,
        # static_card 臂的固定触发间隔（秒）
        "static_trigger_sec": 300,
    },

    # ---- N1 封存 / LLM 压缩 ----
    "seal": {
        # LLM 模式：none | cloud | local
        "llm_mode": "none",
        "llm_model": "claude-sonnet-5-5",
        "llm_base_url": "",
        "llm_api_key_env": "ANCHOR_LLM_API_KEY",
        "llm_timeout_sec": 30,
        # 端点形态：auto | openai | anthropic
        # auto = 先试 OpenAI 形态（能用 `thinking:disabled` 关掉 reasoning），
        # 失败再回退 Anthropic 形态。
        "llm_shape": "auto",
        # 对带 reasoning 的模型族（deepseek/glm/qwen）下发 thinking:disabled，
        # 避免为「抽取式」任务烧思考 token（延迟与成本）。
        "llm_disable_thinking": True,
        # 单张卡片最多包含的文件条目数
        "max_files": 10,
        "max_urls": 8,
        "max_voice_notes": 2,
        # 卡片正文字数上限（超过则视为过长，触发重生成/降级）
        "max_body_chars": 220,
        # --- 硬约束：字段截断 ---
        # 单个字段字数上限（current_point / next_step）
        "max_field_chars": 90,
        # tried 最多几项
        "max_tried_items": 3,
        # tried 每项字数上限
        "max_tried_chars": 60,
        # 溯源校验的通过阈值（低于此值视为幻觉，降级到模板卡）
        "fidelity_threshold": 0.5,
    },

    # ---- N2 调度器 ----
    "scheduler": {
        # 每日自动浮窗提示预算
        "daily_budget": 12,
        # 中断时长低于此值不提示
        "min_interrupt_sec": 120,
        # 深流判定：近 N 分钟内产出事件数下限
        "flow_window_sec": 1200,
        "flow_min_events": 4,
        # 高熵阈值（归一化熵）
        "high_entropy_threshold": 0.75,
        # 无产出判定阈值（秒）
        "nopro_threshold_sec": 300,
        # --- 注意力漂移检测（ADHD 核心失效模式）---
        # 切换熵达到此值且长时间无产出 → 弹一句微提醒
        "drift_entropy_threshold": 0.6,
        # 持续无产出多久算「漂移」
        "drift_noro_sec": 300,
        # 窗口内至少这么多次注意力切换才判定
        "drift_min_switches": 6,
        # 两次漂移提醒之间的冷却（秒）
        "drift_cooldown_sec": 900,
        # 影子状态名单：只记录不弹窗。
        # 默认除「回归态」外全部走影子，保证 S1 主线只有断点恢复卡一种干预。
        # 设为空列表 [] 则恢复为「所有状态都直接干预」。
        "shadow_states": ["frustrated", "drifting", "stalled",
                          "avalanche", "overextended"],
    },

    # ---- 指标 ----
    "metrics": {
        # 切换熵的滑窗长度（秒）
        "entropy_window_sec": 3600,
        # TRL 超过此值视为「当日未返回」，单独统计而不并入均值
        "trl_cap_sec": 7200,
        # 判定「已回到工作区」所需的最小停留（秒）
        "return_min_dwell_sec": 30,
    },

    # ---- 隐私 ----
    "privacy": {
        # 窗口标题/URL 保留天数，之后降级为哈希
        "raw_retention_days": 30,
        # diff 摘要保留天数
        "diff_retention_days": 7,
        # 语境完整性黑名单（正则或子串，小写匹配）
        "blacklist": [
            "password", "1password", "bitwarden", "lastpass", "keepass",
            "bank", "银行", "paypal", "alipay", "支付宝", "wechat pay",
            "网银", "验证码", "2fa", "seed phrase", "助记词",
        ],
        # 脱敏时替换的 token 模式（正则）
        "redact_patterns": [
            r"(?i)(api[_-]?key|secret|token|password|passwd|pwd)\s*[=:]\s*\S+",
            r"(?i)bearer\s+[A-Za-z0-9._\-]+",
            r"\b[0-9a-fA-F]{32,}\b",
            r"\b[A-Za-z0-9_\-]{40,}\b",
        ],
        # 是否允许任何出网调用
        "allow_upload": False,
    },
}


def _deep_merge(base, override):
    """递归合并字典，override 优先。"""
    out = dict(base)
    for key, value in (override or {}).items():
        if key in out and isinstance(out[key], dict) and isinstance(value, dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _load_yaml(path):
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle) if yaml else {}
        return data or {}
    except Exception as exc:  # pragma: no cover
        print("[anchor] 配置读取失败 %s: %s" % (path, exc))
        return {}


def _apply_env(overrides):
    """环境变量覆盖：ANCHOR_LLM_MODE / ANCHOR_LLM_API_KEY / ANCHOR_DB_PATH 等。"""
    env_map = {
        "ANCHOR_LLM_MODE": ("seal", "llm_mode"),
        "ANCHOR_LLM_MODEL": ("seal", "llm_model"),
        "ANCHOR_LLM_BASE_URL": ("seal", "llm_base_url"),
        "ANCHOR_LLM_SHAPE": ("seal", "llm_shape"),
        "ANCHOR_ALLOW_UPLOAD": ("privacy", "allow_upload"),
        "ANCHOR_DAILY_BUDGET": ("scheduler", "daily_budget"),
    }
    for env_key, (section, key) in env_map.items():
        raw = os.environ.get(env_key)
        if raw is None:
            continue
        if isinstance(DEFAULTS[section][key], bool):
            overrides.setdefault(section, {})[key] = raw.strip().lower() in ("1", "true", "yes", "on")
        elif isinstance(DEFAULTS[section][key], int):
            try:
                overrides.setdefault(section, {})[key] = int(raw)
            except ValueError:
                pass
        else:
            overrides.setdefault(section, {})[key] = raw
    return overrides


class Config(dict):
    """点号访问的配置对象：cfg.seal.llm_mode / cfg["seal"]["llm_mode"]。"""

    def __getattr__(self, name):
        try:
            value = self[name]
        except KeyError:
            raise AttributeError(name)
        return Config(value) if isinstance(value, dict) else value

    def get_path(self, dotted, default=None):
        node = self
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def set_path(self, dotted, value):
        """按点号路径设置值（中间层不存在时自动创建）。"""
        parts = dotted.split(".")
        node = self
        for part in parts[:-1]:
            if part not in node or not isinstance(node[part], dict):
                node[part] = {}
            node = node[part]
        node[parts[-1]] = value
        return self


_CONFIG = None


def load_config(reload=False):
    """加载并缓存全局配置。"""
    global _CONFIG
    if _CONFIG is not None and not reload:
        return _CONFIG

    overrides = {}
    overrides = _deep_merge(overrides, _load_yaml(os.path.join(CONFIG_DIR, "config.yaml")))
    overrides = _deep_merge(overrides, _load_yaml(USER_CONFIG_PATH))
    overrides = _apply_env(overrides)

    merged = _deep_merge(DEFAULTS, overrides)
    merged = Config(merged)

    for path in (DATA_DIR, VAULT_DIR, LOG_DIR):
        if not os.path.isdir(path):
            os.makedirs(path)
    return merged


def as_config(cfg):
    """把任意 dict 转成支持点号访问的 Config。"""
    if cfg is None:
        return load_config()
    if isinstance(cfg, Config):
        return cfg
    if isinstance(cfg, dict):
        return Config(cfg)
    return cfg


def get_config():
    return load_config()
