"""稳定的任务身份（Task Scope）—— 修掉「频繁切窗就失效」的根本问题。

**为什么需要这一层**

原始实现从**窗口标题**推导工作区身份：

    "trl.py - anchorproj - Visual Studio Code"  →  code:trl
    "metrics.py - anchorproj - Visual Studio Code"  →  code:metrics

同一个项目、同一个 IDE，仅仅因为打开了不同文件，就变成了两个不同的「任务」。
程序员每切一次文件就是一个新任务 → 每切一次就封存一次 → 完全失效。

**正确的身份来源是「项目根」而不是「窗口标题」**

IDE 的窗口标题格式是  `<文件> - <项目> - <IDE>`，其中的**项目名是稳定的**。
而更可靠的来源是**仓库根路径** —— 文件事件天然带着 repo 路径。
所以策略是：

    文件事件（带 repo 路径）  →  学习「这个 app/这个标题片段 → 哪个仓库」
    焦点事件（只有标题）      →  用学到的映射反查，或从标题里取项目段

这样 VS Code 里切 20 个文件，scope 始终是 `repo:anchorproj` —— 一个。

**跨工种适配：不靠 app 名单，靠三层**

    第一层：结构信号（仓库根、文件路径、域名）—— 规则就能搞定，覆盖 80%
    第二层：语义亲和度（LLM 判断「这是同一任务的延续吗」）—— 解决跨工种
    第三层：降级兜底（规则路径）—— 永远可用，实验不中断

不同工种的差别只是「什么算工作」：
    程序员  VS Code + Stack Overflow + GitHub  → 都是工作
    律师    Word + Westlaw + DocuSign          → 都是工作
    设计师  Figma + Dribbble + Pinterest       → Figma/Dribbble 是工作，Pinterest 不是
    会计    Excel + 税务网站                    → 税务网站是工作

**规则层做不了这个判断** —— 只能靠语义。所以 LLM 在这里的职责非常明确：
**判断「这段活动和刚才那段是不是同一件事」。**

详见 `docs/主链路.md` 与 THEORY.md §T5。
"""

from __future__ import print_function

import json
import os
import re
import time

# --------------------------------------------------------------------------
# 应用别名 → 标题里应该被剔除的尾巴
#
# **不要靠穷举这张表来适配工种**（那是死路）——
# 真正可靠的做法见 `_strip_app_suffix`：
# 它先查别名表，查不到就用「与 app 名自身的词形比较」的通用启发式，
# 再查不到就把**最后一段**直接当项目名（绝大多数标题格式的最后一段
# 就是项目或文档名，app 名的前提是它和 app 名本身不像）。
#
# 这张表只是加速常见情况，不是正确性的前提。
# --------------------------------------------------------------------------
APP_ALIASES = {
    "code": ["visual studio code", "vscode", "vs code"],
    "code - insiders": ["visual studio code - insiders", "code insiders"],
    "cursor": ["cursor"],
    "windsurf": ["windsurf"],
    "trae": ["trae"],
    "pycharm": ["pycharm"],
    "pycharm64": ["pycharm"],
    "intellij": ["intellij idea", "intellij"],
    "idea64": ["intellij idea", "intellij"],
    "webstorm": ["webstorm"],
    "goland": ["goland"],
    "rider": ["rider"],
    "clion": ["clion"],
    "datagrip": ["datagrip"],
    "zed": ["zed"],
    "sublime_text": ["sublime text"],
    "visual studio": ["visual studio"],
    "devenv": ["visual studio"],
    "android studio": ["android studio"],
    "chrome": ["google chrome", "chrome"],
    "msedge": ["microsoft edge", "edge"],
    "firefox": ["firefox"],
    "brave": ["brave"],
    "opera": ["opera"],
    "safari": ["safari"],
    "winword": ["microsoft word", "word"],
    "excel": ["microsoft excel", "excel"],
    "powerpnt": ["microsoft powerpoint", "powerpoint"],
    "soffice": ["libreoffice"],
    "obsidian": ["obsidian"],
    "typora": ["typora"],
    "notion": ["notion"],
    "figma": ["figma"],
    "slack": ["slack"],
    "discord": ["discord"],
    "teams": ["microsoft teams", "teams"],
    "zoom": ["zoom"],
    "outlook": ["microsoft outlook", "outlook"],
    "thunderbird": ["thunderbird"],
    "acrobat": ["acrobat reader", "acrobat"],
    "photoshop": ["adobe photoshop", "photoshop"],
    "illustrator": ["adobe illustrator", "illustrator"],
    "premiere": ["adobe premiere pro", "premiere"],
    "terminal": ["windows terminal", "terminal"],
    "windowsterminal": ["windows terminal", "terminal"],
    "iterm": ["iterm", "iterm2"],
    "powershell": ["windows powershell", "powershell"],
    "explorer": ["file explorer", "explorer"],
    "finder": ["finder"],
    "onedrive": ["onedrive"],
    "datasift": ["datasift"],
    "word": ["microsoft word", "word"],
    "preview": ["preview"],
    "postman": ["postman"],
    "insomnia": ["insomnia"],
    "docker": ["docker desktop", "docker"],
    "wsl": ["ubuntu", "wsl"],
}

# 这些 app 的身份来自「域名/站点」而非文件名
BROWSER_APPS = {"chrome", "msedge", "firefox", "brave", "opera", "safari",
                "browser", "edge"}

# 标题里常见的连接符
_SEP = re.compile(r"\s+[-–—|·]\s+")
_TRIM_NOISE = re.compile(
    r"(?i)^\s*(\(.*?\)|\[.*?\]|[-–—|·])\s*|\s*(\(.*?\)|\[.*?\])\s*$")


def normalize_app(app_name):
    if not app_name:
        return ""
    name = str(app_name).strip().lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return re.sub(r"\s+", " ", name)


def _segments(title):
    """把窗口标题拆成段。"""
    if not title:
        return []
    cleaned = _TRIM_NOISE.sub("", str(title)).strip()
    parts = [p.strip() for p in _SEP.split(cleaned) if p.strip()]
    return parts


def _strip_app_suffix(segments, app):
    """剔除标题末尾的应用名段。

    **三层策略**（保证不依赖穷举名单）：
    1. 别名表命中 → 剔除
    2. 通用启发式：末段与 app 名「词形相近」→ 剔除
       （cursor/cursor、code/code、chrome/google chrome …）
    3. 兜底：末段若**不像** app 自身的词，就当项目名保留

    第 3 步是关键：绝大多数标题格式是 `<文件> - <项目> - <APP>`，
    最后一段是 APP。而「像不像 app 词」的判断比穷举别名可靠得多，
    因为它对新 app 也成立。
    """
    if not segments:
        return segments
    app = normalize_app(app)
    aliases = APP_ALIASES.get(app, [])

    out = list(segments)
    for _ in range(2):
        if not out:
            break
        last = out[-1].lower().strip()

        # 1) 别名表
        if any(last == alias or last.startswith(alias) for alias in aliases):
            out.pop()
            continue

        # 2) 通用启发式：末段与 app 名词形相近
        if _looks_like_app_name(last, app):
            out.pop()
            continue

        break
    return out


def _looks_like_app_name(segment, app):
    """末段是否就是 app 自身（不靠穷举）。

    判据：
    - 完全等于 app 名
    - 去掉常见后缀后等于 app 名（"code.exe"、"vscode"）
    - app 名是末段的**词前缀**（"cursor" ⊂ "cursor editor"）
    - 末段是 app 名的后缀（"visual studio code" 以 "code" 结尾）
    """
    seg = re.sub(r"[^a-z0-9]+", "", segment)
    name = re.sub(r"[^a-z0-9]+", "", app)
    if not seg or not name:
        return False
    if seg == name:
        return True
    # app 名出现在末段开头（cursor ⊂ cursoreditor）
    if seg.startswith(name):
        return True
    # 末段以 app 名结尾（visualstudiocode 以 code 结尾）
    if seg.endswith(name) and len(name) >= 3:
        return True
    return False


# --------------------------------------------------------------------------
class ScopeResolver(object):
    """把分散的事件解析成**稳定的任务身份**。

    职责：
    1. 从文件事件学习「app / 标题片段 → 仓库根」的映射
    2. 把焦点事件解析成 scope key（优先用学到的仓库）
    3. 提供 scope 之间的「结构亲和度」（规则层）
    """

    def __init__(self, cfg=None):
        from ..config import as_config

        self.cfg = as_config(cfg)
        scope_cfg = self.cfg.get_path("scope", {}) or {}
        self.enabled = bool(scope_cfg.get("enabled", True))
        # 标题里最长的可用段长度（超过说明是长文档标题，不适合做身份）
        self.max_title_segment = int(scope_cfg.get("max_title_segment", 48))
        # 学习窗口：多久以内的文件事件可以用于反查
        self.learn_window = float(scope_cfg.get("scope_learn_window_sec",
                                               scope_cfg.get("learn_window_sec",
                                                             86400)))

        self._app_repos = {}       # app -> repo root（最近用过的）
        self._token_repos = {}     # 标题片段（小写）-> repo root
        self._repo_scopes = {}     # repo root -> scope key
        self._learned_at = {}      # 键 -> 学习时刻
        # scope -> kind（"project" | "file" | "web" | "app"）
        # **必须显式记录**，不能从 slug 反推 —— slug 会剥掉扩展名，
        # 反推不出「这是文件名还是项目名」。
        self._scope_kinds = {}

        # --- 显式登记的项目目录（规格里的「指定项目目录」）---
        # 这些目录**优先**于自动学习，保证「主工作区」身份绝对稳定。
        self._projects = []        # [(abs_path, name, scope_key)]
        self._load_projects()

    # ------------------------------------------------------------------
    def _load_projects(self):
        """从配置加载「指定项目目录」。

        配置形如：
            scope:
              projects:
                - path: "E:/work/anchorproj"
                  name: anchorproj
                - path: "E:/work/adhdswitch"

        登记后，这些目录下的文件事件一律映射到固定 scope，
        不再依赖窗口标题 —— 这就是「主工作区」的定义方式。
        """
        raw = self.cfg.get_path("scope.projects", None)
        if not raw:
            return
        entries = []
        if isinstance(raw, (list, tuple)):
            for item in raw:
                if isinstance(item, str):
                    entries.append({"path": item})
                elif isinstance(item, dict):
                    entries.append(item)
        elif isinstance(raw, dict):
            for path, name in raw.items():
                entries.append({"path": path, "name": name})
        for entry in entries:
            path = entry.get("path") or entry.get("dir")
            if not path:
                continue
            abs_path = os.path.abspath(os.path.expanduser(str(path)))
            name = entry.get("name") or os.path.basename(abs_path.rstrip(
                os.sep)).lower()
            scope_key = entry.get("scope") or "repo:%s" % _slug(name)
            self._projects.append((abs_path, str(name).lower(), scope_key))
            self._repo_scopes[abs_path] = scope_key
            self._token_repos[str(name).lower()] = abs_path
            self._learned_at[str(name).lower()] = time.time()

    @property
    def projects(self):
        """已登记的项目列表（供 CLI 展示）。"""
        return [{"path": p, "name": n, "scope": s}
                for p, n, s in self._projects]

    def _match_project(self, path):
        """路径是否落在某个已登记项目里？返回 scope key。"""
        if not path:
            return None
        try:
            target = os.path.abspath(path).lower()
        except Exception:
            return None
        best = None
        for root, name, scope in self._projects:
            root_lower = root.lower()
            if target == root_lower or target.startswith(root_lower + os.sep):
                # 取最长匹配（子项目优先）
                if best is None or len(root_lower) > len(best[0]):
                    best = (root_lower, scope)
        if best:
            return best[1]
        # 文件在项目目录内但路径本身给的是文件 → 用父目录再试一次
        parent = os.path.dirname(target)
        return self._match_project(parent) if parent and parent != target else None

    # ------------------------------------------------------------------
    # 学习
    # ------------------------------------------------------------------
    def observe_file(self, path, repo, app=None, ts=None):
        """从文件事件学习映射。文件事件是唯一可靠的项目身份来源。"""
        if not path:
            return None
        ts = ts or time.time()

        # --- 已登记项目优先 ---
        scope = self._match_project(path)
        if scope:
            root = self._project_root_of(path)
            if root:
                self._app_repos[normalize_app(app)] = root if app else \
                    self._app_repos.get(normalize_app(app))
                self._learned_at[normalize_app(app)] = ts
            return scope

        if repo:
            repo = os.path.abspath(repo)
            base = os.path.basename(repo).lower()
            self._repo_scopes[repo] = "repo:%s" % base
            # 仓库目录名本身就是一个可识别的「项目片段」
            self._remember(base, repo, ts)
            # 仓库里的相对路径首段也可能是项目名（如 monorepo 的 packages/x）
            try:
                rel = os.path.relpath(path, repo)
            except ValueError:
                rel = ""
            if rel and not rel.startswith(".."):
                head = rel.split(os.sep)[0].lower()
                if head and head not in (".", ".."):
                    self._remember(head, repo, ts)
        if app:
            app = normalize_app(app)
            if repo:
                self._app_repos[app] = repo
                self._learned_at[app] = ts
        return self.resolve_repo_for_path(path, repo)

    def _match_registered(self, candidate):
        """候选项目名是否命中某个已登记项目。

        **必须按词边界匹配** —— 用子串匹配会导致登记的 "proj"
        吞掉 "otherproj"，把两个不同项目合并成一个任务。
        """
        if not candidate:
            return None
        for root, name, scope in self._projects:
            if not name:
                continue
            if _word_match(name, candidate):
                return scope
        return None

    def _project_root_of(self, path):
        """路径所属的已登记项目根目录。"""
        if not path:
            return None
        try:
            target = os.path.abspath(path).lower()
        except Exception:
            return None
        best = None
        for root, name, scope in self._projects:
            root_lower = root.lower()
            if target == root_lower or target.startswith(root_lower + os.sep):
                if best is None or len(root_lower) > len(best):
                    best = root
        return best

    def _remember(self, token, repo, ts):
        token = str(token).strip().lower()
        if not token or len(token) > self.max_title_segment:
            return
        # 同一个 token 指向不同仓库时，以最近学到的为准
        self._token_repos[token] = repo
        self._learned_at[token] = ts

    def resolve_repo_for_path(self, path, repo=None):
        """文件路径 → scope key。"""
        if repo:
            repo = os.path.abspath(repo)
            base = os.path.basename(repo).lower()
            self._repo_scopes[repo] = "repo:%s" % base
            return self._repo_scopes[repo]
        if not path:
            return None
        # --- 已登记项目（最可靠）---
        scope = self._match_project(path)
        if scope:
            return scope
        # --- 路径前缀命中已学习仓库 ---
        # 用「路径是否在仓库目录内」判断，**不能**用「同盘符」——
        # 同盘符会把 E:/Downloads 下的文件归到 E:/work/proj，
        # 那会凭空制造出一个不存在的归属，污染 TRL。
        target = os.path.abspath(path).lower()
        best = None
        for repo_root, scope in self._repo_scopes.items():
            root_lower = repo_root.lower()
            if target == root_lower or target.startswith(root_lower + os.sep):
                if best is None or len(root_lower) > len(best[0]):
                    best = (root_lower, scope)
        if best:
            return best[1]
        # 退而求其次：用路径中已知的项目名片段
        for token in self._token_repos:
            if token and token in path.lower():
                repo = self._token_repos[token]
                return self._repo_scopes.get(repo, "repo:%s" % os.path.basename(repo).lower())
        return None

    # ------------------------------------------------------------------
    # 解析
    # ------------------------------------------------------------------
    def resolve(self, app, title=None, url=None, path=None):
        """把一次活动解析成 scope key。

        优先级：
        1. 文件事件（带 path）→ 仓库根
        2. 浏览器（有 url）→ 域名
        3. 标题里的项目段 → 学到的仓库
        4. 标题里的项目段 → 降级为 app:项目名
        """
        if not self.enabled:
            return self._fallback(app, title, url, path)

        app = normalize_app(app)

        # 1) 文件路径 → 仓库
        if path:
            # **已登记项目优先**（最可靠）：路径落在登记目录里就是它。
            # 必须放在 resolve_repo_for_path 之前 —— 否则会掉进
            # 「同盘符最近的已学习仓库」那个回退逻辑，
            # 把所有文件都归到同一个项目（TRL 会完全失真）。
            scope = self._match_project(path)
            if scope:
                self._scope_kinds[scope] = "project"
                return scope
            scope = self.resolve_repo_for_path(path)
            if scope:
                self._scope_kinds[scope] = "project"
                return scope

        # 2) 浏览器 → 域名
        if url:
            host = _host_of(url)
            if host:
                return "web:%s" % host

        # 3) 标题 → 项目段
        segments = _strip_app_suffix(_segments(title), app)
        segments = [s for s in segments if len(s) <= self.max_title_segment]
        if segments:
            # 取最后一段作为项目候选（IDE: "<文件> - <项目> - <IDE>"）
            candidate = segments[-1].lower()

            # **已登记项目**：名称匹配即命中（最可靠，优先于自动学习）
            scope = self._match_registered(candidate)
            if scope:
                self._scope_kinds[scope] = "project"
                return scope

            # 学到的 token → 仓库（精确匹配）
            repo = self._token_repos.get(candidate)
            if repo:
                scope = self._repo_scopes.get(
                    repo, "repo:%s" % os.path.basename(repo).lower())
                self._scope_kinds[scope] = "project"
                return scope

            # 候选段像是**文件名**（"a.py"）→ 说明标题没给项目名，
            # 这时用「这个 app 最近在哪个仓库」的映射。
            if _looks_like_filename(candidate):
                repo = self._app_repos.get(app)
                if repo and self._fresh(app):
                    scope = self._repo_scopes.get(
                        repo,
                        "repo:%s" % os.path.basename(repo).lower())
                    self._scope_kinds[scope] = "project"
                    return scope
                scope = "%s:%s" % (app, _slug(candidate))
                self._scope_kinds[scope] = "file"
                return scope

            # 候选段是一个**项目名**（不是文件名）→ 标题优先。
            # 这一步很关键：否则在 Cursor 里打开两个项目会被 app→repo
            # 映射强行合并成同一个任务，TRL 会被污染。
            #
            # 匹配必须**按词边界**：不能用子串包含，
            # 否则 token "proj" 会吞掉候选 "otherproj"，
            # 把两个不同项目合并成一个任务。
            for token, token_repo in self._token_repos.items():
                if token and _word_match(token, candidate):
                    scope = self._repo_scopes.get(
                        token_repo,
                        "repo:%s" % os.path.basename(token_repo).lower())
                    self._scope_kinds[scope] = "project"
                    return scope
            scope = "%s:%s" % (app, _slug(candidate))
            self._scope_kinds[scope] = "project"
            return scope

        # 4) 兜底
        scope = self._fallback(app, title, url, path)
        self._scope_kinds.setdefault(scope, "app")
        return scope

    def kind_of(self, scope):
        """scope 的种类：project / file / web / app。

        未记录时按 key 前缀猜一个，并缓存。
        """
        if scope in self._scope_kinds:
            return self._scope_kinds[scope]
        if not scope:
            return "app"
        prefix = scope.split(":", 1)[0]
        kind = {"repo": "project", "web": "web"}.get(prefix, "app")
        self._scope_kinds[scope] = kind
        return kind

    def _fresh(self, key):
        learned = self._learned_at.get(key)
        if learned is None:
            return False
        return (time.time() - learned) < self.learn_window

    def _fallback(self, app, title, url, path):
        """完全学不到映射时的兜底（退回到原始行为）。"""
        app = normalize_app(app)
        if url:
            host = _host_of(url)
            if host:
                return "web:%s" % host
        if path:
            base = os.path.basename(path)
            stem = os.path.splitext(base)[0]
            if stem:
                return "%s:%s" % (app, _slug(stem))
        segments = _strip_app_suffix(_segments(title), app)
        if segments:
            return "%s:%s" % (app, _slug(segments[-1].lower()))
        return app or "unknown"

    # ------------------------------------------------------------------
    # 亲和度（规则层）
    # ------------------------------------------------------------------
    def affinity(self, scope_a, scope_b):
        """两个 scope 的**结构亲和度**。

        返回：
            "same"     —— 明确是同一个任务（同一仓库 / 同一站点）
            "related"  —— 可能是同一任务（同一 app 的不同文件 / 相邻站点）
            "different"—— 明确不同

        这是 LLM 之前的**规则基线**。规则判为 related 的情况才值得调 LLM。
        """
        if not scope_a or not scope_b:
            return "different"
        if scope_a == scope_b:
            return "same"

        # --- 名字部分相同 → 同一个任务 ---
        # scope 格式是 "<前缀>:<名字>"。前缀会随学习过程变化
        # （例如 code:anchorproj → repo:anchorproj），
        # 但名字部分（项目名）才是稳定的。
        name_a = scope_a.split(":", 1)[-1]
        name_b = scope_b.split(":", 1)[-1]
        if name_a and name_a == name_b:
            # 同一个名字，但**前缀不同**（不同工具）→ 仍是同一个任务
            # （例如 code:proj 与 winword:proj 可能是同一项目的不同环节）
            return "same"

        a_repo = scope_a.startswith("repo:")
        b_repo = scope_b.startswith("repo:")
        if a_repo and b_repo:
            # 两个不同仓库 = 不同任务（名字已经比过了，不相等）
            return "different"

        a_web = scope_a.startswith("web:")
        b_web = scope_b.startswith("web:")
        if a_web and b_web:
            # 同一站点（可能是不同页面）
            return "related"

        a_app = scope_a.split(":", 1)[0]
        b_app = scope_b.split(":", 1)[0]
        if a_app == b_app:
            # 同一个 app。用**记录下来的种类**判断，而不是从 slug 反推
            # （slug 已剥掉扩展名，反推不出「文件名」还是「项目名」）：
            # - 两个都是「文件名」→ 同一项目的不同文件 → related
            # - 两个都是「项目名」→ 不同项目 → different
            # 必须区分清楚：把 projA / projB 当成 related，
            # 会让不同项目的活动混在一起，TRL 直接失真。
            kind_a = self.kind_of(scope_a)
            kind_b = self.kind_of(scope_b)
            if kind_a == "file" and kind_b == "file":
                return "related"
            return "different"

        # 一个是仓库、一个是网页 —— 典型的「查文档」模式
        if (a_repo and b_web) or (b_repo and a_web):
            return "related"

        return "different"


def _host_of(url):
    try:
        from urllib.parse import urlsplit

        host = urlsplit(url).netloc.replace("www.", "")
        return host.lower() or None
    except Exception:
        return None


def _word_match(token, candidate):
    """token 是否作为**完整词**出现在 candidate 里。

    "proj" 匹配 "proj" / "proj-web" / "web-proj" ✓
    "proj" 不匹配 "otherproj" / "projection" ✗
    —— 子串包含会把不同项目合并，是最严重的失真来源。
    """
    if not token or not candidate:
        return False
    if token == candidate:
        return True
    pattern = r"(^|[-_\s.])%s($|[-_\s.])" % re.escape(token)
    return bool(re.search(pattern, candidate))


def _has_extension(text):
    """名字里是否带文件扩展名（a.py / trl.rs / main.ts ...）。"""
    raw = str(text).strip()
    if not raw:
        return False
    ext = os.path.splitext(raw)[1]
    return bool(ext) and len(ext) <= 6


def _looks_like_filename(text):
    """这一段看起来像**文件名**（而不是项目名）。

    判据很严：必须有文件扩展名。
    因为 "projA" / "anchorproj" 这类**没有扩展名**的短词，
    在 IDE 标题里几乎总是项目名，而不是文件名。
    （如果误判成文件名，就会用「这个 app 最近在哪个仓库」去覆盖，
    导致 Cursor 里两个不同项目被合并 —— 那是最严重的失真。）
    """
    raw = str(text).strip()
    if not raw:
        return False
    ext = os.path.splitext(raw)[1]
    return bool(ext) and len(ext) <= 6


def _slug(text):
    """归一化成安全的标识符。

    会去掉文件扩展名（main.py → main），与旧的 workspace_key_for 行为一致。
    保留非 ASCII 字符 —— 中文项目名（"会员改版"）不能被抹成空。
    """
    raw = str(text).strip().lower()
    # 去掉常见文件扩展名
    stem = os.path.splitext(raw)[0]
    if stem and len(stem) >= 2:
        raw = stem
    cleaned = re.sub(r"[^a-z0-9\u4e00-\u9fff\u3040-\u30ff]+", "", raw)
    return cleaned[:32] or "unknown"


# --------------------------------------------------------------------------
# 语义亲和度（LLM 层）
# --------------------------------------------------------------------------
AFFINITY_PROMPT = """你在判断两段工作活动**是不是同一件事**。

<<<此前的任务>>>
{first}

<<<刚发生的新活动>>>
{second}

请判断「刚发生的新活动」相对于「此前的任务」属于哪种关系：
- "continue"：同一任务的延续（查资料、切到别的工具继续做同一件事、短暂走开再回来）
- "new"      ：一个新的、独立的任务（跟此前的任务没有实质关系）
- "unknown"  ：信息不足，无法判断

规则：
1. 只根据给定信息判断，不要臆测。
2. 程序员在 IDE 与 Stack Overflow / GitHub 之间切换，通常是 "continue"。
3. 打开一个与此前任务毫无关系的文档、进入另一个项目、开始娱乐性浏览，通常是 "new"。
4. 只输出一个 JSON 对象，不要解释文字。

输出格式：{{"verdict": "continue|new|unknown", "reason": "一句话理由"}}
"""


class AffinityJudge(object):
    """用 LLM 判断「这段活动是不是刚才那件事的延续」。

    这是 LLM 在整个系统里最核心、也最不可替代的职责：
    **规则层只能看到 app 名与标题，判断不了语义上的延续关系。**

    例：律师在看 Word 合同 → 切到浏览器查「合同法 违约金 上限」
        规则看到 app 变了（word → chrome）→ 认为是新任务
        LLM 看到 URL 与标题 → 知道这是同一个任务的查证 → "continue"

    例：律师在看 Word 合同 → 切到浏览器看「电动车骑行 攻略」
        规则同样看不出区别
        LLM 能看出这与合同毫无关系 → "new"

    **没有 LLM 时的行为**：返回 "unknown"，
    调用方退回到规则亲和度（ScopeResolver.affinity）。实验永不中断。
    """

    def __init__(self, cfg=None, client=None, privacy=None):
        from ..config import as_config
        from ..storage.privacy import PrivacyFilter

        self.cfg = as_config(cfg)
        # 语义亲和度默认跟随主 LLM 模式 —— 开了 LLM 就应该用上，
        # 否则跨工种适配能力会白白丢掉。
        self.mode = self.cfg.get_path("scope.affinity_llm_mode") or \
            self.cfg.get_path("seal.llm_mode", "none")
        if self.mode not in ("cloud", "local"):
            self.mode = "none"
        self.cooldown = float(self.cfg.get_path("scope.affinity_cooldown_sec", 300))
        self.min_segments = int(self.cfg.get_path("scope.affinity_min_segments", 2))
        # 每小时最多调用多少次（限流：LLM 不能成为系统瓶颈）
        self.max_calls_per_hour = int(
            self.cfg.get_path("scope.affinity_max_calls_per_hour", 60))
        self._client = client
        self.privacy = privacy or PrivacyFilter(self.cfg)
        self._cache = {}       # (scope_a, scope_b, 内容签名) -> {verdict, ts}
        self._calls = []       # 调用时刻（用于限流）
        self.last_error = None

    @property
    def enabled(self):
        return self.mode in ("cloud", "local")

    # ------------------------------------------------------------------
    def judge(self, scope_a, scope_b, first_segments=None, second_segments=None,
              now=None):
        """判断两个 scope 之间的关系。

        返回 "continue" / "new" / "unknown"。
        """
        now = now or time.time()

        # 缓存键要**包含内容**：判断依据是活动内容，不是 scope id。
        # 同一对 scope 可能对应完全不同的活动（先查违约金、后查麻辣烫），
        # 只按 scope 缓存会串味。
        key = (scope_a, scope_b, _content_signature(first_segments,
                                                     second_segments))

        cached = self._cache.get(key)
        if cached and (now - cached["ts"]) < self.cooldown:
            return cached["verdict"]

        if not self.enabled:
            return "unknown"

        first_text = "\n".join(first_segments or [scope_a])
        second_text = "\n".join(second_segments or [scope_b])
        if len(first_segments or []) < 1 or len(second_segments or []) < 1:
            return "unknown"

        # 全局限流：避免 LLM 被高频调用（无论内容是否重复）
        if self._calls_in_window(now) >= self.max_calls_per_hour:
            return "unknown"

        prompt = AFFINITY_PROMPT.format(first=first_text, second=second_text)
        prompt = self.privacy.prepare_for_llm(prompt)

        text = self._call(prompt)
        self._calls.append(now)
        if not text:
            return "unknown"

        verdict = _parse_verdict(text)
        self._cache[key] = {"verdict": verdict, "ts": now}
        return verdict

    def _calls_in_window(self, now):
        """最近一小时的调用次数（用于限流）。"""
        cutoff = now - 3600
        self._calls = [t for t in self._calls if t >= cutoff]
        return len(self._calls)

    def _call(self, prompt):
        from .llm_client import LLMClient, LLMError

        try:
            if self._client is None:
                self._client = LLMClient(self.cfg)
            if self.mode == "cloud":
                return self._client.complete(prompt, max_tokens=200)
            client = LLMClient(self.cfg, shape="openai")
            client.base_url = (self.cfg.get_path("seal.llm_base_url", "")
                               or "http://localhost:11434/v1").rstrip("/")
            client.model = self.cfg.get_path("seal.llm_model", "qwen2.5:7b")
            client.timeout = 60
            return client.complete(prompt, shape="openai", max_tokens=200)
        except LLMError as exc:
            self.last_error = exc
            return None
        except Exception as exc:
            self.last_error = exc
            return None


def _content_signature(first_segments, second_segments):
    """活动内容的轻量签名（用于缓存键，避免不同内容互相串味）。"""
    parts = list(first_segments or []) + list(second_segments or [])
    joined = " ".join(str(p) for p in parts).lower()
    return hash(joined) & 0xFFFFFFFF


def _parse_verdict(text):
    if not text:
        return "unknown"
    raw = str(text).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        try:
            data = json.loads(raw[start:end + 1])
            verdict = str(data.get("verdict") or "").lower()
            if verdict in ("continue", "new", "unknown"):
                return verdict
        except Exception:
            pass
    lowered = raw.lower()
    for word in ("continue", "new", "unknown"):
        if word in lowered:
            return word
    return "unknown"
