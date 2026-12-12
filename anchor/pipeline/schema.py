"""统一事件 Schema —— 所有采集器的唯一写入契约。

设计要点：
- 单一 `events` 表保证后续指标计算与 LLM 上下文一致（见 MVP_SPEC.md §2）。
- `workspace_key` 在采集时就绑定，避免指标层再做模糊归属。
- `sensitivity` 字段承载语境完整性过滤：0=普通 1=敏感 2=禁止上传。
"""

from __future__ import print_function

# 事件类型
FOCUS_CHANGE = "focus_change"
WEB_VISIT = "web_visit"
FILE_CHANGE = "file_change"
GIT_COMMIT = "git_commit"
GIT_DIFF = "git_diff"
SHELL_CMD = "shell_cmd"
VOICE_NOTE = "voice_note"
EDITOR_STATE = "editor_state"
NUDGE_SHOWN = "nudge_shown"
NUDGE_ACCEPTED = "nudge_accepted"
NUDGE_DISMISSED = "nudge_dismissed"
RESTORE_EXECUTED = "restore_executed"
NUDGE_AUTO_HIDDEN = "nudge_auto_hidden"
# 影子状态：只记录、不弹窗（用于验证状态判别本身的准确率）
STATE_SHADOW = "state_shadow"

EVENT_KINDS = (
    FOCUS_CHANGE, WEB_VISIT, FILE_CHANGE, GIT_COMMIT, GIT_DIFF, SHELL_CMD,
    VOICE_NOTE, EDITOR_STATE, NUDGE_SHOWN, NUDGE_ACCEPTED, NUDGE_DISMISSED,
    RESTORE_EXECUTED, NUDGE_AUTO_HIDDEN, STATE_SHADOW,
)

# 产出事件：TRL 的硬终点。只有这些事件被视为「产生了可观测产出」
PRODUCING_KINDS = (FILE_CHANGE, GIT_COMMIT, SHELL_CMD)

# 敏感度
SENS_NORMAL = 0
SENS_SENSITIVE = 1
SENS_FORBIDDEN = 2

# 字段说明（供 LLM 上下文与文档引用）
FIELD_DOC = {
    "id": "自增主键",
    "ts": "unix 时间戳（float，毫秒精度）",
    "kind": "事件类型",
    "app": "应用名（小写归一）",
    "window_title": "窗口标题（可配置截断/哈希）",
    "url": "浏览器 URL",
    "path": "文件绝对路径",
    "repo": "所属 git 仓库根目录",
    "payload": "其余结构化信息（dict，JSON 序列化）",
    "workspace_key": "归属的工作区标识",
    "sensitivity": "0=普通 1=敏感 2=禁止上传",
}


def make_event(kind, ts, app=None, window_title=None, url=None, path=None,
               repo=None, payload=None, workspace_key="", sensitivity=SENS_NORMAL):
    """构造标准事件字典。"""
    if kind not in EVENT_KINDS:
        raise ValueError("未知事件类型: %s" % kind)
    return {
        "ts": float(ts),
        "kind": kind,
        "app": app,
        "window_title": window_title,
        "url": url,
        "path": path,
        "repo": repo,
        "payload": payload or {},
        "workspace_key": workspace_key,
        "sensitivity": int(sensitivity),
    }


def is_producing(event):
    """该事件是否算作「可观测产出」。"""
    if event.get("kind") not in PRODUCING_KINDS:
        return False
    # 只读类 shell 命令不算产出
    if event.get("kind") == SHELL_CMD:
        cmd = (event.get("payload") or {}).get("command", "")
        read_only = ("cat ", "ls", "dir", "pwd", "echo ", "git log", "git diff",
                     "git status", "head", "tail", "type ")
        return not any(cmd.strip().lower().startswith(x) for x in read_only)
    return True
