"""实验条件开关：把「对照实验的三臂」固化进配置。

用户需求 §4：「在配置里预留实验条件开关（如 mode: baseline | static_card |
adaptive_card），这样后面做对照实验不用改核心代码」。

**三臂的设计**

| mode | 采集 | 卡片生成 | 择时 | 呈现 |
|---|---|---|---|---|
| `baseline` | 是 | 否 | 否 | 否 |
| `static_card` | 是 | 是 | 固定（离开 N 分钟必弹） | 是 |
| `adaptive_card` | 是 | 是 | 自适应（预算/深流保护/颗粒度） | 是 |

`baseline` 是**纯观测臂**：只采集、只算指标、从不打扰用户。
它是所有对照的基准线 —— 没有它就没有「干预是否有效」的答案。

**为什么必须做成配置而不是代码分支**
- N-of-1 实验要**跨天、跨会话**切换臂，代码分支做不到一致性
- 切换后数据里要能看出「这一天是哪个臂」，所以臂名会写进
  `anchors.mode` 与 `events.payload`
- 论文里要能说明「实验条件」这个自变量是怎么操纵的

**向后兼容**：旧配置里的 `scheduler.regime`（off/fixed/adaptive）仍然可用，
两者会合并 —— mode 决定「有没有卡片」，regime 决定「什么时候弹」。
"""

from __future__ import print_function

import os

# 三臂
MODE_BASELINE = "baseline"
MODE_STATIC = "static_card"
MODE_ADAPTIVE = "adaptive_card"

ALL_MODES = (MODE_BASELINE, MODE_STATIC, MODE_ADAPTIVE)

# 各臂对应的 scheduler regime
MODE_TO_REGIME = {
    MODE_BASELINE: "off",
    MODE_STATIC: "fixed",
    MODE_ADAPTIVE: "adaptive",
}


class ExperimentMode(object):
    """实验条件的统一入口。

    用法：
        mode = ExperimentMode(cfg, db)
        mode.current          # 'adaptive_card'
        mode.collect_enabled  # True
        mode.seal_enabled     # True
        mode.regime           # 'adaptive'
    """

    def __init__(self, cfg=None, db=None):
        from ..config import as_config

        self.cfg = as_config(cfg)
        self.db = db
        self._mode = None

    # ------------------------------------------------------------------
    @property
    def current(self):
        """当前实验臂。

        优先级：
        1. 本实例显式 set() 过的值（最高）
        2. 环境变量 ANCHOR_MODE（临时覆盖，方便命令行切换）
        3. 数据库 settings 里的 'mode'（运行时切换，跨会话持久）
        4. 配置文件 flow.mode
        5. 默认 adaptive_card
        """
        if self._mode in ALL_MODES:
            return self._mode
        env = os.environ.get("ANCHOR_MODE")
        if env in ALL_MODES:
            return env
        if self.db is not None:
            stored = self.db.get_setting("mode")
            if stored in ALL_MODES:
                self._mode = stored
                return stored
        configured = self.cfg.get_path("flow.mode")
        if configured in ALL_MODES:
            return configured
        return MODE_ADAPTIVE

    def set(self, mode, persist=True):
        """切换实验臂。"""
        if mode not in ALL_MODES:
            raise ValueError("未知 mode: %s（可选 %s）"
                             % (mode, ", ".join(ALL_MODES)))
        self._mode = mode
        if persist and self.db is not None:
            self.db.set_setting("mode", mode)
        return mode

    # ------------------------------------------------------------------
    @property
    def collect_enabled(self):
        """所有臂都要采集 —— 采集是测量的前提。"""
        return True

    @property
    def seal_enabled(self):
        """baseline 臂不封存（不生成卡片），其余臂封存。"""
        return self.current != MODE_BASELINE

    @property
    def show_enabled(self):
        """baseline 臂不呈现卡片。"""
        return self.current != MODE_BASELINE

    @property
    def regime(self):
        """对应的 scheduler regime。"""
        return MODE_TO_REGIME.get(self.current, "adaptive")

    @property
    def label(self):
        """人类可读的臂标签（写进日志与导出）。"""
        return {
            MODE_BASELINE: "A0 基线（只测不打扰）",
            MODE_STATIC: "A1 静态卡（固定时机）",
            MODE_ADAPTIVE: "A2 自适应卡（自适应时机）",
        }.get(self.current, self.current)

    # ------------------------------------------------------------------
    def static_trigger_sec(self):
        """static_card 臂的固定触发间隔（秒）。"""
        return float(self.cfg.get_path("flow.static_trigger_sec", 300))

    def describe(self):
        """返回当前配置的完整描述（写入日报与导出）。"""
        return {
            "mode": self.current,
            "label": self.label,
            "regime": self.regime,
            "collect": self.collect_enabled,
            "seal": self.seal_enabled,
            "show": self.show_enabled,
            "static_trigger_sec": (self.static_trigger_sec()
                                   if self.current == MODE_STATIC else None),
        }


def annotate_payload(payload, mode_obj, extra=None):
    """给事件 payload 打上实验臂标记。

    这样每个事件都能追溯到「当时是哪个臂」，做混合效应模型时
    可以把 mode 作为固定效应直接用。
    """
    if payload is None:
        payload = {}
    payload = dict(payload)
    payload["mode"] = mode_obj.current
    if extra:
        payload.update(extra)
    return payload
