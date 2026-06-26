# -*- coding: utf-8 -*-
"""
ClaudeDeck Pro Max —— Claude Code 本地对话阅读器（含网页内对话 / 命令批准 / 分支对话）
- 纯 Python 标准库，零外部依赖，完全离线（手机推送 / 远程批准为可选项，默认关闭）
- 浏览器里阅读全部历史会话、网页内直接接着聊、对当前对话「分支」出干净的新话题
- 点「在终端中继续对话」会弹出新终端接着聊
- 可选配置见同目录 config.json（参考 config.example.json）
启动:  python claude_reader.py
"""
import json
import os
import re
import sys
import glob
import html
import subprocess
import threading
import webbrowser
import urllib.request
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, unquote

CLAUDE_DIR = os.path.join(os.path.expanduser("~"), ".claude")
PROJECTS_DIR = os.path.join(CLAUDE_DIR, "projects")
# Claude Code 按会话缓存的中文标题目录：title-cache/<sessionId>.json -> {"full":..,"short":..}
TITLE_CACHE_DIR = os.path.join(CLAUDE_DIR, "title-cache")

# ============================================================================
# 配置加载：默认值 -> 脚本同目录 config.json -> ~/.claude/claudedeck.config.json
# 任一文件缺失或 JSON 解析出错都【静默忽略】、保留默认值。所有可调项都集中在 CONFIG。
# 注意：推送(push)与远程批准(remote_approve)默认【全部关闭】——公开发布时不会向任何人
# 发消息、也不开放任何远程执行端点；要用得自己在 config.json 里打开并填上自己的凭据。
# 完整字段说明见同目录 config.example.json。
# ============================================================================
_DEFAULT_CONFIG = {
    "port": 8765,
    "default_cwd": "",                 # 新对话/默认工作目录；空 = 用户主目录
    "auto_approve_roots": [],          # 删除命令自动放行的工作区根（空 = 回退到 default_cwd）
    "protected_paths": [],             # 额外的保护区子串（与内置列表合并；命中即转人工批准）
    "browser": "edge",                 # 启动时自动开浏览器："edge" / "default" / "none"
    "push": {"enabled": False, "wxpusher": {"app_token": "", "uids": []}},
    "remote_approve": {"enabled": False, "shared_secret": ""},
}


def _deep_merge(base, over):
    """把 over 深合并进 base（就地修改）。嵌套 dict 递归合并，其余键直接覆盖。"""
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def _load_config():
    """读默认值，再依次叠加脚本同目录 config.json 与 ~/.claude/claudedeck.config.json。
    任一文件缺失或 JSON 出错都静默跳过、保留已有值。"""
    cfg = json.loads(json.dumps(_DEFAULT_CONFIG))   # 深拷贝默认值
    try:
        here = os.path.dirname(os.path.abspath(__file__))
    except Exception:
        here = os.getcwd()
    for p in (os.path.join(here, "config.json"),
              os.path.join(CLAUDE_DIR, "claudedeck.config.json")):
        try:
            with open(p, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict):
                _deep_merge(cfg, data)
        except Exception:
            continue
    return cfg


CONFIG = _load_config()
PORT = int(CONFIG.get("port", 8765) or 8765)

# ---- 网页内对话（在 reader 里接着历史会话聊）----
# claude 可执行文件：Windows 上是 npm 全局目录里的 claude.cmd
if os.name == "nt":
    CLAUDE_CMD = os.path.join(os.environ.get("APPDATA", ""), "npm", "claude.cmd")
    if not os.path.isfile(CLAUDE_CMD):
        CLAUDE_CMD = "claude.cmd"
else:
    CLAUDE_CMD = "claude"
# 权限策略（default 模式）：
#  - allowedTools 预批准只读 + 改文件 = 用户认可的「常规操作」，自动执行。
#  - 命令执行(Bash/PowerShell)既不放行也【不】拉黑：default 模式下它需要许可，非交互无人
#    应答 -> 自动拒绝，并在 permission_denials 里留下【带完整命令】的记录，前端据此弹
#    「批准并执行」。（实测：拉黑 shell 会让模型绕道子代理；acceptEdits 又会自动跑 shell。）
#  - 真正拉黑的是能绕过限制/制造噪音的子代理与技能。
CHAT_ALLOWED = ["Read", "Grep", "Glob", "LS", "Edit", "Write", "MultiEdit",
                "NotebookEdit", "TodoWrite", "WebFetch", "WebSearch"]
# Workflow（多代理编排）也拉黑：它是给完整终端用的，阅读器只能代跑 shell 命令、跑不了 JS 脚本，
# 不拉黑的话会冒充成「待批准命令」弹出一段没法批准执行的原始脚本。
CHAT_DENIED = ["Task", "Agent", "Skill", "Workflow", "BashOutput", "KillShell"]
# 新对话的默认工作目录（决定 Claude 能访问哪些文件）：取自 config.json 的 default_cwd，
# 没配置则回退到当前用户主目录。绝不硬编码任何机器/个人专属路径。
DEFAULT_NEW_CWD = (CONFIG.get("default_cwd") or "").strip() or os.path.expanduser("~")

# ============================================================================
# 命令「自动放行」判定 —— 按能力（这条命令要干什么），而不是按名字
# ----------------------------------------------------------------------------
# 目标：安全的只读操作（读文件/列目录/搜索，甚至用 python 读 PDF/读数据）直接放行，
#   不必逐条点批准；只有【删文件 / 联网上传 / 起进程 / 动态执行】才转人工确认。
# 判定顺序（见 classify_command）：
#   1) 删除命令      -> 沿用「目标全在工作区内才放行、保护区/系统区人工」逻辑；
#   2) 含 & && || ` $() 或 > 写重定向 -> 一律人工（夹带副作用/外发的主要途径）；
#   3) 纯只读管道（每段首动词都是只读 cmdlet）-> 放行，读哪里都行（仅显示，无副作用）；
#   4) 解释器 python/node/py/pwsh -> 扫描其代码体（含 -c 内联与脚本文件内容），
#      没有危险能力关键字（联网/写删/起进程）才放行；
#   5) 其它认不出的命令 -> 人工（白名单思路）。
# 注意：这是【静态文本扫描，不是沙箱】。刻意混淆的代码（如 __import__('o'+'s')）能绕过；
#   适用威胁模型是「助手好心办事时别误删/误传」，不是对抗蓄意伪装。
# 修改/写文件（Edit/Write）已在 CHAT_ALLOWED 自动放行；对保护区文件的修改靠系统提示软约束。
# 工作区根可来自 config.json 的 auto_approve_roots；也可用环境变量 READER_AUTO_ROOTS
# 覆盖（分号分隔多个）；都没有则回退到 DEFAULT_NEW_CWD。
AUTO_DEL_VERBS = ("remove-item", "ri", "rm", "del", "erase", "rmdir", "rd")
# 命令文本里出现这些子串（不区分大小写）就绝不自动放行。内置一份系统/敏感目录清单，
# 再并上 config.json 的 protected_paths（用户可补自己的保护区，如某个不许误删的目录）。
_BUILTIN_PROTECTED = (
    "onedrive", "\\windows", "c:\\program files", "program files (x86)",
    "system32", "%systemroot%", "%windir%", "$env:windir", "$env:systemroot",
    ".claude", "appdata",
)
AUTO_PROTECTED_SUBSTR = _BUILTIN_PROTECTED + tuple(
    s.lower() for s in (CONFIG.get("protected_paths") or [])
    if isinstance(s, str) and s.strip()
)

def _auto_del_roots():
    raw = os.environ.get("READER_AUTO_ROOTS")
    if raw:
        items = raw.split(";")
    else:
        items = CONFIG.get("auto_approve_roots") or []
        if not items:
            items = [DEFAULT_NEW_CWD]
    roots = []
    for r in items:
        if not isinstance(r, str):
            continue
        r = r.strip()
        if r:
            roots.append(os.path.normcase(os.path.abspath(r)))
    return roots

def _path_inside_roots(path, wd, roots):
    """path 解析为绝对路径后，是否严格落在某个工作区根【之内】（删根目录本身不算）。"""
    try:
        if os.path.isabs(path):
            full = os.path.abspath(path)
        else:
            if not wd:
                return False
            full = os.path.abspath(os.path.join(wd, path))
    except Exception:
        return False
    full = os.path.normcase(full)
    for root in roots:
        if full == root:           # 删工作区根目录本身 -> 太危险，转人工
            return False
        if full.startswith(root + os.sep):
            return True
    return False

# 只读、无副作用的命令（本身不可能改文件/删文件/联网）——读哪里都可自动放行：
AUTO_SAFE_VERBS = (
    "get-content", "gc", "cat", "type", "get-childitem", "gci", "ls", "dir",
    "select-string", "sls", "findstr", "test-path", "resolve-path", "get-item",
    "get-itemproperty", "gp", "get-location", "pwd", "measure-object",
    "get-filehash", "format-table", "format-list", "ft", "fl",
    "select-object", "sort-object", "where-object", "get-help", "help", "man",
    "get-date", "echo", "write-output", "head", "tail", "wc", "file", "stat",
)
# 会被「扫描代码体」的解释器：放行与否取决于它要执行的代码里有没有危险能力。
AUTO_INTERP_VERBS = ("python", "python3", "py", "node", "pwsh", "powershell")
# 危险能力关键字：命令/代码文本里出现任一即转人工。长且独特者用子串匹配。
AUTO_DANGER_SUBSTR = (
    # —— 联网 / 上传 / 外发 ——
    "requests", "urllib", "httpx", "aiohttp", "http.client", "httplib",
    "socket", "ftplib", "smtplib", "paramiko", "boto3", "urlopen",
    "webclient", "websocket", "telnetlib", "xmlrpc", "downloadstring",
    "downloadfile", "uploadfile", "invoke-webrequest", "invoke-restmethod",
    "start-bitstransfer", "net.sockets", "system.net", "curl", "wget",
    "iwr ", "irm ", "send-mailmessage",
    # —— 写 / 删 文件 ——
    "remove-item", "rmtree", "os.remove", "os.unlink", "os.rmdir",
    "os.removedirs", "os.rename", "os.replace", "shutil.", "write_text",
    "write_bytes", ".unlink(", "out-file", "set-content", "add-content",
    "clear-content", "new-item", "move-item", "copy-item", "rename-item",
    ".write(", ".writelines(", "pickle.dump", "to_csv", "to_excel",
    "to_parquet", "savefig", "np.save", "tofile", "tee-object",
    ",'w", ', "w', ",'a", ', "a', ",'x", ",'wb", ",'ab",   # 写模式 open()
    # —— 起进程 / 动态执行 / 提权 ——
    "subprocess", "os.system", "os.popen", "popen(", "start-process",
    "invoke-expression", " iex ", "eval(", "exec(", "__import__",
    "compile(", "ctypes", "importlib", "marshal", "pty.", "os.exec",
    "schtasks", "diskpart", "takeown", "icacls", "reg add", "reg delete",
)

def _segment_verb(seg):
    seg = seg.strip()
    if not seg:
        return ""
    return seg.split()[0].strip('"\'').lower()

def _scan_danger(text):
    """文本里是否出现危险能力关键字（联网/写删/起进程）。命中返回该关键字，否则 None。"""
    low = text.lower()
    for s in AUTO_DANGER_SUBSTR:
        if s in low:
            return s
    # 短小的 shell 变更/删除动词用词边界匹配，避免误伤（如 python 的 .format()）
    if re.search(r"(?:^|[\s;(&|>])(rm|del|erase|rmdir|rd|mv|cp|move|copy|"
                 r"kill|taskkill|shutdown|format|net|sc)(?:[\s;)&|<>]|$)", low):
        return "shell-mutating-verb"
    return None

def _classify_delete(cmd, cwd):
    """删除命令：仅当目标全部落在工作区内（不触及保护区、无通配/上跳）才放行。"""
    low = cmd.lower()
    for s in AUTO_PROTECTED_SUBSTR:
        if s in low:
            return False
    roots = _auto_del_roots()
    wd = cwd if (cwd and os.path.isdir(cwd)) else None
    paths = []
    for t in cmd.strip().split()[1:]:
        if t.startswith("-"):                 # PowerShell/bash 选项，如 -Recurse -Force
            continue
        if re.fullmatch(r"/[a-zA-Z]+", t):    # cmd 短开关，如 /q /s /f
            continue
        p = t.strip('"\'')
        if not p:
            continue
        if ".." in p or "*" in p or "?" in p:  # 上跳 / 通配 -> 范围不确定，转人工
            return False
        paths.append(p)
    if not paths:
        return False
    return all(_path_inside_roots(p, wd, roots) for p in paths)

def classify_command(tool_name, tool_input, cwd):
    """判断一条待批准命令能否【自动放行】。保守：任何拿不准的情况都返回 False（人工批准）。"""
    if not isinstance(tool_input, dict):
        return False
    cmd = tool_input.get("command") or tool_input.get("cmd") or ""
    if not isinstance(cmd, str) or not cmd.strip():
        return False
    stripped = cmd.strip()
    verb0 = _segment_verb(stripped)

    # 1) 删除命令 -> 工作区内放行、保护区/通配/上跳人工
    if verb0 in AUTO_DEL_VERBS:
        return _classify_delete(stripped, cwd)

    # 2) 后台符/命令替换/反引号/&& ||/写重定向 -> 可夹带副作用或外发 -> 人工
    if re.search(r"`|\$\(|&&|\|\||>>?", stripped):
        return False
    if re.search(r"(?:^|[^&])&(?:[^&]|$)", stripped):   # 单独的 &（后台/调用运算符）
        return False

    # 3) 纯只读管道：每段首动词都是只读 cmdlet -> 放行（读哪里都行，仅显示无副作用）
    segs = [s for s in stripped.split("|") if s.strip()]
    if segs and all(_segment_verb(s) in AUTO_SAFE_VERBS for s in segs):
        return True
    if len(segs) > 1:        # 含管道但有非只读段 -> 人工
        return False

    # 4) 解释器命令：扫描代码体（含 -c 内联代码 / 脚本文件内容），无危险能力才放行
    if verb0 in AUTO_INTERP_VERBS:
        body = stripped
        wd = cwd if (cwd and os.path.isdir(cwd)) else None
        for t in stripped.split()[1:]:
            p = t.strip('"\'')
            if p.lower().endswith((".py", ".js", ".ps1")):
                full = p if os.path.isabs(p) else (os.path.join(wd, p) if wd else p)
                if not os.path.isfile(full):
                    return False              # 指向不存在/读不到的脚本 -> 无法判定 -> 人工
                try:
                    with open(full, encoding="utf-8", errors="ignore") as f:
                        body += "\n" + f.read()
                except Exception:
                    return False
        return _scan_danger(body) is None

    # 5) 其它认不出的命令 -> 人工（白名单思路）
    return False

def _annotate_auto(denials, cwd):
    """给一批待批准项补上 auto 标记（来自 CLI permission_denials 的没有这个字段）。"""
    out = []
    for d in (denials or []):
        if isinstance(d, dict) and "auto" not in d:
            d = dict(d)
            d["auto"] = classify_command(d.get("tool_name"), d.get("tool_input") or {}, cwd)
        out.append(d)
    return out

# 同一会话不允许并发对话：两个标签页同时 resume 同一个 .jsonl 会互相抢着追加而串台。
_CHAT_LOCK = threading.Lock()
_CHAT_ACTIVE = set()
# 正在跑的 claude 子进程：sid -> Popen。供「停止」按钮（/api/stop）按会话整棵杀掉。
_CHAT_PROC = {}


def _acquire_chat(sid):
    with _CHAT_LOCK:
        if sid in _CHAT_ACTIVE:
            return False
        _CHAT_ACTIVE.add(sid)
        return True


def _release_chat(sid):
    with _CHAT_LOCK:
        _CHAT_ACTIVE.discard(sid)


def _kill_proc_tree(p):
    """整棵杀掉一个子进程。Windows 上 p.terminate() 只杀 cmd 外壳、留下 node 子进程，
    必须用 taskkill /T 连同子孙一起杀。"""
    if p is None:
        return
    try:
        if p.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=0x08000000)
            else:
                p.terminate()
    except Exception:
        pass


def _reg_chat_proc(sid, p):
    with _CHAT_LOCK:
        _CHAT_PROC[sid] = p


def _unreg_chat_proc(sid, p):
    with _CHAT_LOCK:
        if _CHAT_PROC.get(sid) is p:
            del _CHAT_PROC[sid]


def kill_chat(sid):
    """「停止」按钮：杀掉该会话正在跑的 claude 子进程树。返回是否真有进程被杀。"""
    with _CHAT_LOCK:
        p = _CHAT_PROC.get(sid)
    if p is None:
        return False
    _kill_proc_tree(p)
    _unreg_chat_proc(sid, p)
    return True

# 批量生成中文标题/简称的脚本会留下一堆一次性"起名"会话，首句就是这些指令——属噪音，过滤掉
JUNK_PREFIXES = (
    "根据以下对话信息生成中文标题",
    "只输出四个汉字",
    "把下面内容压成",
)


def iter_lines(path):
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except Exception:
                continue


# 元信息扫描缓存：path -> (size, mtime, result)。
# /api/sessions 每 5 秒轮询一次，要把全部会话 jsonl（上百个、几十 MB）逐行 json.loads 重扫；
# 纯 Python 解析长时间持有 GIL，会把同进程里正在跑的 /api/chat 流式线程憋住（输出卡顿、刷新才一股脑出）。
# 文件大小或 mtime 没变就直接返回上次结果，绝大多数会话每轮都命中缓存 -> 轮询变廉价、不再抢占流式。
_SCAN_CACHE = {}


def scan_session(path):
    """读取一个 .jsonl，提取元信息（不解析全部正文，快）。带 (size,mtime) 缓存。"""
    try:
        st = os.stat(path)
        key = (st.st_size, st.st_mtime)
        hit = _SCAN_CACHE.get(path)
        if hit and hit[0] == key[0] and hit[1] == key[1]:
            return hit[2]
    except OSError:
        key = None
    meta = _scan_session_impl(path)
    if key is not None:
        _SCAN_CACHE[path] = (key[0], key[1], meta)
    return meta


def _scan_session_impl(path):
    sid = os.path.splitext(os.path.basename(path))[0]
    title = None
    first_user = None
    cwd = None
    branch = None
    version = None
    ts_first = None
    ts_last = None
    msg_count = 0
    for o in iter_lines(path):
        t = o.get("type")
        if t == "ai-title" and o.get("aiTitle"):
            title = o["aiTitle"]
        ts = o.get("timestamp")
        if ts:
            if ts_first is None:
                ts_first = ts
            ts_last = ts
        if t in ("user", "assistant"):
            m = o.get("message") or {}
            if m.get("role") in ("user", "assistant"):
                msg_count += 1
            if cwd is None and o.get("cwd"):
                cwd = o.get("cwd")
            if branch is None and o.get("gitBranch"):
                branch = o.get("gitBranch")
            if version is None and o.get("version"):
                version = o.get("version")
            if first_user is None and m.get("role") == "user":
                c = m.get("content")
                txt = None
                if isinstance(c, str):
                    txt = c
                elif isinstance(c, list):
                    for b in c:
                        if isinstance(b, dict) and b.get("type") == "text":
                            txt = b.get("text")
                            break
                if txt:
                    txt = txt.strip()
                    # 跳过系统注入的提醒/命令包裹
                    if txt and not txt.startswith("<"):
                        first_user = txt
    if not title:
        title = (first_user[:60] + "…") if first_user and len(first_user) > 60 else (first_user or "(无标题)")
    return {
        "id": sid,
        "title": title,
        "preview": (first_user[:120] if first_user else ""),
        "cwd": cwd or "",
        "branch": branch or "",
        "version": version or "",
        "ts_first": ts_first or "",
        "ts_last": ts_last or "",
        "count": msg_count,
        "mtime": os.path.getmtime(path),
        "path": path,
    }


def script_dir():
    try:
        return os.path.dirname(os.path.abspath(__file__))
    except Exception:
        return os.getcwd()


def load_titles():
    """加载中文标题映射 sid -> {short, full}。
    正源：~/.claude/title-cache/<sid>.json（会话级缓存，新对话会自动更新）。
    兜底：脚本同目录的 titles.json（分享场景，可选）。
    都用 utf-8-sig 兼容 PowerShell 生成的带 BOM 文件。
    """
    out = {}
    # 1) 直接读 title-cache 目录，逐会话取中文标题
    if os.path.isdir(TITLE_CACHE_DIR):
        for fp in glob.glob(os.path.join(TITLE_CACHE_DIR, "*.json")):
            sid = os.path.splitext(os.path.basename(fp))[0]
            try:
                with open(fp, "r", encoding="utf-8-sig") as f:
                    o = json.load(f)
                full = (o.get("full") or "").strip()
                short = (o.get("short") or "").strip()
                if full or short:
                    out[sid] = {"short": short, "full": full}
            except Exception:
                continue
    # 2) 兜底：同目录 titles.json（仅当 title-cache 没读到时）
    if not out:
        fp = os.path.join(script_dir(), "titles.json")
        if os.path.isfile(fp):
            try:
                with open(fp, "r", encoding="utf-8-sig") as f:
                    data = json.load(f)
                for o in data:
                    sid = o.get("sid")
                    if sid:
                        out[sid] = {"short": o.get("short", ""), "full": o.get("full", "")}
            except Exception:
                pass
    return out


def project_label(proj_dir_name):
    # 目录名形如 C--myproject  ->  C:\myproject
    s = proj_dir_name
    if len(s) >= 2 and s[1:3] == "--":
        s = s[0] + ":\\" + s[3:]
    s = s.replace("--", "\\").replace("-", "\\") if False else s
    return s


def list_sessions():
    sessions = []
    titles = load_titles()
    handoff = _load_handoff()   # 「分支对话」的来源映射：新会话id -> {origin, origin_title,...}
    pattern = os.path.join(PROJECTS_DIR, "*", "*.jsonl")
    for path in glob.glob(pattern):
        try:
            meta = scan_session(path)
            if meta["count"] == 0:
                continue
            # 跳过"批量起名/取简称"脚本产生的一次性垃圾会话
            if (meta.get("preview") or "").lstrip().startswith(JUNK_PREFIXES):
                continue
            proj = os.path.basename(os.path.dirname(path))
            meta["project"] = proj
            meta["project_label"] = project_label(proj)
            # 英文原标题（aiTitle 或首句）保留为副标题；有中文则主标题用中文
            meta["en_title"] = meta["title"]
            ct = titles.get(meta["id"])
            meta["cn_title"] = (ct.get("full") if ct else "") or ""
            ho = handoff.get(meta["id"])   # 是「分支对话」吗？带上来源，列表里好区分
            meta["origin"] = (ho.get("origin") if ho else "") or ""
            meta["origin_title"] = (ho.get("origin_title") if ho else "") or ""
            sessions.append(meta)
        except Exception:
            continue
    # 按「会话里最后一条消息的时间」(ts_last) 倒序——这正是列表上显示的时间，单调递减不跳。
    # 不用文件 mtime：生成标题缓存/复制/同步等碰过文件就会刷新 mtime，导致老会话窜到顶上显乱。
    # ts_last 是统一格式的 ISO8601(UTC) 串，字典序==时间序；缺失的退回 mtime 作次级键，排最后。
    sessions.sort(key=lambda x: (x.get("ts_last") or "", x["mtime"]), reverse=True)
    return sessions


# 单个内容块送到前端的最大字符数。超大块（历史里读过的大文件、长日志、base64 图片等）
# 若原样塞进一个 JSON 串发给浏览器，r.json() 物化字符串会撑爆 V8 上限 ->「Invalid string length」，
# 整个会话就加载不出来。界面本来也只展示前 2000~4000 字符，故服务端先截断，既治本又省流量。
MAX_TEXT = 200_000   # 真·正文（assistant/user 文本、思考）：留足，几乎不会触顶
MAX_TOOL = 20_000    # 工具调用参数 / 工具结果：界面只显示开头，2 万字符足够「展开看详情」


def _clip(s, n):
    """把过长字符串截断到 n 字符，并标注原文长度。None -> 空串。"""
    if s is None:
        return ""
    if not isinstance(s, str):
        s = str(s)
    if len(s) > n:
        return s[:n] + "\n…（已截断，原文共 %d 字符）" % len(s)
    return s


def _clip_input(inp, n):
    """工具调用的入参里，逐个字符串字段截断（如 Write 的 content 可能上 MB）。"""
    if isinstance(inp, str):
        return _clip(inp, n)
    if not isinstance(inp, dict):
        return inp
    out = {}
    for k, v in inp.items():
        out[k] = _clip(v, n) if isinstance(v, str) else v
    return out


def _parse_blocks(content):
    """把一条 message 的 content 解析成前端可渲染的 blocks 列表。"""
    blocks = []
    if isinstance(content, str):
        if content.strip():
            blocks.append({"kind": "text", "text": _clip(content, MAX_TEXT)})
    elif isinstance(content, list):
        for b in content:
            if not isinstance(b, dict):
                continue
            bt = b.get("type")
            if bt == "text":
                if b.get("text", "").strip():
                    blocks.append({"kind": "text", "text": _clip(b["text"], MAX_TEXT)})
            elif bt == "thinking":
                if b.get("thinking", "").strip():
                    blocks.append({"kind": "thinking", "text": _clip(b["thinking"], MAX_TEXT)})
            elif bt == "tool_use":
                blocks.append({
                    "kind": "tool_use",
                    "name": b.get("name", "tool"),
                    "input": _clip_input(b.get("input", {}), MAX_TOOL),
                })
            elif bt == "tool_result":
                rc = b.get("content")
                if isinstance(rc, list):
                    parts = []
                    for p in rc:
                        if isinstance(p, dict) and p.get("type") == "text":
                            parts.append(p.get("text", ""))
                        elif isinstance(p, dict) and p.get("type") == "image":
                            parts.append("[图片]")
                    rc = "\n".join(parts)
                blocks.append({"kind": "tool_result", "text": _clip(rc, MAX_TOOL) if rc is not None else ""})
            elif bt == "image":
                blocks.append({"kind": "text", "text": "[图片]"})
    return blocks


def _branch_preview(blocks, n=48):
    """取一条消息的简短预览，给分支切换器当标签用。"""
    for b in blocks:
        if b.get("kind") == "text":
            t = (b.get("text") or "").strip()
            if t and not t.startswith("<"):
                return t[:n]
    for b in blocks:
        if b.get("kind") == "thinking":
            return "(思考)"
        if b.get("kind") == "tool_use":
            return "(调用 " + str(b.get("name", "")) + ")"
        if b.get("kind") == "tool_result":
            return "(工具结果)"
    return ""


def parse_session(path, picks=None):
    """分支感知地解析一个会话为前端可渲染的消息列表。

    Claude 会话 .jsonl 实为一片「森林」：随压缩/续接会出现多个**段**（各段的根 parentUuid
    为空或指向已不在文件里的节点），段内消息按 parentUuid 链成线；而编辑/回退重发会让段内
    某条**真实消息**（parent 在文件内）冒出多个子＝**分叉**，旧分支不删、原样留在文件里。
    老版直接按文件顺序平铺，会把同一分叉的新旧分支混在一起显示（重复、错乱）。

    本函数策略：**以文件顺序为主轴**（跨段把整段历史依次展开＝完整历史，与老版一致），
    仅在**真实分叉点**裁剪——默认只留「时间戳最新的子」那条分支，其余子的整棵子树隐藏，
    并在该处给出可切换的兄弟分支信息(forks)。`picks`（一组被选中的子消息 uuid）可让某些
    分叉改走指定的子，从而切换分支。
    返回 {messages, forks, branch_count}。messages 每条带 uuid，供前端定位分叉切换器。
    """
    picks = set(picks or [])
    nodes = {}          # uuid -> node
    children = {}       # parentUuid -> [uuid,...]（先文件顺序，后按 ts 排）
    order = []          # uuid 出现顺序（文件顺序≈时间顺序，作主轴）
    for o in iter_lines(path):
        t = o.get("type")
        if t not in ("user", "assistant"):
            continue
        m = o.get("message") or {}
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        if o.get("isSidechain"):
            continue   # 子代理侧链不参与用户对话分支（实测本机会话基本无此类）
        uuid = o.get("uuid")
        if not uuid:
            continue
        nodes[uuid] = {
            "uuid": uuid,
            "parent": o.get("parentUuid"),
            "role": role,
            "ts": o.get("timestamp", ""),
            "meta": bool(o.get("isMeta")),   # 运行时注入的「人话」，前端会跳过
            "blocks": _parse_blocks(m.get("content")),
        }
        children.setdefault(o.get("parentUuid"), []).append(uuid)
        order.append(uuid)

    if not nodes:
        return {"messages": [], "forks": [], "branch_count": 0}

    # 每个父的子按时间戳升序（最新在末尾）；同 ts 退回文件顺序
    file_pos = {u: i for i, u in enumerate(order)}
    for kids in children.values():
        kids.sort(key=lambda u: (nodes[u]["ts"] if u in nodes else "", file_pos.get(u, 0)))

    # 真实分叉点：parent 必须是**文件内的真实消息**且有 ≥2 个在文件内的子。
    # （parent 为空 / 指向文件外的，是「段边界」根，多个根是顺序段而非用户分支，不算分叉。）
    real_forks = {}     # parent_uuid -> [kid,...]（已按 ts 升序）
    for par, kids in children.items():
        if par in nodes:
            ks = [k for k in kids if k in nodes]
            if len(ks) >= 2:
                real_forks[par] = ks

    def live_kid(par):
        """该分叉默认走哪个子：picks 命中其一则用之（取最新被选），否则取时间戳最新的子。"""
        ks = real_forks[par]
        chosen = [k for k in ks if k in picks]
        return chosen[-1] if chosen else ks[-1]

    # 标记死分支：每个分叉里非 live 的子，其整棵子树全部隐藏
    dead = set()
    def mark_subtree(u):
        stack = [u]
        while stack:
            x = stack.pop()
            if x in dead:
                continue
            dead.add(x)
            for c in children.get(x, []):
                if c in nodes:
                    stack.append(c)
    for par in real_forks:
        live = live_kid(par)
        for k in real_forks[par]:
            if k != live:
                mark_subtree(k)

    # 默认消息：文件顺序，剔除死分支、保留有内容的；每条带 uuid
    messages = []
    for u in order:
        if u in dead:
            continue
        nd = nodes[u]
        if nd["blocks"]:
            messages.append({"uuid": u, "role": nd["role"], "ts": nd["ts"],
                             "blocks": nd["blocks"], "meta": nd["meta"]})

    # forks：只暴露**可见**分叉（其 parent 没落在被隐藏的死分支里），按主轴位置排序
    forks, branch_count = [], 1
    for par, ks in real_forks.items():
        if par in dead:
            continue
        branch_count += (len(ks) - 1)
        live = live_kid(par)
        opts = [{
            "head": k,                                  # 该分支的第一条消息 uuid（切换时回传）
            "preview": _branch_preview(nodes[k]["blocks"]),
            "ts": nodes[k]["ts"],
            "current": (k == live),
        } for k in ks]
        forks.append({"after_uuid": par, "options": opts})
    forks.sort(key=lambda f: file_pos.get(f["after_uuid"], 1 << 30))

    return {"messages": messages, "forks": forks, "branch_count": branch_count}


def find_path(sid):
    pattern = os.path.join(PROJECTS_DIR, "*", sid + ".jsonl")
    hits = glob.glob(pattern)
    return hits[0] if hits else None


def _recycle(path):
    """把文件送进回收站（可还原）。失败则退回直接删除。返回 'recycle'/'delete'。"""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            FO_DELETE = 3
            FOF_ALLOWUNDO = 0x40          # 进回收站而非彻底删除
            FOF_NOCONFIRMATION = 0x10     # 不再弹系统确认框
            FOF_SILENT = 0x4

            class SHFILEOPSTRUCTW(ctypes.Structure):
                _fields_ = [
                    ("hwnd", wintypes.HWND),
                    ("wFunc", wintypes.UINT),
                    ("pFrom", wintypes.LPCWSTR),
                    ("pTo", wintypes.LPCWSTR),
                    ("fFlags", ctypes.c_uint16),
                    ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", wintypes.LPVOID),
                    ("lpszProgressTitle", wintypes.LPCWSTR),
                ]
            op = SHFILEOPSTRUCTW()
            op.wFunc = FO_DELETE
            op.pFrom = os.path.abspath(path) + "\x00\x00"   # 双 NUL 结尾
            op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT
            rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
            if rc == 0 and not op.fAnyOperationsAborted:
                return "recycle"
        except Exception:
            pass
    os.remove(path)
    return "delete"


def delete_session(sid):
    """删除一个会话：会话 .jsonl 与对应的中文标题缓存一并送进回收站。"""
    path = find_path(sid)
    if not path:
        raise FileNotFoundError("会话不存在")
    method = _recycle(path)
    removed = [os.path.basename(path)]
    # 顺带清掉中文标题缓存（存在才删）
    tc = os.path.join(TITLE_CACHE_DIR, sid + ".json")
    if os.path.isfile(tc):
        try:
            _recycle(tc)
            removed.append(sid + ".json")
        except Exception:
            pass
    return {"method": method, "removed": removed}


def resume_session(sid, cwd):
    """在新的终端窗口里运行 claude --resume <sid>。"""
    # 安全：sid 来自 URL 且会被拼进 shell 命令，只允许会话 ID 的安全字符，防命令注入
    if not sid or not all(c.isalnum() or c in "-_" for c in sid):
        return
    if os.name == "nt":
        wd = cwd if cwd and os.path.isdir(cwd) else os.path.expanduser("~")
        # start 新开 cmd 窗口，/k 保持窗口，cd 到对应项目目录再 resume
        cmd = 'start "Claude Code" cmd /k "cd /d "{}" && claude --resume {}"'.format(wd, sid)
        subprocess.Popen(cmd, shell=True)
    else:
        wd = cwd if cwd and os.path.isdir(cwd) else os.path.expanduser("~")
        subprocess.Popen(
            ["x-terminal-emulator", "-e", "bash", "-c",
             "cd '{}' && claude --resume {}; exec bash".format(wd, sid)]
        )


def _popen_claude(args, cwd, stdin_text=None):
    # prompt 经 stdin 传入（不当命令行参数）：claude.cmd 是批处理，cmd.exe 会把参数里的
    # 换行当成命令分隔符 -> 多行 prompt 被截到第一行（批准后续聊永远多行，故每次都中招）。
    # 给这个 claude 子进程打个标记 CLAUDE_READER_NOTIFY=1：阅读器按【真实状态】自己推送
    # （待批准时推 waiting 而非 done）。若用户另外自行装了 Stop 钩子，钩子见到这个变量就该
    # 直接退出、别重复推；阅读器自己调 _push_notify 时不带这个变量。没装钩子时它无副作用。
    env = dict(os.environ)
    env["CLAUDE_READER_NOTIFY"] = "1"
    kw = dict(stdin=(subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL),
              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
              errors="replace", bufsize=1, env=env,
              cwd=(cwd if cwd and os.path.isdir(cwd) else None))
    if os.name == "nt":
        kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW，不弹黑窗
    p = subprocess.Popen(args, **kw)
    if stdin_text is not None:
        try:
            p.stdin.write(stdin_text)
            p.stdin.close()
        except Exception:
            pass
    return p


def _session_title(sid):
    """取会话的显示标题给推送当正文：优先中文标题缓存，否则英文/首句，都取不到返回空串。"""
    try:
        ct = load_titles().get(sid)
        if ct and (ct.get("full") or "").strip():
            return ct["full"].strip()
    except Exception:
        pass
    try:
        path = find_path(sid)
        if path:
            return (scan_session(path).get("title") or "").strip()
    except Exception:
        pass
    return ""


def _push_notify(state, sid, cwd):
    """每轮结束时把【真实状态】推到手机微信(WxPusher)：state="waiting"=在等你批准命令/回答
    问题，"done"=干净跑完了。

    隐私闸门：默认【关闭】。只有 config.json 里 push.enabled=true、且填了【你自己的】
    app_token 和 uids 时才会真正发送；任一缺失立即静默返回，不会向任何人发消息。
    全程用标准库 urllib 在后台守护线程里 POST，超时短、失败一律吞掉，不卡本轮收尾。"""
    push = CONFIG.get("push") or {}
    if not state or not push.get("enabled"):
        return
    wx = push.get("wxpusher") or {}
    app_token = (wx.get("app_token") or "").strip()
    uids = [u for u in (wx.get("uids") or []) if isinstance(u, str) and u.strip()]
    if not app_token or not uids:
        return
    remote_on = bool((CONFIG.get("remote_approve") or {}).get("enabled"))

    def _run():
        try:
            title = _session_title(sid) or (sid or "会话")
            head = "⏳ 在等你批准…" if state == "waiting" else "✅ 跑完了"
            lines = [head, "会话：" + title]
            # waiting 且开了远程批准：把「可远程批准项」的编号+命令带上，手机一看就知道回「yes 几」
            if state == "waiting" and remote_on:
                try:
                    with _REMOTE_LOCK:
                        items = [v for v in _REMOTE_PENDING.values() if v.get("sid") == sid]
                    for it in items:
                        cmds = it.get("cmds") or []
                        cmdtext = " ; ".join(c.get("command", "") for c in cmds).strip().replace("\n", " ")
                        if len(cmdtext) > 100:
                            cmdtext = cmdtext[:100] + "…"
                        lines.append("微信回 yes %s 批准：%s\n  命令：%s"
                                     % (it.get("token"), it.get("label", ""), cmdtext))
                except Exception:
                    pass
            content = "\n".join(lines)
            summary = (head + " " + title)[:99]   # WxPusher summary 上限 100 字
            payload = json.dumps({"appToken": app_token, "content": content,
                                  "summary": summary, "uids": uids,
                                  "contentType": 1}).encode("utf-8")
            req = urllib.request.Request(
                "https://wxpusher.zjiecode.com/api/send/message",
                data=payload, headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=8).read()
        except Exception:
            pass

    try:
        threading.Thread(target=_run, daemon=True).start()
    except Exception:
        pass


def _ask_questions(inp):
    """从 AskUserQuestion 的入参里取出 questions 列表。
    兼容它有时是字符串化的 JSON（实测 questions 可能是 '[{...}]' 这样的字符串）。"""
    qs = (inp or {}).get("questions")
    if isinstance(qs, str):
        try:
            qs = json.loads(qs)
        except Exception:
            qs = []
    return qs if isinstance(qs, list) else []


EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


# ===== 「分支对话 / 上下文接力」支持 =====
# 目标：对话太长后模型会“降智”（注意力被无关旧内容稀释）。从当前对话分支出一个干净的新会话、
# 只带和新问题相关的重点，让模型更聚焦。机制：自己组装开场白后用 chat_events(new=True) 建独立
# 会话，全程走公开 CLI，不碰 Claude 内部 jsonl。来源谱系记在阅读器自己的外部文件里（放 ~/.claude，
# 不污染脚本目录），损坏/缺失都不影响主功能。
HANDOFF_FILE = os.path.join(CLAUDE_DIR, "claudedeck_handoff_map.json")


def _load_handoff():
    try:
        with open(HANDOFF_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_handoff_entry(new_sid, info):
    """记录「新会话 -> 来源会话」映射（reader 自己的外部文件，不动 Claude 内部）。损坏不影响主功能。"""
    try:
        d = _load_handoff()
        d[new_sid] = info
        with open(HANDOFF_FILE, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
    except Exception:
        pass


def _get_handoff(sid):
    return _load_handoff().get(sid)


def _conversation_text(origin_sid, max_chars=120000):
    """把母会话拼成纯文本（只取问答正文，去掉思考/工具/系统注入），供“提炼”用。"""
    path = find_path(origin_sid)
    if not path:
        return ""
    try:
        res = parse_session(path)
    except Exception:
        return ""
    lines = []
    for m in res.get("messages", []):
        if m.get("meta"):
            continue
        role = "我" if m.get("role") == "user" else "Claude"
        texts = []
        for b in m.get("blocks", []):
            if b.get("kind") != "text":
                continue
            t = (b.get("text") or "").strip()
            if t and not t.startswith("<"):
                texts.append(t)
        body = "\n".join(texts).strip()
        if body:
            lines.append(role + "：" + body)
    full = "\n\n".join(lines)
    if len(full) > max_chars:   # 太长保留首尾（提炼是一次性，可接受）
        full = full[: int(max_chars * 0.55)] + "\n\n……（中间略）……\n\n" + full[-int(max_chars * 0.4):]
    return full


def extract_relevant(origin_sid, question, cwd, model=""):
    """针对新问题，从母会话里提炼相关重点。一次性调用 claude -p（非流式）收集文本。
    失败/为空返回空串，调用方据此降级为“只带问题、不带背景”。"""
    convo = _conversation_text(origin_sid)
    if not convo.strip():
        return ""
    prompt = (
        "你是一个上下文整理助手。下面【历史对话】是我和 Claude 之前的聊天记录。"
        "我现在要开一个新话题，问题是：\n【新问题】" + question + "\n\n"
        "请只从【历史对话】里，提炼出和这个新问题直接相关的关键事实、结论、数据和约定，"
        "整理成简洁清楚的要点（分条、客观陈述、保留必要细节）。与新问题无关的内容一律不要。"
        "只输出要点本身，不要寒暄、不要复述问题、不要说“好的”。\n\n"
        "【历史对话】\n" + convo
    )
    args = [CLAUDE_CMD, "-p"]
    if model:
        args += ["--model", model]
    try:
        p = _popen_claude(args, cwd, stdin_text=prompt)
        out = p.stdout.read()
        try:
            p.wait(timeout=180)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
    except Exception:
        return ""
    return (out or "").strip()


def _selected_text(origin_sid, uuids):
    """「我自己挑」模式：按选中的消息 uuid，取它们的问答**原文**（不提炼），按对话顺序拼成背景。"""
    path = find_path(origin_sid)
    if not path:
        return ""
    try:
        res = parse_session(path)
    except Exception:
        return ""
    sel = set(uuids or [])
    lines = []
    for m in res.get("messages", []):
        if m.get("uuid") not in sel or m.get("meta"):
            continue
        role = "我" if m.get("role") == "user" else "Claude"
        texts = []
        for b in m.get("blocks", []):
            if b.get("kind") != "text":
                continue
            t = (b.get("text") or "").strip()
            if t and not t.startswith("<"):
                texts.append(t)
        body = "\n".join(texts).strip()
        if body:
            lines.append(role + "：" + body)
    return "\n\n".join(lines)


def _assemble_handoff_prompt(summary, question):
    """把提炼的重点 + 新问题组装成结构化开场白（带角色框架，让模型当背景而非复述）。"""
    return ("【以下是我之前对话里、和当前问题相关的重点，供你理解背景，不必复述】\n"
            + summary.strip()
            + "\n\n【背景结束。请基于以上背景，回答我的新问题：】\n"
            + question.strip())


def chat_events(prompt, sid, cwd, new=False, effort="", model=""):
    """跑一轮 claude，逐条产出前端事件 dict。
    new=True 表示开全新会话（用 --session-id 创建）；否则 --resume 接着 sid 聊。
    effort：思考强度（low/medium/high/xhigh/max），空=用 CLI 默认。
    model：模型别名/全名（opus/sonnet/haiku 或完整 id），空=用 CLI/终端默认模型。
    权限：自动放行只读+改文件；命令执行类一律拦截 -> 进 permission_denials，由前端弹批准。
    """
    # 保护区提示语：从 config 的 protected_paths 动态拼出来，不写死任何机器/个人专属路径。
    _prot = [s for s in (CONFIG.get("protected_paths") or []) if isinstance(s, str) and s.strip()]
    prot_zone = (("、".join(_prot) + " 等受保护目录，以及任何系统文件/系统目录")
                 if _prot else "任何系统文件/系统目录、或工作区以外的目录")
    sysmsg = ("你正在一个网页阅读器里与用户对话。读文件、搜索、改文件都会自动执行；"
              "运行命令或删除文件需要用户在网页上逐条点「批准」后由阅读器代为执行。"
              "当你需要跑命令或删文件时，调用一次对应工具即可。"
              "【重要】如果命令工具返回「被阻止/blocked/权限」之类的错误，这是正常且预期的——"
              "它表示系统已经把这条命令交给用户去批准了，不是真正的失败。"
              "此时你【绝对不要】重试这条命令、不要换 shell 重写、不要改用子代理或其它工具去绕，"
              "因为每次重试都白白浪费 token 和时间。"
              "正确做法：用一两句话说明你想执行的命令和目的，然后【立即停下来】等用户批准，"
              "不要道歉、不要反复声明「被阻止」。"
              "调用命令工具时，description 字段务必用【简短中文大白话】写清你要做什么"
              "（例如「删除文件 note.txt」「修改 config.json」「安装依赖」），"
              "因为它会直接显示在用户的批准卡片上给外行看，不要写英文或贴原始命令。"
              "如果你需要向用户提问或让他做选择，可以调用 AskUserQuestion"
              "（阅读器会把它渲染成可点击的选项卡片，含多选和「其它」自定义输入），"
              "也可以直接用文字把问题列清楚；无论哪种，提问后都要停下等用户回复。"
              "【文件安全红线】删除你的工作区（即配置的默认工作目录）里你自己生成的文件，阅读器会自动放行、不必啰嗦；"
              "但凡是【修改或删除】" + prot_zone + "下的文件，"
              "你【必须先用 AskUserQuestion 或文字明确征得用户同意】再动手，绝不能擅自改删——这类文件多半不是你生成的，改坏了不可逆。"
              "【注意】阅读器里【跑不了】多代理编排（Workflow）和子代理（Task/Agent/Skill）——这些是给完整"
              "终端用的。如果任务确实需要它们，别去调用，直接用文字告诉用户：请点「在终端中继续对话」开一个终端窗口来跑。")
    args = [CLAUDE_CMD, "-p",
            "--output-format", "stream-json", "--verbose",
            ("--session-id" if new else "--resume"), sid,
            "--permission-mode", "default",
            "--allowedTools", *CHAT_ALLOWED,
            "--disallowedTools", *CHAT_DENIED,
            "--append-system-prompt", sysmsg]
    if effort in EFFORT_LEVELS:
        args += ["--effort", effort]
    if model:
        args += ["--model", model]
    if cwd and os.path.isdir(cwd):
        args += ["--add-dir", cwd]
    try:
        p = _popen_claude(args, cwd, stdin_text=prompt)
    except Exception as e:
        yield {"ev": "error", "text": "无法启动 claude：%s。请确认已安装 Claude Code 并在 PATH 里。" % e}
        return
    _reg_chat_proc(sid, p)   # 登记进程，供「停止」按钮按会话杀掉
    got = False
    # 硬闸：模型对「需批准的命令」(Bash/PowerShell 等不在白/黑名单里的工具)反复重试很烧
    # token。累计尝试到 CMD_ATTEMPT_CAP 次就掐断进程，只把去重后的待批准命令交给前端弹卡片。
    CMD_ATTEMPT_CAP = 2
    cmd_attempts = 0
    cmd_seen = set()
    cmd_uniq = []
    for line in p.stdout:
        line = line.strip()
        if not line:
            continue
        try:
            o = json.loads(line)
        except Exception:
            continue
        t = o.get("type")
        if t == "assistant":
            m = o.get("message") or {}
            for b in (m.get("content") or []):
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text" and (b.get("text") or "").strip():
                    got = True
                    yield {"ev": "text", "text": b["text"]}
                elif bt == "thinking" and (b.get("thinking") or "").strip():
                    yield {"ev": "thinking", "text": b["thinking"]}
                elif bt == "tool_use":
                    nm = b.get("name", "")
                    inp = b.get("input", {})
                    # AskUserQuestion：阅读器是纯文字聊天，把问题转成文字让用户直接回复，
                    # 别当成「待批准命令」弹卡片。抛出问题文字后结束本轮，等用户打字。
                    if nm == "AskUserQuestion":
                        # 阅读器原生支持问答工具：把结构化问题发给前端渲染成可点选项，
                        # 用户选完再把答案回喂给模型。抛出后结束本轮，等用户作答。
                        got = True
                        qs = _ask_questions(inp)
                        if qs:
                            yield {"ev": "ask", "questions": qs}
                        else:
                            yield {"ev": "text", "text": "（我想问你点事情，请直接打字回复。）"}
                        try:
                            p.terminate()
                        except Exception:
                            pass
                        yield {"ev": "result", "denials": cmd_uniq,
                               "text": "", "is_error": False}
                        try:
                            p.stdout.close()
                        except Exception:
                            pass
                        p.wait()
                        _unreg_chat_proc(sid, p)
                        return
                    yield {"ev": "tool_use", "name": nm, "input": inp}
                    # 需用户批准的命令类工具（既不自动放行，也没被硬拉黑）
                    if nm not in CHAT_ALLOWED and nm not in CHAT_DENIED:
                        cmd_attempts += 1
                        try:
                            key = nm + "|" + json.dumps(inp, ensure_ascii=False, sort_keys=True)
                        except Exception:
                            key = nm + "|" + str(inp)
                        if key not in cmd_seen:
                            cmd_seen.add(key)
                            cmd_uniq.append({"tool_name": nm, "tool_input": inp,
                                             "auto": classify_command(nm, inp, cwd)})
                        if cmd_attempts >= CMD_ATTEMPT_CAP:
                            try:
                                p.terminate()
                            except Exception:
                                pass
                            yield {"ev": "result", "denials": cmd_uniq,
                                   "text": "", "is_error": False, "capped": True}
                            try:
                                p.stdout.close()
                            except Exception:
                                pass
                            p.wait()
                            _unreg_chat_proc(sid, p)
                            return
        elif t == "result":
            # 合并：CLI 报的 denials + 我们沿途收集到的（去重）
            den = o.get("permission_denials") or []
            if not den and cmd_uniq:
                den = cmd_uniq
            # 保险：万一问答工具是以「权限拒绝」形式到达（而非 tool_use），也抠出来渲染成卡片
            rest = []
            for d in den:
                if isinstance(d, dict) and d.get("tool_name") == "AskUserQuestion":
                    qs = _ask_questions(d.get("tool_input") or {})
                    if qs:
                        got = True
                        yield {"ev": "ask", "questions": qs}
                        continue
                rest.append(d)
            rest = _annotate_auto(rest, cwd)   # 给每条补 auto 标记（工作区内删除可自动放行）
            yield {"ev": "result",
                   "denials": rest,
                   "text": o.get("result", ""),
                   "is_error": bool(o.get("is_error"))}
    err = ""
    try:
        err = p.stderr.read() or ""
    except Exception:
        pass
    p.wait()
    _unreg_chat_proc(sid, p)
    if not got and p.returncode not in (0, None):
        yield {"ev": "error", "text": (err.strip() or "claude 进程异常退出 (code %s)" % p.returncode)}


def run_command(command, cwd):
    """阅读器亲自执行用户批准的命令，返回 {ok, code, output}。"""
    wd = cwd if cwd and os.path.isdir(cwd) else os.path.expanduser("~")
    if os.name == "nt":
        args = ["powershell", "-NoProfile", "-NonInteractive", "-Command", command]
    else:
        args = ["bash", "-lc", command]
    try:
        r = subprocess.run(args, cwd=wd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=300)
        out = (r.stdout or "")
        if r.stderr:
            out += ("\n[stderr]\n" + r.stderr)
        return {"ok": True, "code": r.returncode, "output": out.strip() or "(无输出)"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": -1, "output": "命令超时(>300s)，已中止。"}
    except Exception as e:
        return {"ok": False, "code": -1, "output": "执行失败: " + str(e)}


# ============ 远程批准：手机/外部回 "yes 编号" → 阅读器代点批准并续跑 ============
# 思路：每轮结束若有「需人工批准的 shell 命令」(auto≠True)，登记进 _REMOTE_PENDING(给个短编号 token)。
# 外部(例如把微信里的 "yes 3" 转成一次 HTTP)调 /api/remote/approve，服务端就 run_command 跑掉
# 这条命令、把执行回执按和前端「批准」完全一样的格式喂回会话续跑一轮(chat_events resume)，并按新状态推通知。
#
# 【安全红线】这个端点会在本机【真的执行】被批准的 shell 命令。因此它默认【完全关闭】
# （config.json 里 remote_approve.enabled 默认 false，关闭时所有 /api/remote/* 一律回 404）。
# 即便开启，也必须满足两条：① 服务只绑 127.0.0.1（本机回环，外网打不到）；
# ② 每次 /api/remote/approve 必须带上和 config.json 里 shared_secret 一致的密钥
# （JSON 体 secret 字段或 X-Reader-Secret 请求头），不符或为空一律 403。
# 想从外网用，请自行在你信任的反代/隧道上再加一层鉴权，不要把回环口直接暴露到公网。
_REMOTE_LOCK = threading.Lock()
_REMOTE_PENDING = {}     # token(str) -> {token, sid, cwd, tool_name, command, label}
_REMOTE_SEQ = [0]
_REMOTE_DONE = []        # 最近被【远程批准】掉的 token（带上限）。前端轮询它，把网页上对应的待批准卡
                         # 自动标成「已在微信批准」，省得用户手动跳过、也防误点「批准」重复执行。


def _remote_register(sid, cwd, denials):
    """把本轮「需人工批准的 shell 命令」**合并成一条**可远程批准项（一个 token 覆盖整轮所有命令），
    返回该 token（无可批命令则 None）。每次先清掉该会话上一轮残留；空=清空该会话。一次 yes 批掉整轮。
    仅当 config.json 里 remote_approve.enabled=true 时才登记；关闭时直接 no-op（不暴露任何待批项）。"""
    if not (CONFIG.get("remote_approve") or {}).get("enabled"):
        return None
    cmds, tagged = [], []
    for d in (denials or []):
        if not isinstance(d, dict) or d.get("auto"):
            continue
        inp = d.get("tool_input") or {}
        cmd = inp.get("command") or inp.get("cmd") or ""
        if not cmd:
            continue
        cmds.append({"command": cmd,
                     "label": (inp.get("description") or "").strip() or cmd.strip()[:60]})
        tagged.append(d)
    with _REMOTE_LOCK:
        for k in [k for k, v in _REMOTE_PENDING.items() if v["sid"] == sid]:
            del _REMOTE_PENDING[k]
        if not cmds:
            return None
        _REMOTE_SEQ[0] += 1
        token = str(_REMOTE_SEQ[0])
        label = cmds[0]["label"] if len(cmds) == 1 else ("%d 条命令待批准" % len(cmds))
        _REMOTE_PENDING[token] = {"token": token, "sid": sid, "cwd": cwd,
                                  "cmds": cmds, "label": label}
    for d in tagged:
        try:
            d["token"] = token   # 整轮所有卡共用这一个 token，一起被远程批准/同步
        except Exception:
            pass
    return token


def _remote_pending_list():
    with _REMOTE_LOCK:
        out = []
        for v in _REMOTE_PENDING.values():
            cmds = v.get("cmds") or []
            out.append({"token": v["token"], "sid": v["sid"], "label": v["label"],
                        "count": len(cmds),
                        "command": " ；ㅤ ".join(c.get("command", "") for c in cmds)})
        return out


def remote_approve_and_continue(token):
    """远程批准【整轮】待批准：把这条会话本轮所有待批命令依次跑掉 + 合并回执喂回会话续跑一轮。"""
    with _REMOTE_LOCK:
        info = _REMOTE_PENDING.get(str(token))
    if not info:
        return {"ok": False, "error": "没有这个待批准编号（可能已处理/已过期）。先查 /api/remote/pending。"}
    sid, cwd = info["sid"], info["cwd"]
    cmds = info.get("cmds") or []
    if not _acquire_chat(sid):
        return {"ok": False, "error": "该会话正在生成回复，请等它结束再批准。"}
    try:
        # 1) 依次跑掉本轮所有命令
        runs, all_ok = [], True
        for c in cmds:
            r = run_command(c["command"], cwd)
            runs.append((c["command"], r))
            if not r.get("ok"):
                all_ok = False
        # 2) 从待批准表移除（已处理）
        with _REMOTE_LOCK:
            _REMOTE_PENDING.pop(info["token"], None)
        # 3) 组**合并**回执（与前端 g.sub 同格式），喂回会话续跑一轮
        parts = []
        for cmd, r in runs:
            parts.append("```\n" + cmd + "\n```\n执行" + ("成功" if r.get("ok") else "失败") +
                         "（exit " + str(r.get("code")) + "），输出如下：\n```\n" +
                         (r.get("output") or "(无输出)") + "\n```")
        receipt = "已批准并执行以下命令：\n\n" + "\n\n".join(parts)
        texts, new_pending = [], False
        for ev in chat_events(receipt, sid, cwd, new=False):
            e = ev.get("ev")
            if e == "text":
                texts.append(ev.get("text", ""))
            elif e == "ask":
                new_pending = True
            elif e == "result":
                if _remote_register(sid, cwd, ev.get("denials") or []):
                    new_pending = True
        # 4) 续跑结束、jsonl 已落盘后才把 token 记入「已远程批准」——前端轮询到它时 reload 就能看到续跑内容
        with _REMOTE_LOCK:
            _REMOTE_DONE.append(str(token))
            if len(_REMOTE_DONE) > 300:
                del _REMOTE_DONE[:len(_REMOTE_DONE) - 300]
        # 5) 按真实状态推通知
        try:
            _push_notify("waiting" if new_pending else "done", sid, cwd)
        except Exception:
            pass
        reply = "".join(texts).strip()
        return {"ok": True, "count": len(cmds), "ran_ok": all_ok,
                "code": (0 if all_ok else 1), "new_pending": new_pending,
                "reply_excerpt": reply[:800]}
    finally:
        _release_chat(sid)


def read_clipboard_file_paths():
    """读 Windows 剪贴板里「从资源管理器复制的文件/文件夹」的绝对路径列表（CF_HDROP）。
    浏览器 JS 拿不到本地真实路径（安全沙箱），所以由后端读剪贴板补上，复刻终端粘贴文件=贴路径。
    非 Windows 或剪贴板里没有文件时返回 []。"""
    if os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes
    CF_HDROP = 15
    u32 = ctypes.windll.user32
    sh = ctypes.windll.shell32
    sh.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    sh.DragQueryFileW.restype = wintypes.UINT
    u32.GetClipboardData.argtypes = [wintypes.UINT]
    u32.GetClipboardData.restype = wintypes.HANDLE
    paths = []
    # OpenClipboard 偶尔被别的程序占用，重试几次
    opened = False
    for _ in range(5):
        if u32.OpenClipboard(0):
            opened = True
            break
        time_sleep_ms(30)
    if not opened:
        return []
    try:
        h = u32.GetClipboardData(CF_HDROP)
        if not h:
            return []
        n = sh.DragQueryFileW(h, 0xFFFFFFFF, None, 0)
        for i in range(n):
            need = sh.DragQueryFileW(h, i, None, 0) + 1
            buf = ctypes.create_unicode_buffer(need)
            sh.DragQueryFileW(h, i, buf, need)
            if buf.value:
                paths.append(buf.value)
    except Exception:
        pass
    finally:
        u32.CloseClipboard()
    return paths


def time_sleep_ms(ms):
    import time
    time.sleep(ms / 1000.0)


def shutdown_async():
    """关闭阅读器：停服务器并连同启动它的终端窗口一起关掉。
    先让 HTTP 响应发出去，再延迟关闭。Windows 下关掉控制台窗口=结束 cmd/bat；
    没有控制台（无窗口启动）时直接退出进程。"""
    import time

    def _go():
        try:
            time.sleep(0.4)
        except Exception:
            pass
        if os.name == "nt":
            try:
                import ctypes
                from ctypes import wintypes
                k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
                # 关键：不声明 restype/argtypes 时，ctypes 默认按 32 位 int 处理返回值和参数，
                # 64 位 Windows 上 HWND 是 64 位指针 -> 被截断成错误句柄，WM_CLOSE 打到空处，
                # 终端窗口就关不掉。显式声明类型后才会拿到正确的控制台窗口句柄。
                k32.GetConsoleWindow.restype = wintypes.HWND
                u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                             wintypes.WPARAM, wintypes.LPARAM]
                hwnd = k32.GetConsoleWindow()
                if hwnd:
                    u32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE -> 关窗并结束本控制台进程
            except Exception:
                pass
            # 兜底：直接干掉启动本进程的父终端（cmd/bat）整棵进程树，确保窗口必关。
            try:
                ppid = os.getppid()
                if ppid:
                    subprocess.Popen(
                        ["taskkill", "/F", "/T", "/PID", str(ppid)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        creationflags=0x08000000,  # CREATE_NO_WINDOW
                    )
            except Exception:
                pass
        os._exit(0)

    threading.Thread(target=_go, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self):
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
        except Exception:
            n = 0
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {}

    def _stream_start(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

    def _write_event(self, obj):
        self.wfile.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        self.wfile.flush()

    def do_GET(self):
        p = urlparse(self.path)
        route = p.path
        if route == "/" or route == "/index.html":
            self._send(200, HTML, "text/html; charset=utf-8")
        elif route == "/api/sessions":
            self._send(200, list_sessions())
        elif route == "/api/clipboard-files":
            # 前端 Ctrl+V 到输入框时，若剪贴板里是文件/文件夹，由后端读出真实绝对路径
            self._send(200, {"paths": read_clipboard_file_paths()})
        elif route == "/api/remote/pending":
            # 当前所有「等远程批准」的命令（含编号 token）。供外部/调试查询。
            # 远程批准功能默认关闭：关闭时整条端点都不存在 -> 404。
            if not (CONFIG.get("remote_approve") or {}).get("enabled"):
                self._send(404, {"error": "not found"})
            else:
                self._send(200, {"pending": _remote_pending_list()})
        elif route == "/api/remote/done":
            # 最近被远程批准掉的 token 列表，供前端轮询同步网页卡片状态。功能关闭时 -> 404。
            if not (CONFIG.get("remote_approve") or {}).get("enabled"):
                self._send(404, {"error": "not found"})
            else:
                with _REMOTE_LOCK:
                    self._send(200, {"done": list(_REMOTE_DONE)})
        elif route.startswith("/api/session/"):
            sid = unquote(route[len("/api/session/"):])
            # 可选 ?pick=uuid1,uuid2：在这些分叉点改走指定的子分支。缺省=各分叉走最新分支
            picks = []
            if p.query:
                for kv in p.query.split("&"):
                    if kv.startswith("pick="):
                        picks = [x for x in unquote(kv[len("pick="):]).split(",") if x]
            path = find_path(sid)
            if not path:
                self._send(404, {"error": "not found"})
            else:
                res = parse_session(path, picks)
                res["id"] = sid
                ho = _get_handoff(sid)   # 若本会话是「分支对话」延展出来的，带上来源信息给前端显示来源条
                if ho:
                    res["origin"] = ho
                self._send(200, res)
        elif route.startswith("/api/resume/"):
            sid = unquote(route[len("/api/resume/"):])
            path = find_path(sid)
            cwd = ""
            if path:
                meta = scan_session(path)
                cwd = meta.get("cwd", "")
            try:
                resume_session(sid, cwd)
                self._send(200, {"ok": True})
            except Exception as e:
                self._send(500, {"ok": False, "error": str(e)})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        p = urlparse(self.path)
        route = p.path
        if route.startswith("/api/delete/"):
            sid = unquote(route[len("/api/delete/"):])
            try:
                info = delete_session(sid)
                self._send(200, {"ok": True, **info})
            except FileNotFoundError as e:
                self._send(404, {"ok": False, "error": str(e)})
            except Exception as e:
                self._send(500, {"ok": False, "error": str(e)})
        elif route == "/api/chat":
            body = self._read_body()
            sid = (body.get("sid") or "").strip()
            text = body.get("text") or ""
            cwd = body.get("cwd") or ""
            newchat = bool(body.get("newchat"))
            effort = (body.get("effort") or "").strip()
            model = (body.get("model") or "").strip()
            # 手机推送开关（前端「消息通知设置」里的「手机通知」）。默认开。
            # 电脑通知是纯前端的浏览器桌面提醒，与后端无关。
            notify_phone = body.get("notify_phone", True)
            if not sid or not text.strip():
                self._send(400, {"error": "缺少 sid 或 text"})
                return
            # cwd 兜底：新对话用默认工作目录；续聊若没给 cwd 则从会话文件里取（resume 按 cwd 定位）
            if newchat and not cwd:
                cwd = DEFAULT_NEW_CWD
            elif not newchat and not cwd:
                pth = find_path(sid)
                if pth:
                    try:
                        cwd = scan_session(pth).get("cwd", "") or cwd
                    except Exception:
                        pass
            self._stream_start()
            if not _acquire_chat(sid):
                self._write_event({"ev": "error",
                                   "text": "这个会话正在生成回复（可能在另一个标签页里），请等它结束再发。"})
                return
            # 跟踪本轮真实收尾状态，结束后推微信：在等用户处理 -> waiting，干净跑完 -> done
            pending_user = False   # 有「需人工批准的命令」或「待回答的问题」就为真
            client_gone = False    # 客户端中途断开（多半是用户主动按了停止）：不推，免打扰
            try:
                for ev in chat_events(text, sid, cwd, new=newchat, effort=effort, model=model):
                    e = ev.get("ev")
                    if e == "ask":
                        pending_user = True
                    elif e == "result":
                        # auto=True 的命令阅读器会自动放行、不需用户动手，不算「在等你」
                        for d in (ev.get("denials") or []):
                            if isinstance(d, dict) and not d.get("auto"):
                                pending_user = True
                        # 登记可远程批准项（手机回 yes 用）；空 denials=本轮无待批=清掉该会话旧的
                        _remote_register(sid, cwd, ev.get("denials") or [])
                    self._write_event(ev)
            except (BrokenPipeError, ConnectionResetError):
                client_gone = True
            except Exception as e:
                try:
                    self._write_event({"ev": "error", "text": str(e)})
                except Exception:
                    pass
            finally:
                kill_chat(sid)        # 客户端断开/出错也确保不留游离的 claude 子进程
                _release_chat(sid)
                if not client_gone and notify_phone:
                    _push_notify("waiting" if pending_user else "done", sid, cwd)
        elif route == "/api/topic-prep":
            # 「分支对话」准备：carry 模式针对新问题提炼母会话重点，组装开场白；记录来源映射。
            # 返回 {prompt:要发给模型的开场白, summary:提炼的重点(给前端折叠显示), carried:是否带了背景}
            body = self._read_body()
            origin = (body.get("origin_sid") or "").strip()
            origin_title = (body.get("origin_title") or "").strip()
            question = (body.get("question") or "").strip()
            mode = (body.get("mode") or "fresh").strip()
            new_sid = (body.get("new_sid") or "").strip()
            cwd = (body.get("cwd") or "") or DEFAULT_NEW_CWD
            model = (body.get("model") or "").strip()
            if not question or not new_sid:
                self._send(400, {"ok": False, "error": "缺少 question 或 new_sid"})
                return
            summary = ""
            if mode == "carry" and origin:
                summary = extract_relevant(origin, question, cwd, model=model)   # 自动提炼相关重点
            elif mode == "pick" and origin:
                summary = _selected_text(origin, body.get("picks") or [])        # 带你挑选的原文
            if summary:
                prompt = _assemble_handoff_prompt(summary, question)
            else:
                prompt = question     # fresh，或提炼/挑选为空 -> 降级为只带问题
            if origin:                # 记录来源谱系（fresh 无 origin 则不记）
                _save_handoff_entry(new_sid, {"origin": origin, "origin_title": origin_title,
                                              "mode": mode, "summary": summary})
            self._send(200, {"ok": True, "summary": summary, "prompt": prompt,
                             "carried": bool(summary)})   # 有背景(提炼或挑选原文)就算带了
        elif route == "/api/stop":
            body = self._read_body()
            sid = (body.get("sid") or "").strip()
            killed = kill_chat(sid) if sid else False
            self._send(200, {"ok": True, "killed": killed})
        elif route == "/api/run":
            body = self._read_body()
            cmd = body.get("command") or ""
            cwd = body.get("cwd") or ""
            if not cmd.strip():
                self._send(400, {"ok": False, "output": "缺少 command"})
                return
            self._send(200, run_command(cmd, cwd))
        elif route == "/api/remote/approve":
            # 远程批准：body {token:"3"}（或 {n:3}）。服务端会在本机【真的执行】该命令并续跑会话。
            # 安全：功能默认关闭 -> 404；开启后必须带与 config.shared_secret 一致的密钥，否则 403。
            ra = CONFIG.get("remote_approve") or {}
            if not ra.get("enabled"):
                self._send(404, {"error": "not found"})
                return
            body = self._read_body()
            want = (ra.get("shared_secret") or "")
            got = (body.get("secret") or self.headers.get("X-Reader-Secret") or "")
            if not want or not hmac.compare_digest(got.encode("utf-8"), want.encode("utf-8")):
                self._send(403, {"ok": False, "error": "密钥不正确或未配置 shared_secret。"})
                return
            token = str(body.get("token") or body.get("n") or "").strip()
            if not token:
                self._send(400, {"ok": False, "error": "缺少 token（要批准的编号）"})
                return
            self._send(200, remote_approve_and_continue(token))
        elif route == "/api/shutdown":
            self._send(200, {"ok": True})   # 先回响应，再异步关闭
            shutdown_async()
        else:
            self._send(404, {"error": "not found"})


HTML = r"""<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ClaudeDeck Pro Max</title>
<style>
:root{
  --bg:#1a1915; --panel:#211f1a; --panel2:#262420; --line:#36332c;
  --txt:#e9e4d8; --dim:#9c968a; --accent:#d97757; --accent2:#c96342;
  --user:#2d3b30; --asst:#262420; --code:#15140f;
}
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:var(--bg);color:var(--txt);
  font:14px/1.65 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
#app{display:flex;height:100vh}
/* 侧边栏 */
#side{width:340px;min-width:340px;border-right:1px solid var(--line);
  display:flex;flex-direction:column;background:var(--panel)}
#side header{padding:14px 14px 10px;border-bottom:1px solid var(--line)}
#side h1{margin:0 0 10px;font-size:15px;font-weight:600;color:var(--accent)}
#newchat{width:100%;margin-bottom:8px;padding:8px 10px;background:var(--accent);color:#1a1915;
  border:none;border-radius:8px;font-size:13px;font-weight:600;cursor:pointer}
#newchat:hover{background:var(--accent2)}
#q{width:100%;padding:8px 10px;background:var(--panel2);border:1px solid var(--line);
  border-radius:8px;color:var(--txt);font-size:13px;outline:none}
#q:focus{border-color:var(--accent)}
#count{padding:6px 14px;font-size:12px;color:var(--dim)}
#list{flex:1;overflow:auto}
.item{position:relative;padding:11px 14px;border-bottom:1px solid var(--line);cursor:pointer}
.item:hover{background:var(--panel2)}
.item.active{background:var(--panel2);border-left:3px solid var(--accent);padding-left:11px}
.item .del{position:absolute;right:8px;bottom:8px;width:24px;height:24px;border-radius:6px;
  border:1px solid transparent;background:transparent;color:#8a8275;font-size:13px;line-height:1;
  cursor:pointer;display:none;align-items:center;justify-content:center;padding:0}
.item:hover .del{display:flex}
.item .del:hover{background:#7a2d1c;border-color:#7a2d1c;color:#fbe9e2}
.item .t{font-weight:600;font-size:13.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.item .ten{font-size:11px;color:#7d766a;margin-top:1px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.item .meta{font-size:11.5px;color:var(--dim);margin-top:3px;display:flex;gap:8px;flex-wrap:wrap}
.item .proj{font-size:11px;color:#8a8275;margin-top:2px;padding-right:28px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
/* 主区 */
#main{flex:1;display:flex;flex-direction:column;min-width:0}
#bar{padding:12px 18px;border-bottom:1px solid var(--line);background:var(--panel);
  display:flex;align-items:center;gap:14px}
#bar .info{flex:1;min-width:0}
#bar .ti{font-size:15px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#bar .sub{font-size:12px;color:var(--dim);margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#resume{background:var(--accent);color:#1a1915;border:none;padding:9px 16px;border-radius:8px;
  font-size:13px;font-weight:600;cursor:pointer;white-space:nowrap}
#resume:hover{background:var(--accent2)}
#resume:disabled{opacity:.4;cursor:default}
#closeapp{background:transparent;color:#c08a78;border:1px solid #5a3a30;padding:9px 14px;
  border-radius:8px;font-size:13px;font-weight:600;cursor:pointer;white-space:nowrap}
#closeapp:hover{background:#7a2d1c;border-color:#7a2d1c;color:#fbe9e2}
#conv{flex:1;overflow:auto;padding:24px 0}
.wrap{max-width:820px;margin:0 auto;padding:0 24px}
/* 每会话一个 pane，常驻 DOM，只显示当前会话的，其余隐藏但仍在后台接收流式输出 */
.pane{display:none}
.pane.show{display:block}
/* 左侧会话项上的运行状态徽标 */
.item .st{display:inline-block;font-size:11px;padding:1px 8px;border-radius:9px;font-weight:600}
.item .st.running{background:#3a2a1c;color:#e3a866;border:1px solid #6a4a28;animation:stpulse 1.1s ease-in-out infinite}
.item .st.waiting{background:#3a1c16;color:#e69277;border:1px solid #7a2d1c}
.item .st.done{background:#1d2c1f;color:#86b491;border:1px solid #2f4a35}
@keyframes stpulse{0%,100%{opacity:1}50%{opacity:.5}}
.msg{margin:0 0 22px}
.msg .who{font-size:12px;color:var(--dim);margin-bottom:6px;display:flex;gap:8px}
.who .role{font-weight:600}
.who .role.user{color:#7fae8a}
.who .role.asst{color:var(--accent)}
.who .role.cmd{color:#8a8275}
.bubble{background:var(--asst);border:1px solid var(--line);border-radius:12px;padding:14px 16px;overflow-x:auto}
.msg.user .bubble{background:var(--user);border-color:#3a4a3d}
.msg.cmd .bubble{background:#1d1c17;border-color:#322f28;color:#8f887b}
.bubble>*:first-child{margin-top:0}
.bubble>*:last-child{margin-bottom:0}
.bubble h1,.bubble h2,.bubble h3{margin:14px 0 8px;line-height:1.3}
.bubble h1{font-size:19px}.bubble h2{font-size:17px}.bubble h3{font-size:15px}
.bubble p{margin:8px 0}
.bubble ul,.bubble ol{margin:8px 0;padding-left:22px}
.bubble li{margin:3px 0}
.bubble a{color:var(--accent)}
.bubble code{background:var(--code);padding:2px 6px;border-radius:4px;font-family:Consolas,monospace;font-size:12.5px}
.bubble pre{background:var(--code);padding:12px 14px;border-radius:8px;overflow-x:auto;margin:10px 0}
.bubble pre code{background:none;padding:0;font-size:12.5px;line-height:1.5}
.bubble table{border-collapse:collapse;margin:10px 0;font-size:13px}
.bubble th,.bubble td{border:1px solid var(--line);padding:6px 10px;text-align:left}
.bubble th{background:var(--panel2)}
.bubble blockquote{border-left:3px solid var(--line);margin:8px 0;padding-left:12px;color:var(--dim)}
/* 折叠块：思考 / 工具 */
details.fold{margin:8px 0;border:1px solid var(--line);border-radius:8px;background:var(--panel2)}
details.fold>summary{cursor:pointer;padding:7px 12px;font-size:12.5px;color:var(--dim);list-style:none;user-select:none}
details.fold>summary::-webkit-details-marker{display:none}
details.fold>summary:before{content:"▸ ";color:var(--accent)}
details.fold[open]>summary:before{content:"▾ "}
details.fold .body{padding:10px 12px;border-top:1px solid var(--line);font-size:13px;overflow-x:auto}
.think .body{color:#b8b0a0;font-style:italic;white-space:pre-wrap}
.tool .body pre{margin:0}
.toolname{color:var(--accent);font-weight:600}
.empty{color:var(--dim);text-align:center;margin-top:120px}
.spin{color:var(--dim);text-align:center;margin-top:60px}
::-webkit-scrollbar{width:10px;height:10px}
::-webkit-scrollbar-thumb{background:#3a382f;border-radius:5px}
::-webkit-scrollbar-track{background:transparent}
/* 右下角悬浮导航按钮 */
#nav{position:fixed;right:22px;bottom:92px;display:flex;flex-direction:column;gap:8px;z-index:50}
#nav button{width:42px;height:42px;border-radius:50%;border:1px solid var(--line);
  background:var(--panel2);color:var(--txt);font-size:16px;cursor:pointer;
  box-shadow:0 2px 8px rgba(0,0,0,.35);display:flex;align-items:center;justify-content:center;line-height:1}
#nav button:hover{background:var(--accent);color:#1a1915;border-color:var(--accent)}
#nav button:active{transform:translateY(1px)}
#nav .lbl{font-size:11px}
/* 次级目录：本会话里"我的提问"索引 */
#mainbody{flex:1;display:flex;min-height:0}
#toc{width:272px;min-width:272px;border-right:1px solid var(--line);background:var(--panel);
  display:flex;flex-direction:column}
#toc.hidden{display:none}
#tochd{padding:10px 12px;border-bottom:1px solid var(--line);font-size:13px;font-weight:600;
  color:var(--accent);display:flex;align-items:center;gap:6px}
#tochd #toccount{color:var(--dim);font-weight:400}
#tochd #tocClose{margin-left:auto;background:none;border:none;color:var(--dim);
  font-size:20px;cursor:pointer;line-height:1;padding:0 2px}
#tochd #tocClose:hover{color:var(--txt)}
#toclist{flex:1;overflow:auto;padding:4px 0}
#toclist .tochint{padding:14px 12px;color:var(--dim);font-size:12px;line-height:1.6}
.tocitem{padding:8px 12px;font-size:12.5px;color:var(--dim);cursor:pointer;
  border-left:2px solid transparent;line-height:1.45}
.tocitem:hover{background:var(--panel2);color:var(--txt)}
.tocitem.active{color:var(--txt);border-left-color:var(--accent);background:var(--panel2)}
.tocitem .n{color:var(--accent);font-weight:600;margin-right:6px}
.msg.flash .bubble{box-shadow:0 0 0 2px var(--accent);transition:box-shadow .2s}
/* 网页内对话：底部输入框 */
#chatbar{border-top:1px solid var(--line);background:var(--panel);padding:10px 16px 12px;
  display:none;gap:10px;align-items:flex-end}
#chatbar.on{display:flex}
#chatin{flex:1;resize:none;max-height:170px;min-height:44px;padding:11px 13px;background:var(--panel2);
  border:1px solid var(--line);border-radius:10px;color:var(--txt);
  font:14px/1.5 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;outline:none}
#chatin:focus{border-color:var(--accent)}
#effort,#model{align-self:stretch;background:var(--panel2);border:1px solid var(--line);border-radius:10px;
  color:var(--dim);font-size:12px;padding:0 8px;outline:none;cursor:pointer;max-width:104px}
#effort:focus,#model:focus{border-color:var(--accent)}
#chatsend{background:var(--accent);color:#1a1915;border:none;padding:12px 18px;border-radius:10px;
  font-size:13px;font-weight:600;cursor:pointer;white-space:nowrap}
#chatsend:hover{background:var(--accent2)}
#chatsend:disabled{opacity:.4;cursor:default}
/* 停止键：跟发送键并排在右侧；只有本会话正在跑时才可点 */
#chatstop{background:transparent;color:#c08a78;border:1px solid #5a3a30;padding:12px 14px;border-radius:10px;
  font-size:13px;font-weight:600;cursor:pointer;white-space:nowrap}
#chatstop:hover:not(:disabled){background:#7a2d1c;border-color:#7a2d1c;color:#fbe9e2}
#chatstop:disabled{opacity:.35;cursor:default}
.msg.live .bubble{border-color:var(--accent)}
.toolline{font-size:12px;color:var(--dim);margin:6px 0;display:flex;align-items:center;gap:6px}
.toolline .tn{color:var(--accent);font-weight:600}
.approval{margin:7px 0;border:1px solid var(--accent2);border-radius:8px;background:#2a1c16;
  padding:7px 10px;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.approval .aphd{font-size:12.5px;flex:1;min-width:160px;line-height:1.5;word-break:break-all;cursor:help}
.approval .apdesc{color:#f0d9cf;font-weight:600}
.approval .btns{display:flex;gap:7px;flex-shrink:0}
.approval button{border:none;border-radius:7px;padding:5px 12px;font-weight:600;cursor:pointer;font-size:12.5px}
.approval .ok{background:var(--accent);color:#1a1915}
.approval .no{background:#3a382f;color:var(--txt)}
/* 问答工具：可点选项卡片 */
.askcard{margin:8px 0;border:1px solid var(--accent2);border-radius:10px;background:#241a14;padding:11px 13px}
.askq{margin:2px 0 14px}
.askq:last-of-type{margin-bottom:8px}
.askhd{font-size:13px;margin-bottom:8px;display:flex;align-items:baseline;gap:8px;flex-wrap:wrap}
.askchip{font-size:11px;color:var(--accent);background:#2a1c16;border:1px solid var(--accent2);border-radius:8px;padding:1px 8px}
.askqt{font-weight:600;color:var(--txt)}
.askmulti{font-size:11px;color:var(--dim)}
.askopts{display:flex;flex-direction:column;gap:6px}
.askopt{text-align:left;border:1px solid var(--line);background:var(--panel2);color:var(--txt);
  border-radius:8px;padding:8px 11px;cursor:pointer;display:flex;flex-direction:column;gap:2px}
.askopt:hover{border-color:var(--accent)}
.askopt.sel{border-color:var(--accent);background:#2f2118;box-shadow:inset 0 0 0 1px var(--accent)}
.askopt .aol{font-size:13px;font-weight:600}
.askopt .aod{font-size:11.5px;color:var(--dim)}
.askopt.other{color:var(--dim);font-weight:600}
.askother{width:100%;margin-top:6px;resize:none;background:var(--panel2);border:1px solid var(--line);
  border-radius:8px;color:var(--txt);padding:8px 10px;font:13px/1.5 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;outline:none}
.askother:focus{border-color:var(--accent)}
.asksubmit{margin-top:6px;background:var(--accent);color:#1a1915;border:none;border-radius:8px;
  padding:8px 16px;font-size:13px;font-weight:600;cursor:pointer}
.asksubmit:hover{background:var(--accent2)}
.asksubmit:disabled{opacity:.5;cursor:default}
.chip{display:inline-block;font-size:11px;color:var(--dim);background:var(--panel2);
  border:1px solid var(--line);border-radius:10px;padding:2px 9px}
/* 历史里把「工具调用/结果」压成和实时一致的灰色小行（点开仍可看详情，刷新后不再变大盒子） */
details.fold.toolmini{border:none;background:transparent;margin:3px 0}
details.fold.toolmini>summary{padding:1px 0;font-size:11.5px;color:var(--dim);
  list-style:none;cursor:pointer}
details.fold.toolmini>summary::-webkit-details-marker{display:none}
details.fold.toolmini>summary:before{content:"🔧 "}
details.fold.toolmini.res>summary:before{content:"↳ "}
details.fold.toolmini .toolname{color:var(--accent);font-weight:600}
details.fold.toolmini .th{opacity:.7}
details.fold.toolmini .body{border-top:none;padding:6px 0 4px 16px}
details.fold.toolmini .body pre{margin:3px 0 0}
details.fold.toolmini .trow{margin:5px 0;font-size:12px;color:var(--dim)}
details.fold.toolmini .trow.res{color:#8a8275}
details.fold.toolmini .trow .toolname{color:var(--accent);font-weight:600}
/* 每轮结束的明确标记 */
.donemark{font-size:11.5px;margin-top:10px;padding-top:7px;border-top:1px dashed var(--line);
  color:#7fae8a;display:flex;align-items:center;gap:6px}
.donemark.waiting{color:var(--accent)}
/* 消息通知设置弹层 */
#bar{position:relative}
#notifybtn{background:transparent;border:1px solid var(--line);color:#b9b2a4;border-radius:8px;
  padding:6px 9px;cursor:pointer;font-size:14px}
#notifybtn:hover{border-color:var(--accent);color:var(--accent)}
#notifybtn.on{border-color:var(--accent);color:var(--accent)}
#notifypanel{position:absolute;top:48px;right:12px;z-index:50;width:330px;background:var(--panel);
  border:1px solid var(--line);border-radius:10px;padding:12px 14px;box-shadow:0 8px 28px rgba(0,0,0,.45)}
#notifypanel.hidden{display:none}
#notifypanel .nphd{font-size:13px;font-weight:600;color:#d8d2c6;margin-bottom:9px}
#notifypanel label{display:flex;align-items:flex-start;gap:8px;font-size:12.5px;color:#b9b2a4;
  padding:6px 0;cursor:pointer;line-height:1.4}
#notifypanel label b{color:#d8d2c6;font-weight:600}
#notifypanel .nptip{display:block;font-size:11px;color:#7f7a70;margin-top:2px}
#notifypanel input[type=checkbox]{margin-top:2px;width:15px;height:15px;accent-color:var(--accent);cursor:pointer}
#notifypanel .npnote{font-size:11px;color:#7f7a70;margin-top:8px;padding-top:8px;border-top:1px dashed var(--line)}
/* 顶栏「分支对话」按钮 */
#newtopic{background:transparent;color:var(--accent);border:1px solid var(--accent);
  padding:9px 14px;border-radius:8px;cursor:pointer;font-size:13px;margin-right:8px;white-space:nowrap}
#newtopic:hover:not(:disabled){background:var(--accent);color:#1a1915}
#newtopic:disabled{opacity:.4;cursor:default;color:var(--dim);border-color:var(--line)}
/* 「分支对话」弹窗 */
.modal-mask{position:fixed;inset:0;background:rgba(0,0,0,.55);display:none;
  align-items:center;justify-content:center;z-index:1000}
.modal-mask.on{display:flex}
.modal{background:var(--panel);border:1px solid var(--line);border-radius:14px;
  padding:20px 22px;width:min(540px,92vw);box-shadow:0 12px 40px rgba(0,0,0,.5)}
.modal-h{font-size:17px;font-weight:600;color:var(--accent);margin-bottom:6px}
.modal-tip{font-size:12.5px;color:var(--dim);margin-bottom:14px;line-height:1.6}
.topt-opt{display:flex;align-items:center;gap:9px;padding:10px 12px;margin:7px 0;
  border:1px solid var(--line);border-radius:9px;cursor:pointer;font-size:13.5px;color:var(--txt)}
.topt-opt:hover{border-color:var(--accent)}
.topt-opt input{accent-color:var(--accent);flex:none}
.modal-lbl{font-size:13px;color:var(--dim);margin:14px 0 6px}
#topicq{width:100%;box-sizing:border-box;background:var(--panel2);color:var(--txt);
  border:1px solid var(--line);border-radius:9px;padding:9px 11px;font:inherit;resize:vertical}
#topicq:focus{border-color:var(--accent);outline:none}
.modal-btns{display:flex;justify-content:flex-end;gap:10px;margin-top:16px}
.btn-pri,.btn-sec{padding:8px 16px;border-radius:9px;cursor:pointer;font:inherit;border:1px solid var(--line)}
.btn-pri{background:var(--accent);color:#1a1915;border-color:var(--accent);font-weight:600}
.btn-pri:hover{background:var(--accent2)}
.btn-sec{background:transparent;color:var(--dim)}
/* 来源条 + 折叠的「已带重点」 */
.srcbar{display:flex;align-items:center;gap:10px;flex-wrap:wrap;font-size:12.5px;color:var(--dim);
  padding:8px 12px;background:rgba(217,119,87,.08);border:1px solid var(--line);border-radius:9px;margin:0 0 12px}
.srcbar a{color:var(--accent);cursor:pointer;text-decoration:none}
.srcbar a:hover{text-decoration:underline}
.carrybox{margin:0 0 12px;border:1px solid var(--line);border-radius:9px;padding:8px 11px;background:var(--panel2)}
.carrybox summary{cursor:pointer;font-size:12.5px;color:var(--dim)}
.carrybox .body{font-size:12.5px;color:var(--txt);white-space:pre-wrap;
  padding:8px 2px 2px;margin-top:6px;line-height:1.65;border-top:1px dashed var(--line)}
/* 挑选清单 */
.pickmodal{width:min(680px,94vw)}
.pick-tools{display:flex;gap:8px;margin:8px 0}
.pick-tools .btn-sec{padding:5px 12px;font-size:12.5px}
.picklist{max-height:50vh;overflow-y:auto;border:1px solid var(--line);border-radius:9px;padding:4px}
.pickrow{display:flex;gap:9px;padding:9px 10px;border-bottom:1px solid var(--line);cursor:pointer}
.pickrow:last-child{border-bottom:none}
.pickrow:hover{background:var(--panel2)}
.pickrow input{accent-color:var(--accent);flex:none;margin-top:3px}
.pickrow .pk-body{font-size:12.5px;line-height:1.5;min-width:0}
.pickrow .pk-q{color:var(--txt);font-weight:600;word-break:break-word}
.pickrow .pk-a{color:var(--dim);margin-top:3px;word-break:break-word}
/* 列表里的分支标签 */
.branchtag{display:inline-block;font-size:11px;color:var(--accent);background:rgba(217,119,87,.12);
  border:1px solid rgba(217,119,87,.35);border-radius:6px;padding:1px 7px;margin:3px 0 1px;
  max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
</style>
</head>
<body>
<div id="app">
  <div id="side">
    <header>
      <h1>📜 ClaudeDeck Pro Max</h1>
      <button id="newchat">➕ 新对话</button>
      <input id="q" placeholder="搜索标题 / 内容预览…" autocomplete="off">
    </header>
    <div id="count">加载中…</div>
    <div id="list"></div>
  </div>
  <div id="main">
    <div id="bar">
      <div class="info"><div class="ti" id="bti">选择左侧一个会话开始阅读</div><div class="sub" id="bsub"></div></div>
      <button id="resume" disabled>▶ 在终端中继续对话</button>
      <button id="newtopic" disabled title="从当前对话分支出一个干净的新对话（可带上相关内容，让 Claude 更专注）">⑂ 分支对话</button>
      <button id="notifybtn" title="消息通知设置（电脑 / 手机）">🔔</button>
      <button id="closeapp" title="关闭阅读器并结束后台终端">✕ 关闭阅读器</button>
      <div id="notifypanel" class="hidden">
        <div class="nphd">🔔 每轮结束时通知我</div>
        <label><input type="checkbox" id="nf_pc"><span><b>电脑通知</b><span class="nptip">浏览器桌面通知</span></span></label>
        <label><input type="checkbox" id="nf_phone"><span><b>手机通知</b><span class="nptip">微信推送（WxPusher）</span></span></label>
        <div class="npnote">待批准 / 待回答 → ⚠️ &nbsp;·&nbsp; 跑完 → ✅ &nbsp;·&nbsp; 手动停止不通知</div>
      </div>
    </div>
    <div id="mainbody">
      <div id="toc">
        <div id="tochd">📑 我的提问 <span id="toccount"></span>
          <button id="tocClose" title="收起目录">×</button></div>
        <div id="toclist"><div class="tochint">选中一个会话后，这里会列出你在该会话里说过的每一句话，点一下就跳过去。</div></div>
      </div>
      <div id="conv"><div class="empty">← 从左边挑一个历史会话</div></div>
    </div>
    <div id="chatbar">
      <select id="model" title="模型（默认 Opus 4.8，与终端一致；按会话单独记忆）">
        <option value="claude-opus-4-8" selected>Opus 4.8</option>
        <option value="claude-sonnet-4-6">Sonnet 4.6</option>
        <option value="claude-haiku-4-5-20251001">Haiku 4.5</option>
      </select>
      <select id="effort" title="思考强度 effort（越高越深、越慢越贵；按会话单独记忆）">
        <option value="low">强度·低 low</option>
        <option value="medium">强度·中 medium</option>
        <option value="high" selected>强度·高 high</option>
        <option value="xhigh">强度·超高 xhigh</option>
        <option value="max">强度·最高 max</option>
      </select>
      <textarea id="chatin" rows="1" placeholder="在这里接着这个会话聊…（Enter 发送，Shift+Enter 换行）"></textarea>
      <button id="chatsend">发送 ▸</button>
      <button id="chatstop" title="停止本轮生成" disabled>■ 停止</button>
    </div>
  </div>
</div>
<div id="topicmask" class="modal-mask">
  <div class="modal">
    <div class="modal-h">⑂ 分支对话</div>
    <div class="modal-tip">对话太长之后 Claude 会变“迟钝”。开一个干净的新话题，它会更专注、回答更准。<br>原来的对话原样保留，随时能点回去看。</div>
    <label class="topt-opt"><input type="radio" name="topicmode" value="fresh"><span>和现在的聊天没关系，从头开始（什么都不带）</span></label>
    <label class="topt-opt"><input type="radio" name="topicmode" value="carry" checked><span>接着现在的内容继续（自动带上相关重点）</span></label>
    <label class="topt-opt"><input type="radio" name="topicmode" value="pick"><span>接着聊，但我自己挑要带哪些内容（带原文）</span></label>
    <div class="modal-lbl">你想聊什么？</div>
    <textarea id="topicq" rows="3" placeholder="输入新话题的第一个问题…（Enter 开始，Shift+Enter 换行）"></textarea>
    <div class="modal-btns">
      <button id="topiccancel" class="btn-sec">取消</button>
      <button id="topicgo" class="btn-pri">开始 →</button>
    </div>
  </div>
</div>
<div id="pickmask" class="modal-mask">
  <div class="modal pickmodal">
    <div class="modal-h">勾选要带进新对话的内容</div>
    <div class="modal-tip">勾选和新话题相关的几段，会把它们的<b>原文</b>原样带进新对话当背景。<span id="pickcount">（已选 0 段）</span></div>
    <div class="pick-tools"><button id="pickall" class="btn-sec">全选</button><button id="picknone" class="btn-sec">清空</button></div>
    <div id="picklist" class="picklist"></div>
    <div class="modal-btns">
      <button id="pickback" class="btn-sec">返回</button>
      <button id="pickgo" class="btn-pri">带这些开始 →</button>
    </div>
  </div>
</div>
<div id="nav">
  <button id="navToc" title="显示/隐藏「我的提问」目录">📑</button>
  <button id="navTop" title="回到顶部">⤒</button>
  <button id="navPage" title="下一页（向下翻一屏）">⇟</button>
  <button id="navBottom" title="跳到底部">⤓</button>
</div>
<script>
// 铺满工作区：msedge --app 的独立窗口允许脚本自调大小。命令行 --start-maximized 在 Edge
// 已有实例时会被忽略，这里用 resizeTo 兜底，无论 Edge 是否已开着都能铺满（不盖任务栏）。
(function(){
  function fill(){ try{ window.moveTo(0,0); window.resizeTo(screen.availWidth, screen.availHeight); }catch(e){} }
  fill(); window.addEventListener("load", fill);
})();
var SESS=[], CUR=null, CUROBJ=null, NEWCHAT=false, SESS_SIG="";
// 多会话并发：每个会话一个常驻 pane；STATUS=运行状态(左侧徽标)；BUSY=该会话是否有一轮在跑
var PANES={}, STATUS={}, BUSY={};
// 停止支持：ABORT[sid]=本轮的 AbortController；STOPREQ[sid]=用户主动按了停止（区分于报错）
var ABORT={}, STOPREQ={};
// 远程批准同步：token -> 解决函数。某条待批准命令若被微信远程批准掉，pollRemoteDone() 会调它，
// 把网页那张卡自动标成「已在微信批准」。card 解决/点击后从这里移除。
var REMOTE_WATCH={};
function statusText(st){ return st==="running"?"运行中":st==="waiting"?"等待中":st==="done"?"本轮完成":""; }

// ===== 每会话独立的思考强度（effort）=====
// 记在 localStorage：sid -> effort。某会话选过就记住，下次打开自动回到该强度；
// 新会话/从没设过的，一律默认「高」。值随每轮按本轮会话发给后端 --effort。
var EFFORT_DEFAULT="high";
function loadEfforts(){ try{ return JSON.parse(localStorage.getItem("reader_effort")||"{}")||{}; }catch(e){ return {}; } }
function effortFor(sid){ var m=loadEfforts(); return (sid && m[sid]) || EFFORT_DEFAULT; }
function saveEffort(sid, val){ if(!sid) return; var m=loadEfforts(); m[sid]=val;
  try{ localStorage.setItem("reader_effort", JSON.stringify(m)); }catch(e){} }
// 把下拉框显示成某会话记录的强度（没记录则默认高）
function syncEffortUI(sid){ var el=document.getElementById("effort"); if(el) el.value=effortFor(sid); }

// ===== 每会话独立的模型（model）=====
// 同 effort 一样按会话记 localStorage：sid -> model 完整 id。没记过的默认 Opus 4.8，
// 与本机终端默认模型一致。值随每轮按本轮会话发给后端 --model。
var MODEL_DEFAULT="claude-opus-4-8";   // = 终端默认模型 Opus 4.8
function loadModels(){ try{ return JSON.parse(localStorage.getItem("reader_model")||"{}")||{}; }catch(e){ return {}; } }
function modelFor(sid){ var m=loadModels(); return (sid && m[sid]) || MODEL_DEFAULT; }   // 空/旧记录回退默认
function saveModel(sid, val){ if(!sid) return; var m=loadModels(); m[sid]=val;
  try{ localStorage.setItem("reader_model", JSON.stringify(m)); }catch(e){} }
function syncModelUI(sid){ var el=document.getElementById("model"); if(el) el.value=modelFor(sid); }

// ---- 消息通知设置（电脑桌面提醒 + 手机微信推送）----
// 存 localStorage：{pc:bool, phone:bool}，默认两者都开。手机开关随每轮 /api/chat 发后端；
// 电脑通知是纯前端浏览器 Notification（仅在窗口不在前台时弹，避免你正盯着看时打扰）。
function loadNotify(){ try{ var m=JSON.parse(localStorage.getItem("reader_notify")||"{}")||{};
  return {pc:m.pc!==false, phone:m.phone!==false}; }catch(e){ return {pc:true,phone:true}; } }
function saveNotify(m){ try{ localStorage.setItem("reader_notify", JSON.stringify(m)); }catch(e){} }
function notifyPhoneOn(){ return loadNotify().phone; }
// 取某会话的简短中文标题，给桌面提醒当正文
function labelOf(sid){
  for(var i=0;i<SESS.length;i++){ if(SESS[i].id===sid){ var s=SESS[i];
    return s.cn_title||s.en_title||s.title||"会话"; } }
  if(CUROBJ&&CUROBJ.id===sid) return CUROBJ.cn_title||CUROBJ.title||"会话";
  return "会话";
}
// 浏览器桌面提醒：「电脑通知」开 + 已授权 时，每轮 waiting / done 都弹（不论窗口在不在前台）
function pcNotify(state, sid){
  try{
    if(!loadNotify().pc) return;
    if(typeof Notification==="undefined" || Notification.permission!=="granted") return;
    var head = state==="waiting" ? "⚠️ 在等你处理" : "✅ 本轮跑完了";
    var n=new Notification(head, {body: labelOf(sid), tag:"reader-"+sid, renotify:true});
    n.onclick=function(){ try{ window.focus(); }catch(e){} try{ n.close(); }catch(e){} };
  }catch(e){}
}
// 初始化通知设置 UI：勾选框回填、开关持久化、🔔 按钮开合弹层、首次开电脑通知申请授权
function initNotifyUI(){
  var pc=document.getElementById("nf_pc"), ph=document.getElementById("nf_phone"),
      btn=document.getElementById("notifybtn"), panel=document.getElementById("notifypanel");
  if(!pc||!ph||!btn||!panel) return;
  var m=loadNotify(); pc.checked=m.pc; ph.checked=m.phone;
  function syncBtn(){ var on=loadNotify(); btn.classList.toggle("on", on.pc||on.phone); }
  syncBtn();
  pc.onchange=function(){
    var cur=loadNotify(); cur.pc=pc.checked; saveNotify(cur); syncBtn();
    if(pc.checked && typeof Notification!=="undefined" && Notification.permission==="default"){
      Notification.requestPermission().then(function(p){
        if(p!=="granted"){ alert("浏览器没给桌面通知权限，电脑提醒会收不到。\n可在地址栏左侧的网站权限里把「通知」改为允许。"); }
      });
    }
  };
  ph.onchange=function(){ var cur=loadNotify(); cur.phone=ph.checked; saveNotify(cur); syncBtn(); };
  btn.onclick=function(ev){ ev.stopPropagation(); panel.classList.toggle("hidden");
    // 打开时若电脑通知已勾选但还没授权，顺手申请一次
    if(!panel.classList.contains("hidden") && pc.checked && typeof Notification!=="undefined"
       && Notification.permission==="default"){ Notification.requestPermission(); } };
  document.addEventListener("click", function(ev){
    if(panel.classList.contains("hidden")) return;
    if(ev.target===btn || panel.contains(ev.target)) return;
    panel.classList.add("hidden");
  });
}

function esc(s){return (s||"").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");}

// 轻量 markdown 渲染（代码块/行内码/标题/列表/表格/粗体/链接）
function md(src){
  src = src.replace(/\r\n/g,"\n");
  var out=[], lines=src.split("\n"), i=0;
  function inline(t){
    t = esc(t);
    t = t.replace(/`([^`]+)`/g, function(_,c){return "<code>"+c+"</code>";});
    t = t.replace(/\*\*([^*]+)\*\*/g,"<strong>$1</strong>");
    t = t.replace(/\*([^*]+)\*/g,"<em>$1</em>");
    t = t.replace(/\[([^\]]+)\]\(([^)]+)\)/g,'<a href="$2" target="_blank">$1</a>');
    return t;
  }
  while(i<lines.length){
    var ln=lines[i];
    // 代码块
    var fence=ln.match(/^```(\w*)/);
    if(fence){
      var code=[]; i++;
      while(i<lines.length && !/^```/.test(lines[i])){code.push(lines[i]); i++;}
      i++;
      out.push("<pre><code>"+esc(code.join("\n"))+"</code></pre>");
      continue;
    }
    // 标题
    var h=ln.match(/^(#{1,4})\s+(.*)/);
    if(h){out.push("<h"+h[1].length+">"+inline(h[2])+"</h"+h[1].length+">"); i++; continue;}
    // 表格
    if(/^\s*\|.*\|\s*$/.test(ln) && i+1<lines.length && /^\s*\|?[\s:|-]+\|?\s*$/.test(lines[i+1])){
      var head=ln.split("|").slice(1,-1).map(function(x){return x.trim();});
      i+=2; var rows=[];
      while(i<lines.length && /^\s*\|.*\|\s*$/.test(lines[i])){
        rows.push(lines[i].split("|").slice(1,-1).map(function(x){return x.trim();})); i++;
      }
      var tb="<table><thead><tr>"+head.map(function(c){return "<th>"+inline(c)+"</th>";}).join("")+"</tr></thead><tbody>";
      tb+=rows.map(function(r){return "<tr>"+r.map(function(c){return "<td>"+inline(c)+"</td>";}).join("")+"</tr>";}).join("");
      out.push(tb+"</tbody></table>"); continue;
    }
    // 引用
    if(/^>\s?/.test(ln)){
      var q=[];
      while(i<lines.length && /^>\s?/.test(lines[i])){q.push(lines[i].replace(/^>\s?/,"")); i++;}
      out.push("<blockquote>"+inline(q.join(" "))+"</blockquote>"); continue;
    }
    // 列表
    if(/^\s*[-*]\s+/.test(ln)){
      var items=[];
      while(i<lines.length && /^\s*[-*]\s+/.test(lines[i])){items.push(lines[i].replace(/^\s*[-*]\s+/,"")); i++;}
      out.push("<ul>"+items.map(function(x){return "<li>"+inline(x)+"</li>";}).join("")+"</ul>"); continue;
    }
    if(/^\s*\d+\.\s+/.test(ln)){
      var oi=[];
      while(i<lines.length && /^\s*\d+\.\s+/.test(lines[i])){oi.push(lines[i].replace(/^\s*\d+\.\s+/,"")); i++;}
      out.push("<ol>"+oi.map(function(x){return "<li>"+inline(x)+"</li>";}).join("")+"</ol>"); continue;
    }
    // 空行
    if(/^\s*$/.test(ln)){i++; continue;}
    // 段落（合并连续非空行）
    var para=[ln]; i++;
    while(i<lines.length && !/^\s*$/.test(lines[i]) && !/^(#{1,4}\s|```|\s*[-*]\s|\s*\d+\.\s|>\s?|\s*\|)/.test(lines[i])){
      para.push(lines[i]); i++;
    }
    out.push("<p>"+inline(para.join(" "))+"</p>");
  }
  return out.join("\n");
}

function fmtTime(s){
  if(!s) return "";
  try{
    var d=new Date(s);
    var p=function(n){return (n<10?"0":"")+n;};
    return d.getFullYear()+"-"+p(d.getMonth()+1)+"-"+p(d.getDate())+" "+p(d.getHours())+":"+p(d.getMinutes());
  }catch(e){return s;}
}

function renderList(filter){
  var box=document.getElementById("list"); box.innerHTML="";
  var f=(filter||"").toLowerCase();
  var shown=0;
  SESS.forEach(function(s){
    if(f && ((s.cn_title||"")+" "+(s.en_title||"")+" "+s.title+" "+s.preview+" "+s.project_label).toLowerCase().indexOf(f)<0) return;
    shown++;
    var el=document.createElement("div");
    el.className="item"+(CUR===s.id?" active":"");
    el.dataset.sid=s.id;
    var main=s.cn_title||s.en_title||s.title;
    var en=(s.cn_title && s.en_title && s.en_title!==s.cn_title)?s.en_title:"";
    var st=STATUS[s.id]||"";
    el.innerHTML='<div class="t">'+esc(main)+'</div>'+
      (en?'<div class="ten">'+esc(en)+'</div>':'')+
      (s.origin?'<div class="branchtag">⑂ 分支 · 来自《'+esc(s.origin_title||"原对话")+'》</div>':'')+
      '<div class="meta"><span>'+fmtTime(s.ts_last)+'</span><span>'+s.count+' 条</span>'+
      (s.branch?'<span>⎇ '+esc(s.branch)+'</span>':'')+
      (st?'<span class="st '+st+'">'+statusText(st)+'</span>':'')+'</div>'+
      '<div class="proj">'+esc(s.project_label)+'</div>'+
      '<button class="del" title="删除此对话（送入回收站，可还原）">🗑</button>';
    el.onclick=function(){open(s);};
    el.querySelector(".del").onclick=function(ev){ev.stopPropagation(); doDelete(s,this);};
    box.appendChild(el);
  });
  document.getElementById("count").textContent="共 "+SESS.length+" 个会话"+(f?("，匹配 "+shown):"");
}

function blockHtml(b){
  if(b.kind==="text") return '<div class="bubble">'+md(b.text)+'</div>';
  if(b.kind==="thinking")
    return '<details class="fold think"><summary>💭 思考过程</summary><div class="body">'+esc(b.text)+'</div></details>';
  if(b.kind==="tool_use"){
    var inp=""; try{inp=JSON.stringify(b.input,null,2);}catch(e){inp=String(b.input);}
    var hint=""; try{
      if(b.input&&b.input.command) hint=b.input.command;
      else if(b.input&&b.input.file_path) hint=b.input.file_path;
      else if(b.input&&b.input.pattern) hint=b.input.pattern;
    }catch(e){}
    return '<details class="fold toolmini"><summary>调用 <span class="toolname">'+esc(b.name)+'</span>'+
      (hint?' <span class="th">'+esc(String(hint).slice(0,100))+'</span>':'')+'</summary>'+
      '<div class="body"><pre><code>'+esc(inp)+'</code></pre></div></details>';
  }
  if(b.kind==="tool_result"){
    var txt=b.text||""; var big=txt.length>4000; var show=big?txt.slice(0,4000)+"\n…（已截断）":txt;
    return '<details class="fold toolmini res"><summary>结果'+(big?"（较长）":"")+'</summary>'+
      '<div class="body"><pre><code>'+esc(show)+'</code></pre></div></details>';
  }
  return "";
}

function open(s){
  CUR=s.id; CUROBJ=s; document.getElementById("chatbar").classList.add("on");
  renderList(document.getElementById("q").value);
  var main=s.cn_title||s.en_title||s.title;
  var en=(s.cn_title && s.en_title && s.en_title!==s.cn_title)?s.en_title+"  ·  ":"";
  document.getElementById("bti").textContent=main;
  document.getElementById("bsub").textContent=en+s.project_label+"  ·  "+fmtTime(s.ts_first)+"  ·  "+s.count+" 条消息";
  var rb=document.getElementById("resume"); rb.disabled=false;
  rb.onclick=function(){doResume(s.id,rb);};
  document.getElementById("newtopic").disabled=false;   // 打开会话即可「分支对话」
  syncEffortUI(s.id);   // 下拉框回到这个会话记录的强度（没记过则默认高）
  syncModelUI(s.id);    // 模型同理（没记过则默认=终端默认模型）
  refreshChatInput();
  // 已加载过的会话（可能正在后台跑）：直接显示它的 pane，不重建、不打断流式输出
  var ex=getPane(s.id);
  if(ex && ex._loaded){ showPane(s.id); renderToc(ex._toc||[]); return; }
  var pane=ex||makePane(s.id);
  pane.innerHTML='<div class="spin">加载中…</div>';
  showPane(s.id);
  fetch("/api/session/"+s.id).then(function(r){
    if(!r.ok) throw new Error("HTTP "+r.status);
    return r.json();
  }).then(function(d){
    if(!d.messages) throw new Error(d.error||"返回数据异常");
    var h='<div class="wrap">';
    if(d.origin && d.origin.origin){   // 本会话是「分支对话」延展出来的 -> 顶部显示来源条
      h+='<div class="srcbar">⑂ 这是从《'+esc(d.origin.origin_title||"原对话")+'》延展出来的'+
         '　<a class="srcback" data-oid="'+esc(d.origin.origin)+'">↩ 回去看原对话</a></div>';
      if(d.origin.summary)
        h+='<details class="carrybox"><summary>📎 已带上前面的重点（点开看）</summary><div class="body">'+esc(d.origin.summary)+'</div></details>';
    }
    if(!d.messages.length){h+='<div class="empty">这个会话没有可显示的消息</div>';}
    var toc=[]; var pfx=s.id.slice(0,8)+"_";   // pane 内 DOM id 加会话前缀，避免多 pane 间 id 撞车
    function hasRealText(m){
      for(var i=0;i<m.blocks.length;i++){
        var b=m.blocks[i], t=(b.text||"").trim();
        if(b.kind==="text" && t && t.charAt(0)!=="<") return true;
      }
      return false;
    }
    function onlyToolResult(m){
      for(var i=0;i<m.blocks.length;i++){ if(m.blocks[i].kind!=="tool_result") return false; }
      return m.blocks.length>0;
    }
    function blocksHtml(blocks){
      var s="";
      blocks.forEach(function(b){ try{ s+=blockHtml(b); }catch(e){ s+=''; } });
      return s;
    }
    // 把一轮的工具调用/结果收成一行「🔧 工具调用 ×N」，点开看详情（与实时一致）
    function toolsFold(toolBlocks){
      if(!toolBlocks.length) return "";
      var n=0, rows="";
      toolBlocks.forEach(function(b){
        if(b.kind==="tool_use"){
          n++;
          var inp=""; try{inp=JSON.stringify(b.input,null,2);}catch(e){inp=String(b.input);}
          var hint=""; try{
            if(b.input&&b.input.command) hint=b.input.command;
            else if(b.input&&b.input.file_path) hint=b.input.file_path;
            else if(b.input&&b.input.pattern) hint=b.input.pattern;
          }catch(e){}
          rows+='<div class="trow">调用 <span class="toolname">'+esc(b.name)+'</span>'+
            (hint?' <span class="th">'+esc(String(hint).slice(0,160))+'</span>':'')+
            '<pre><code>'+esc(inp)+'</code></pre></div>';
        } else if(b.kind==="tool_result"){
          var txt=b.text||""; var big=txt.length>2000; var show=big?txt.slice(0,2000)+"\n…（已截断）":txt;
          rows+='<div class="trow res">↳ 结果<pre><code>'+esc(show)+'</code></pre></div>';
        }
      });
      if(!n && !rows) return "";
      return '<details class="fold toolmini"><summary>工具调用 ×'+n+'</summary><div class="body">'+rows+'</div></details>';
    }
    var gi=0;
    for(var mi=0; mi<d.messages.length;){
      var m=d.messages[mi];
      var isUser=m.role==="user";
      // 1) 运行时注入（技能/工作流/自动循环等）：纯噪音，历史里直接跳过不渲染，省阅读面积。
      //    必须显式跳过——这类消息常含「人话」文本，若不拦会落到下面分支被误当成你说的话。
      if(isUser && m.meta){ mi++; continue; }
      // 1.5) 「批准并执行」回喂模型的「（系统）…」回执：同样跳过，别占地方、也别冒充你说的话。
      if(isUser && sysEchoText(m)){ mi++; continue; }
      // 2) 用户本人真说的话
      if(isUser && hasRealText(m)){
        var idu=pfx+"m"+(gi++);
        h+='<div class="msg user" id="'+idu+'"><div class="who"><span class="role user">你</span><span>'+fmtTime(m.ts)+'</span></div>'+blocksHtml(m.blocks)+'</div>';
        var ut=firstUserText(m); if(ut) toc.push({id:idu, text:ut});
        mi++; continue;
      }
      // 3) Claude 的一轮：把连续的 assistant + 纯工具结果(user) 合并成一条——
      //    所有正文汇进一个气泡，思考/工具调用作为下面的小行（与新对话实时风格一致）
      var texts=[], thinks=[], tools=[], ts0=m.ts, startMi=mi;
      while(mi<d.messages.length){
        var mm=d.messages[mi];
        var take=(mm.role==="assistant") || (mm.role==="user" && !mm.meta && onlyToolResult(mm));
        if(!take) break;
        mm.blocks.forEach(function(b){
          if(b.kind==="text"){ if((b.text||"").trim()) texts.push(b.text); }
          else if(b.kind==="thinking") thinks.push(b);
          else tools.push(b);                 // tool_use / tool_result
        });
        mi++;
      }
      // 兜底防死循环：这条消息没被上面任何分支消费（典型是只含「<系统提醒>」之类的 user 消息），
      // 若不强制前进，外层 for 会卡在同一 mi 上无限追加，h 越涨越大直到爆「Invalid string length」。
      if(mi===startMi){ mi++; continue; }
      // 丢掉 Claude 对系统「Continue…」之类注入的自动回应「No response requested.」——纯噪音。
      // （它本来跟上面的「命令/系统」成对出现，现在那条已隐藏，剩它一条更碍眼。）
      texts=texts.filter(function(t){ return t.trim()!=="No response requested."; });
      // 整轮被过滤空了（无正文、无思考、无工具）：直接跳过，连空气泡都不渲染。
      if(!texts.length && !thinks.length && !tools.length) continue;
      var ida=pfx+"m"+(gi++);
      h+='<div class="msg asst" id="'+ida+'"><div class="who"><span class="role asst">Claude</span><span>'+fmtTime(ts0)+'</span></div>';
      if(texts.length) h+='<div class="bubble">'+md(texts.join("\n\n"))+'</div>';
      h+=blocksHtml(thinks);                   // 思考各自一个折叠
      h+=toolsFold(tools);                     // 工具调用收成一行
      if(!texts.length && !thinks.length && !tools.length)
        h+='<div class="bubble"><span class="chip">（无文字回复）</span></div>';
      h+='</div>';
    }
    h+='</div>';
    pane.innerHTML=h;
    var sbk=pane.querySelector(".srcback");   // 来源条「回去看原对话」
    if(sbk) sbk.onclick=function(){ var o=findSess(this.getAttribute("data-oid")); if(o) open(o); else alert("原对话不在列表里（可能已删除）。"); };
    pane._loaded=true; pane._toc=toc;
    if(CUR===s.id){ renderToc(toc); document.getElementById("conv").scrollTop=0; }
  }).catch(function(e){
    pane.innerHTML='<div class="empty">加载失败：'+esc(String(e.message||e))+'<br><br>'+
      '请确认启动阅读器的那个终端窗口还开着（关掉窗口=服务停止），然后刷新本页（F5）。</div>';
  });
}

function doResume(id,btn){
  var old=btn.textContent; btn.textContent="正在打开终端…"; btn.disabled=true;
  fetch("/api/resume/"+id).then(function(r){return r.json();}).then(function(d){
    if(d.ok){btn.textContent="✓ 已在新终端打开";}
    else{btn.textContent="✗ 失败"; alert("启动失败: "+(d.error||""));}
    setTimeout(function(){btn.textContent=old; btn.disabled=false;},2500);
  }).catch(function(e){btn.textContent=old; btn.disabled=false; alert("请求失败: "+e);});
}

// 点亮「在终端中继续对话」并指向指定会话。按钮是全局单例、只反映当前所看会话，
// 所以仅当 sid 正是当前会话时才动它（切到别的会话时由 open() 负责点亮）。
// 新对话首发落盘后、或本轮批准/跳过结束后调用，避免按钮卡在 newChat 置的灰色态。
function armResume(sid){
  if(!sid || sid!==CUR) return;
  var rb=document.getElementById("resume");
  rb.disabled=false;
  rb.onclick=function(){ doResume(sid, rb); };
}

function doDelete(s,btn){
  var name=s.cn_title||s.en_title||s.title;
  var isBranch=!!(s.origin);                                   // 这条本身是分支吗
  var kids=SESS.filter(function(x){ return x.origin===s.id; });// 有没有从它分出去的子分支
  var msg='确定删除这个对话吗？\n\n「'+name+'」\n\n会话文件会被送进【回收站】（可还原），中文标题缓存也一并清掉。';
  if(isBranch) msg+='\n\n📌 这是《'+(s.origin_title||'原对话')+'》的一条分支——删它【只删这条分支】，不影响原对话。';
  if(kids.length) msg+='\n\n⚠️ 有 '+kids.length+' 条从这个对话分出去的分支；删它【不会】删掉那些分支，它们会作为独立对话保留。';
  if(!confirm(msg)) return;
  btn.disabled=true; btn.textContent="…";
  fetch("/api/delete/"+encodeURIComponent(s.id),{method:"POST"}).then(function(r){return r.json();}).then(function(d){
    if(!d.ok){ btn.disabled=false; btn.textContent="🗑"; alert("删除失败: "+(d.error||"")); return; }
    var wasOpen=(CUR===s.id), originSid=s.origin||"";
    SESS=SESS.filter(function(x){return x.id!==s.id;});
    // 清掉该会话的 pane 与并发状态
    if(PANES[s.id]){ PANES[s.id].remove(); delete PANES[s.id]; }
    delete STATUS[s.id]; delete BUSY[s.id];
    renderList(document.getElementById("q").value);   // 先重绘列表（按钮随旧节点一起移除）
    if(wasOpen){
      // 删掉的是「正在看的」对话：若它是分支，自动跳回原对话，避免视图清空让人误以为「全没了」
      var origin=originSid?findSess(originSid):null;
      if(origin){ open(origin); return; }
      CUR=null; CUROBJ=null; document.getElementById("chatbar").classList.remove("on");
      document.getElementById("bti").textContent="选择左侧一个会话开始阅读";
      document.getElementById("bsub").textContent="";
      document.getElementById("conv").innerHTML='<div class="empty">已删除（文件在回收站里，可还原）。← 从左边挑一个历史会话</div>';
      document.getElementById("resume").disabled=true; document.getElementById("newtopic").disabled=true;
      renderToc([]);
    }
  }).catch(function(e){ btn.disabled=false; btn.textContent="🗑"; alert("请求失败: "+e); });
}

// ---- 次级目录：本会话"我的提问"索引 ----
var TOC=[];
var LIVEID=0;   // 网页内对话实时发的消息，给个唯一 id 以便目录点击跳转

// 是不是「批准并执行」后回喂给模型的系统回执（以「（系统）」开头）——不是你本人说的话
function sysEchoText(m){
  if(m.meta) return false;
  for(var i=0;i<m.blocks.length;i++){
    var b=m.blocks[i];
    if(b.kind!=="text") continue;
    var t=(b.text||"").trim();
    if(!t) continue;
    if(t.charAt(0)==="<") continue;
    return t.indexOf("（系统）")===0;
  }
  return false;
}

// 取一条用户消息里第一段真正的"人话"（跳过系统注入/命令包裹/纯工具结果）
function firstUserText(m){
  if(m.meta) return "";                       // 运行时注入，不算提问
  for(var i=0;i<m.blocks.length;i++){
    var b=m.blocks[i];
    if(b.kind==="text"){
      var t=(b.text||"").trim();
      if(!t) continue;
      if(t.charAt(0)==="<") continue;          // 系统提醒/命令包裹
      if(t.indexOf("[Request interrupted")===0) continue;  // 运行时中断状态
      if(t.indexOf("（系统）")===0) continue;   // 批准命令后回喂模型的回执，不是你的提问
      return t;
    }
  }
  return "";
}

function renderToc(items){
  TOC=items||[];
  var box=document.getElementById("toclist");
  document.getElementById("toccount").textContent=TOC.length?("("+TOC.length+")"):"";
  if(!TOC.length){
    box.innerHTML='<div class="tochint">这个会话里没有可定位的提问。</div>';
    return;
  }
  box.innerHTML="";
  TOC.forEach(function(it,idx){
    var el=document.createElement("div");
    el.className="tocitem"; el.dataset.idx=idx;
    var pv=it.text.replace(/\s+/g," ").trim();
    if(pv.length>48) pv=pv.slice(0,48)+"…";
    el.innerHTML='<span class="n">'+(idx+1)+'</span>'+esc(pv);
    el.onclick=function(){jumpTo(it.id);};
    box.appendChild(el);
  });
}

function jumpTo(id){
  var c=document.getElementById("conv"), t=document.getElementById(id);
  if(!c||!t) return;
  var top=t.getBoundingClientRect().top - c.getBoundingClientRect().top + c.scrollTop - 12;
  c.scrollTo({top:Math.max(0,top), behavior:"smooth"});
  t.classList.add("flash");
  setTimeout(function(){t.classList.remove("flash");},1200);
}

// 滚动联动：正文看到哪句，目录里对应项高亮
function syncToc(){
  if(!TOC.length) return;
  var c=document.getElementById("conv");
  var ct=c.getBoundingClientRect().top, cur=-1;
  for(var i=0;i<TOC.length;i++){
    var t=document.getElementById(TOC[i].id);
    if(!t) continue;
    if(t.getBoundingClientRect().top - ct <= 90) cur=i; else break;
  }
  var items=document.querySelectorAll(".tocitem");
  for(var k=0;k<items.length;k++) items[k].classList.toggle("active", k===cur);
  if(cur>=0 && items[cur]) items[cur].scrollIntoView({block:"nearest"});
}
(function(){
  var pending=false;
  document.getElementById("conv").addEventListener("scroll",function(){
    if(pending) return; pending=true;
    requestAnimationFrame(function(){pending=false; syncToc();});
  });
})();

function toggleToc(){ document.getElementById("toc").classList.toggle("hidden"); }
document.getElementById("navToc").onclick=toggleToc;
document.getElementById("tocClose").onclick=toggleToc;

document.getElementById("q").addEventListener("input",function(e){renderList(e.target.value);});

// 改强度即记到当前会话名下；没开任何会话时不记（避免污染默认）
document.getElementById("effort").addEventListener("change",function(){ if(CUR) saveEffort(CUR, this.value); });
// 改模型同理：按当前会话记忆
document.getElementById("model").addEventListener("change",function(){ if(CUR) saveModel(CUR, this.value); });

// 开一个全新对话：生成新 session-id，首次发送时由后端用 --session-id 创建
function newUUID(){
  if(window.crypto && crypto.randomUUID) return crypto.randomUUID();
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g,function(c){
    var r=Math.random()*16|0, v=(c==='x')?r:(r&0x3|0x8); return v.toString(16);});
}
function newChat(){
  var uuid=newUUID();
  CUR=uuid; NEWCHAT=true;
  CUROBJ={id:uuid, cwd:"", cn_title:"新对话", en_title:"", title:"新对话", project_label:""};
  document.getElementById("chatbar").classList.add("on");
  document.getElementById("bti").textContent="🆕 新对话";
  document.getElementById("bsub").textContent="全新会话 · 首次发送后创建（工作目录可在 config.json 设置）";
  document.getElementById("resume").disabled=true;
  var pane=makePane(uuid); pane._loaded=true; pane._toc=[];
  pane.innerHTML='<div class="wrap"><div class="empty">新对话 —— 在下面输入你的第一句话开始。</div></div>';
  showPane(uuid);
  renderToc([]);
  renderList(document.getElementById("q").value);
  syncEffortUI(uuid);   // 新会话没记录 -> 默认高
  syncModelUI(uuid);    // 新会话没记录 -> 默认=终端默认模型
  refreshChatInput();
  document.getElementById("chatin").focus();
}
document.getElementById("newchat").onclick=newChat;

// ====== 分支对话 / 上下文接力 ======
// 基于当前对话开一个干净的新会话：carry=带上和新问题相关的重点（后端针对性提炼），
// fresh=什么都不带，pick=自己挑要带的原文。原对话原样保留。新会话用现成的 newChat()+chatTurn() 通路创建。
var TOPIC_ORIGIN=null;
function findSess(id){ for(var i=0;i<SESS.length;i++){ if(SESS[i].id===id) return SESS[i]; } return null; }
function openNewTopic(){
  if(!CUR || !CUROBJ){ alert("先打开一个对话，再开分支对话。"); return; }
  TOPIC_ORIGIN={id:CUR, title:(CUROBJ.cn_title||CUROBJ.en_title||CUROBJ.title||"对话"), cwd:(CUROBJ.cwd||"")};
  document.getElementById("topicq").value="";
  var rs=document.getElementsByName("topicmode");
  for(var i=0;i<rs.length;i++) rs[i].checked=(rs[i].value==="carry");
  document.getElementById("topicmask").classList.add("on");
  setTimeout(function(){document.getElementById("topicq").focus();},30);
}
function closeNewTopic(){ document.getElementById("topicmask").classList.remove("on"); }
var TOPIC_Q="";          // pick 模式下暂存的问题
var PICK_TURNS=[];       // 挑选清单的「一问一答」数据
function startNewTopic(){
  var q=document.getElementById("topicq").value.trim();
  if(!q){ document.getElementById("topicq").focus(); return; }
  var mode="carry", rs=document.getElementsByName("topicmode");
  for(var i=0;i<rs.length;i++){ if(rs[i].checked) mode=rs[i].value; }
  if(mode==="pick"){ TOPIC_Q=q; closeNewTopic(); showPickList(); return; }   // 先去勾选清单
  closeNewTopic();
  proceedTopic(mode, q, null);
}
// 真正建新会话并开聊。mode: fresh / carry / pick；picks: pick 模式选中的消息 uuid 数组
function proceedTopic(mode, q, picks){
  var origin=TOPIC_ORIGIN||{};
  newChat();                       // 建全新会话（新 sid、建 pane、NEWCHAT=true）
  var newSid=CUR;
  document.getElementById("bti").textContent="🌿 分支对话";
  document.getElementById("bsub").textContent="接着《"+(origin.title||"对话")+"》· 准备中…";
  var pane=getPane(newSid), wrap=pane&&pane.querySelector(".wrap");
  if(wrap){ var ph=wrap.querySelector(".empty"); if(ph) ph.remove(); }
  if(origin.id && wrap){           // 来源条
    var sb=document.createElement("div"); sb.className="srcbar";
    sb.innerHTML='⑂ 这是从《'+esc(origin.title||"对话")+'》延展出来的　<a class="srcback">↩ 回去看原对话</a>';
    wrap.appendChild(sb);
    sb.querySelector(".srcback").onclick=function(){ var o=findSess(origin.id); if(o) open(o); };
  }
  var model=modelFor(newSid), tag=newSid.slice(0,8);
  if(mode==="fresh"){
    fetch("/api/topic-prep",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({origin_sid:origin.id,origin_title:origin.title,question:q,mode:"fresh",new_sid:newSid,cwd:origin.cwd})}).catch(function(){});
    document.getElementById("bsub").textContent="全新话题";
    chatTurn(q,{sid:newSid,cwd:origin.cwd});
    return;
  }
  // carry（自动提炼）/ pick（带原文）：都要等后端准备好开场白再开聊
  var prep=document.createElement("div"); prep.className="empty"; prep.id="prep_"+tag;
  prep.textContent=(mode==="carry"?"⏳ 正在帮你整理前面的相关重点…（稍候几秒）":"⏳ 正在准备…");
  if(wrap) wrap.appendChild(prep);
  var payload={origin_sid:origin.id,origin_title:origin.title,question:q,mode:mode,new_sid:newSid,cwd:origin.cwd,model:model};
  if(picks) payload.picks=picks;
  fetch("/api/topic-prep",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)})
    .then(function(r){return r.json();}).then(function(d){
      var pm=document.getElementById("prep_"+tag); if(pm) pm.remove();
      if(d&&d.carried&&d.summary&&wrap){
        var cb=document.createElement("details"); cb.className="carrybox";
        cb.innerHTML='<summary>📎 已带上前面的内容（点开看）</summary><div class="body"></div>';
        cb.querySelector(".body").textContent=d.summary; wrap.appendChild(cb);
      }
      document.getElementById("bsub").textContent="接着《"+(origin.title||"对话")+"》延展";
      chatTurn((d&&d.prompt)?d.prompt:q,{sid:newSid,cwd:origin.cwd,displayText:q});
    }).catch(function(){
      var pm=document.getElementById("prep_"+tag); if(pm) pm.remove();
      chatTurn(q,{sid:newSid,cwd:origin.cwd});   // 失败：降级为只带问题
    });
}
// 「我自己挑」：拉原对话、按一问一答列出可勾选清单
function showPickList(){
  var origin=TOPIC_ORIGIN||{};
  if(!origin.id){ alert("找不到原对话。"); return; }
  var box=document.getElementById("picklist");
  box.innerHTML='<div class="empty" style="padding:16px">加载中…</div>';
  document.getElementById("pickmask").classList.add("on");
  function firstText(m){
    for(var i=0;i<m.blocks.length;i++){ var b=m.blocks[i];
      if(b.kind==="text"){ var t=(b.text||"").trim(); if(t&&t.charAt(0)!=="<") return t; } }
    return "";
  }
  fetch("/api/session/"+origin.id).then(function(r){return r.json();}).then(function(d){
    var msgs=(d&&d.messages)||[]; PICK_TURNS=[]; var cur=null;
    for(var i=0;i<msgs.length;i++){
      var m=msgs[i]; if(m.meta) continue;
      if(m.role==="user"){
        var qt=firstText(m); if(!qt) continue;       // 跳过没正文的 user（工具结果等）
        cur={q:qt, a:"", uuids:[m.uuid]}; PICK_TURNS.push(cur);
      }else if(m.role==="assistant" && cur){
        cur.uuids.push(m.uuid); if(!cur.a){ var at=firstText(m); if(at) cur.a=at; }
      }
    }
    if(!PICK_TURNS.length){ box.innerHTML='<div class="empty" style="padding:16px">这个对话没有可挑选的问答。</div>'; updatePickCount(); return; }
    var h="";
    for(var k=0;k<PICK_TURNS.length;k++){ var tn=PICK_TURNS[k];
      h+='<label class="pickrow"><input type="checkbox" data-i="'+k+'">'+
         '<span class="pk-body"><div class="pk-q">'+esc(tn.q.slice(0,120))+'</div>'+
         (tn.a?'<div class="pk-a">'+esc(tn.a.slice(0,140))+'</div>':'')+'</span></label>';
    }
    box.innerHTML=h;
    var cbs=box.querySelectorAll('input[type=checkbox]');
    for(var j=0;j<cbs.length;j++) cbs[j].onchange=updatePickCount;
    updatePickCount();
  }).catch(function(){ box.innerHTML='<div class="empty" style="padding:16px">加载失败。</div>'; });
}
function updatePickCount(){
  var n=document.getElementById("picklist").querySelectorAll('input[type=checkbox]:checked').length;
  document.getElementById("pickcount").textContent="（已选 "+n+" 段）";
}
function closePickList(){ document.getElementById("pickmask").classList.remove("on"); }
document.getElementById("newtopic").onclick=openNewTopic;
document.getElementById("pickall").onclick=function(){
  var cbs=document.getElementById("picklist").querySelectorAll('input[type=checkbox]');
  for(var i=0;i<cbs.length;i++) cbs[i].checked=true; updatePickCount();
};
document.getElementById("picknone").onclick=function(){
  var cbs=document.getElementById("picklist").querySelectorAll('input[type=checkbox]');
  for(var i=0;i<cbs.length;i++) cbs[i].checked=false; updatePickCount();
};
document.getElementById("pickback").onclick=function(){ closePickList(); document.getElementById("topicmask").classList.add("on"); };
document.getElementById("pickmask").addEventListener("click",function(e){ if(e.target===this) closePickList(); });
document.getElementById("pickgo").onclick=function(){
  var cbs=document.getElementById("picklist").querySelectorAll('input[type=checkbox]:checked');
  if(!cbs.length){ alert("至少勾选一段；或点「返回」改用自动/全新。"); return; }
  var uuids=[];
  for(var i=0;i<cbs.length;i++){ var t=PICK_TURNS[+cbs[i].getAttribute("data-i")]; if(t) uuids=uuids.concat(t.uuids); }
  closePickList();
  proceedTopic("pick", TOPIC_Q, uuids);
};
document.getElementById("topiccancel").onclick=closeNewTopic;
document.getElementById("topicgo").onclick=startNewTopic;
document.getElementById("topicmask").addEventListener("click",function(e){ if(e.target===this) closeNewTopic(); });
document.getElementById("topicq").addEventListener("keydown",function(e){
  if(e.key==="Enter"&&!e.shiftKey){ e.preventDefault(); startNewTopic(); }
});

// 关闭阅读器：停服务器 + 关掉后台终端窗口
document.getElementById("closeapp").onclick=function(){
  if(!confirm("确定关闭阅读器吗？\n\n后台服务会停止，启动它的终端窗口也会一起关闭，本窗口也会尝试自动关闭。\n需要时重新双击启动器即可再次打开。")) return;
  fetch("/api/shutdown",{method:"POST"}).catch(function(){});   // 服务器会随即退出，响应可能收不到
  // app 窗口（阅读器用 msedge --app 启动）允许脚本自关；先尝试 window.close()，
  // 普通标签页关不掉，就退回显示告别页让用户手动叉掉。给后台一点时间发出 shutdown。
  setTimeout(function(){
    try{ window.close(); }catch(e){}
    document.body.innerHTML='<div style="display:flex;flex-direction:column;align-items:center;'+
      'justify-content:center;height:100vh;background:#1a1915;color:#9c968a;text-align:center;'+
      'font-size:16px;font-family:sans-serif">'+
      '<div style="font-size:40px;margin-bottom:14px">👋</div>'+
      '阅读器已关闭，后台服务已停止、终端窗口已退出。<br>若本窗口没自动关闭，手动叉掉即可。'+
      '<br><br><span style="font-size:13px;color:#6f6a60">需要时重新双击启动器即可再次启动。</span></div>';
  }, 150);
};

// 拉取会话列表并按需重绘。用签名比对：内容没变就不重绘，避免轮询时左侧闪烁、
// 也不打断鼠标 hover。覆盖一切新会话来源：网页内「新对话」首发后后端新建的、
// 以及外部 CLI/桌面新开或更新的会话——再不必手动刷新页面。
function refreshSessions(cb){
  fetch("/api/sessions").then(function(r){return r.json();}).then(function(d){
    if(!Array.isArray(d)) return;
    SESS=d;
    var sig=d.map(function(s){
      return s.id+":"+s.count+":"+(s.ts_last||"")+":"+(s.cn_title||"")+":"+(s.en_title||"");
    }).join("|");
    if(sig!==SESS_SIG){ SESS_SIG=sig; renderList(document.getElementById("q").value); }
    if(cb) cb();
  }).catch(function(){});
}
// 任一会话正在流式生成时，跳过这次后台轮询。原因：/api/sessions 会让后端逐行重扫
// 全部会话文件（几十 MB），纯 Python 解析长时间占 GIL，会把正在跑的 /api/chat 流式线程
// 憋住——表现为「聊天回复卡顿、刷新浏览器才一下子全出来」。聊天进行中本就不需要刷列表，
// 本轮结束时 finish() 会主动刷一次；这样既不抢占流式，列表也照样及时更新。
function anyBusy(){ for(var k in BUSY){ if(BUSY[k]) return true; } return false; }
function pollSessions(){ if(anyBusy()) return; refreshSessions(); }
initNotifyUI();   // 初始化「消息通知设置」弹层（电脑/手机开关）
refreshSessions();
setInterval(pollSessions, 5000);   // 每 5 秒后台自动刷新列表（流式进行中自动让路）
// 远程批准同步轮询：有待批准卡在等时，每 4 秒问一次后端「哪些 token 已被微信远程批准」，
// 命中就把对应卡片自动收尾（标「已在微信批准」），省得用户手动跳过、也防误点批准重复执行。
function reloadSessionView(sid){
  // 远程批准后服务端续跑了会话，但内容只在 jsonl 里、网页没接到流 —— 把这个会话的 pane 拆掉重载，
  // 让它从 /api/session 重新拉取渲染（含续跑的新回复）。只在正看着该会话时做。
  setTimeout(function(){
    try{
      if(sid!==CUR) return;
      if(PANES[sid]){ PANES[sid].remove(); delete PANES[sid]; }
      if(CUROBJ && CUROBJ.id===sid) open(CUROBJ);
    }catch(e){}
    refreshSessions();
  }, 700);
}
function pollRemoteDone(){
  var toks=Object.keys(REMOTE_WATCH); if(!toks.length) return;
  fetch("/api/remote/done").then(function(r){return r.json();}).then(function(d){
    var done=(d&&d.done)||[];
    done.forEach(function(t){
      var w=REMOTE_WATCH[String(t)]; if(!w) return;
      var wsid=w.sid;
      (w.fns||[]).slice().forEach(function(fn){ try{ fn(); }catch(e){} });
      delete REMOTE_WATCH[String(t)];
      reloadSessionView(wsid);   // 把续跑结果刷出来（Bug2）
    });
  }).catch(function(){});
}
setInterval(pollRemoteDone, 4000);

// 右下角导航按钮（作用于会话正文滚动区 #conv）
(function(){
  function conv(){return document.getElementById("conv");}
  document.getElementById("navTop").onclick=function(){
    conv().scrollTo({top:0,behavior:"smooth"});
  };
  document.getElementById("navBottom").onclick=function(){
    var c=conv(); c.scrollTo({top:c.scrollHeight,behavior:"smooth"});
  };
  document.getElementById("navPage").onclick=function(){
    var c=conv(); c.scrollBy({top:Math.round(c.clientHeight*0.9),behavior:"smooth"});
  };
})();

// ===== 网页内对话（多会话并发）=====
// 每个会话在 #conv 里有自己的常驻 pane；只显示当前会话的，其余隐藏但仍在后台接流。
function getPane(sid){ return PANES[sid]||null; }
function makePane(sid){
  var conv=document.getElementById("conv");
  // 第一次建 pane 时，清掉 #conv 里的初始占位（非 pane 节点）
  Array.prototype.slice.call(conv.childNodes).forEach(function(n){
    if(!(n.nodeType===1 && n.classList && n.classList.contains("pane"))) conv.removeChild(n);
  });
  var p=document.createElement("div"); p.className="pane"; p.dataset.sid=sid; p._toc=[];
  conv.appendChild(p); PANES[sid]=p; return p;
}
function showPane(sid){
  var ps=document.getElementById("conv").querySelectorAll(".pane");
  for(var i=0;i<ps.length;i++) ps[i].classList.toggle("show", ps[i].dataset.sid===sid);
}
function paneWrap(sid){
  var p=getPane(sid)||makePane(sid);
  var w=p.querySelector(".wrap");
  if(!w){ w=document.createElement("div"); w.className="wrap"; p.appendChild(w); }
  return w;
}
// 只在「正在看的就是这个会话」时才滚动，后台会话别打扰当前视图
function scrollConvBottom(sid){
  if(sid && sid!==CUR) return;
  var c=document.getElementById("conv"); c.scrollTop=c.scrollHeight;
}
// 输入框是否可用：取决于当前显示会话是不是正忙。停止键则相反——只在忙时可点。
function refreshChatInput(){
  var busy=!!BUSY[CUR];
  document.getElementById("chatsend").disabled=busy;
  document.getElementById("chatin").disabled=busy;
  document.getElementById("chatstop").disabled=!busy;
}
// 设会话状态 + 刷新左侧徽标；若是当前会话还要更新输入框可用性
function setStatus(sid, st){
  if(st) STATUS[sid]=st; else delete STATUS[sid];
  updateItemStatus(sid);
  if(sid===CUR) refreshChatInput();
}
function updateItemStatus(sid){
  var items=document.getElementById("list").querySelectorAll(".item");
  for(var i=0;i<items.length;i++){
    if(items[i].dataset.sid!==sid) continue;
    var meta=items[i].querySelector(".meta"); if(!meta) break;
    var old=meta.querySelector(".st"); if(old) old.remove();
    var st=STATUS[sid];
    if(st){ var sp=document.createElement("span"); sp.className="st "+st; sp.textContent=statusText(st); meta.appendChild(sp); }
    break;
  }
}

function addMsg(sid,cls,who){
  var w=paneWrap(sid);
  var ph=w.querySelector(".empty"); if(ph) ph.remove();   // 清掉「新对话…」占位
  var el=document.createElement("div");
  el.className="msg "+cls;
  var rcls=(cls.indexOf("user")>=0)?"user":"asst";
  el.innerHTML='<div class="who"><span class="role '+rcls+'">'+who+'</span>'+
    '<span>'+fmtTime(new Date().toISOString())+'</span></div>';
  w.appendChild(el);
  return el;
}
function addBubble(el){var b=document.createElement("div"); b.className="bubble"; el.appendChild(b); return b;}

function chatTurn(text, opts){
  opts=opts||{};
  // 把发起这一轮的会话 sid/cwd 绑死在本轮里；即便中途切到别的会话，
  // 流式输出/批准/代执行/续聊也仍发往正确的会话，不会串台。
  var sid=opts.sid||CUR, cwd=(opts.cwd!=null?opts.cwd:((CUROBJ&&CUROBJ.cwd)||""));
  if(!sid) return;
  if(BUSY[sid]) return;                 // 同一会话不并发（后端也锁）；别的会话不受影响
  var pane=getPane(sid)||makePane(sid);
  var ptoc=pane._toc||(pane._toc=[]);
  // 仅本轮（新对话的第一条）用 newchat=true 创建会话；发出后即清标志，后续走 resume
  var isNew=NEWCHAT; NEWCHAT=false;
  function scroll(){ scrollConvBottom(sid); }
  if(!opts.silentUser){
    // displayText：用户气泡只显示这段（如分支对话里你的那句问题），但实际发给模型的仍是
    // 完整 text（含组装的背景重点）。没传 displayText 时，气泡=发送内容，一如既往。
    var shown=(opts.displayText!=null?opts.displayText:text);
    var um=addMsg(sid,"user","你"); addBubble(um).innerHTML=md(shown);
    // 实时加进「我的提问」目录（silentUser 的批准回执不算提问，不加）
    var uid="live"+(LIVEID++); um.id=uid;
    ptoc.push({id:uid, text:shown});
    if(sid===CUR) renderToc(ptoc);
  }
  var am=addMsg(sid,"asst live","Claude");
  var bub=addBubble(am); bub.innerHTML='<span class="chip">思考中…</span>';
  scroll();
  var acc="", sawText=false;
  BUSY[sid]=true; setStatus(sid,"running");
  function paint(t){ acc+=t; sawText=true; bub.innerHTML=md(acc); scroll(); }
  // 一轮里所有工具调用收成一行「🔧 工具调用 ×N」，默认收起、点开才看详情
  var TL={n:0, box:null, sum:null, body:null};
  function addTool(name, input){
    if(!TL.box){
      TL.box=document.createElement("details"); TL.box.className="fold toolmini";
      TL.box.innerHTML='<summary></summary><div class="body"></div>';
      am.appendChild(TL.box);
      TL.sum=TL.box.querySelector("summary"); TL.body=TL.box.querySelector(".body");
    }
    TL.n++; TL.sum.textContent="工具调用 ×"+TL.n;
    var hint=""; try{
      if(input&&input.command) hint=input.command;
      else if(input&&input.file_path) hint=input.file_path;
      else if(input&&input.pattern) hint=input.pattern;
    }catch(e){}
    var row=document.createElement("div"); row.className="trow";
    row.innerHTML='调用 <span class="toolname">'+esc(name)+'</span>'+(hint?' <span class="th">'+esc(String(hint).slice(0,160))+'</span>':'');
    TL.body.appendChild(row); scroll();
  }
  var finished=false;
  function finish(){
    if(finished) return; finished=true;        // 防止 result+done 重复收尾
    am.classList.remove("live");
    var stopped=!!STOPREQ[sid]; delete STOPREQ[sid]; delete ABORT[sid];
    var hasApproval=am.querySelector(".approval");
    var hasAsk=am.querySelector(".askcard");
    var pending=(hasApproval||hasAsk) && !stopped;   // 手动停止时不再当作「等你处理」
    if(!sawText && !pending && !am.querySelector(".fold"))
      bub.innerHTML='<span class="chip">'+(stopped?'（已停止，本轮无输出）':'（本轮没有文字回复）')+'</span>';
    else if(!sawText) bub.remove();
    // 明确告诉用户这一轮结束了：完成 / 已手动停止 / 停下等你处理（批准命令 · 回答问题）
    var dm=document.createElement("div"); dm.className="donemark";
    if(stopped){ dm.classList.add("waiting"); dm.textContent="⏹ 已手动停止本轮"; }
    else if(pending){ dm.classList.add("waiting");
      dm.textContent=hasAsk?"⏳ 已暂停 · 等待你回答上面的问题":"⏳ 已暂停 · 等待你批准上面的操作"; }
    else { dm.textContent="✓ 本轮完成"; }
    am.appendChild(dm);
    BUSY[sid]=false; setStatus(sid, pending?"waiting":"done");
    if(!stopped) pcNotify(pending?"waiting":"done", sid);   // 电脑桌面提醒（手动停止不提醒）
    // 新对话首轮发出后，会话文件已落盘 -> 启用「在终端中继续对话」并指向本会话。
    // （否则 newChat 把按钮置灰、又没经过 open() 重新点亮，denial 卡片让你去点它却点不动。）
    armResume(sid);
    if(am._gate && pending) am._gate.arm();   // 流已结束：武装本轮闸门（手动停止则不继续）
    if(sid===CUR) document.getElementById("chatin").focus();
    refreshSessions();   // 本轮结束即刷列表：新对话首发后的新会话立刻入列、老会话条数/时间也更新
    scroll();
  }
  var effort=effortFor(sid);   // 思考强度：按本轮会话独立记录的值发后端 -> --effort（默认高）
  var model=modelFor(sid);     // 模型：按本轮会话独立记录的值发后端 -> --model（默认=终端默认）
  var ac=(typeof AbortController!=="undefined")?new AbortController():null;
  if(ac) ABORT[sid]=ac;        // 存起来给「停止」按钮用
  fetch("/api/chat",{method:"POST",headers:{"Content-Type":"application/json"},
    signal:(ac?ac.signal:undefined),
    body:JSON.stringify({sid:sid,text:text,cwd:cwd,newchat:isNew,effort:effort,model:model,
      notify_phone:notifyPhoneOn()})}).then(function(r){
    if(!r.ok||!r.body) throw new Error("HTTP "+r.status);
    var rd=r.body.getReader(), dec=new TextDecoder(), buf="";
    (function pump(){
      rd.read().then(function(res){
        if(res.done){ finish(); return; }
        buf+=dec.decode(res.value,{stream:true});
        var parts=buf.split("\n"); buf=parts.pop();
        parts.forEach(function(ln){
          ln=ln.trim(); if(!ln) return;
          var ev; try{ev=JSON.parse(ln);}catch(e){return;}
          if(ev.ev==="text") paint(ev.text);
          else if(ev.ev==="thinking"){ addThink(am, ev.text); scroll(); }
          else if(ev.ev==="tool_use") addTool(ev.name, ev.input);
          else if(ev.ev==="ask") renderAsk(ev.questions, am, sid, cwd);
          else if(ev.ev==="error") paint("\n\n⚠️ "+ev.text);
          else if(ev.ev==="result") handleDenials(ev.denials, am, sid, cwd);
        });
        pump();
      }).catch(function(e){
        // 用户主动停止（abort）不算报错；其它情况才提示连接中断
        if(!STOPREQ[sid]) paint("\n\n⚠️ 连接中断："+String(e));
        finish();
      });
    })();
  }).catch(function(e){
    if(STOPREQ[sid]){ finish(); return; }   // 停止导致的 fetch 中断，正常收尾
    bub.innerHTML='<span class="chip">出错：'+esc(String(e.message||e))+'</span>';
    delete ABORT[sid];
    BUSY[sid]=false; setStatus(sid,"done");
  });
}

// 停止某会话正在跑的一轮：先告诉后端杀掉 claude 子进程，再中断前端读取。
function stopTurn(sid){
  if(!sid || !BUSY[sid]) return;
  STOPREQ[sid]=true;
  fetch("/api/stop",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({sid:sid})}).catch(function(){});
  try{ if(ABORT[sid]) ABORT[sid].abort(); }catch(e){}
}

function addThink(am, t){
  var d=document.createElement("details"); d.className="fold think";
  d.innerHTML='<summary>💭 思考过程</summary><div class="body">'+esc(t)+'</div>';
  am.appendChild(d);
}
// 一轮的「待你处理」闸门：把批准卡 + 问答卡都登记到同一个 am._gate 上。
// 要等①流结束(arm) 且 ②所有项都处理完，才用一条消息汇总回喂模型继续——
// 这样「同时要批准命令 + 回答问题」时，必须两个都做完才会继续，不会谁先完成谁就跑。
function gateOf(am, sid, cwd){
  if(am._gate) return am._gate;
  var g={total:0, done:0, fb:[], notes:[], armed:false};
  g.add=function(){ g.total++; };
  g.sub=function(t){ g.done++; if(t) g.fb.push(t); g.tick(); };     // 实质反馈（已执行/已回答）→ 需要继续
  g.note=function(t){ g.done++; if(t) g.notes.push(t); g.tick(); }; // 仅备注（跳过）→ 不单独触发继续
  g.arm=function(){ g.armed=true; g.tick(); };
  g.tick=function(){
    if(!g.armed) return;                 // 流还没结束，可能还有卡片要来，先不动
    var dm=am.querySelector(".donemark");
    if(g.done<g.total){
      if(dm){ dm.textContent="⏳ 还有 "+(g.total-g.done)+" 项待你处理…"; dm.classList.add("waiting"); }
      return;
    }
    if(!g.fb.length){                    // 全是跳过、没有任何需要继续的实质内容
      if(dm){ dm.textContent="✓ 本轮完成（已跳过，未继续）"; dm.classList.remove("waiting"); }
      setStatus(sid,"done");
      // 兜底：跳过/忽略后本轮就此结束，确保「在终端中继续对话」可点
      //（防 finish 那次点亮被边角情况漏掉，留个灰按钮让人没法去终端接着聊）
      armResume(sid);
      return;
    }
    if(dm) dm.textContent="▶ 全部处理完，继续中…";
    chatTurn("（系统）"+g.fb.concat(g.notes).join("\n\n")+"\n\n请据此继续。",
             {silentUser:true, sid:sid, cwd:cwd});
  };
  am._gate=g;
  return g;
}
// 问答工具：把结构化问题渲染成可点选项卡片，用户选完一次性把答案回喂给模型
function renderAsk(questions, am, sid, cwd){
  // 防线：questions 偶尔会是字符串化的 JSON；就地解析，非数组直接安全跳过（别把整条流搞崩）
  if(typeof questions==="string"){ try{ questions=JSON.parse(questions); }catch(e){ questions=[]; } }
  if(!Array.isArray(questions)||!questions.length) return;
  var g=gateOf(am, sid, cwd); g.add();   // 登记到本轮闸门：这张问答卡也得答完才算处理完
  var wrap=document.createElement("div"); wrap.className="askcard";
  var state=[];
  questions.forEach(function(q, qi){
    var st={multi:!!q.multiSelect, chosen:[], other:null}; state[qi]=st;
    var qd=document.createElement("div"); qd.className="askq";
    qd.innerHTML='<div class="askhd">'+((q.header||"").trim()?'<span class="askchip">'+esc(q.header.trim())+'</span>':'')+
      '<span class="askqt">'+esc((q.question||"").trim())+'</span>'+
      (q.multiSelect?' <span class="askmulti">(可多选)</span>':'')+'</div>';
    var opts=document.createElement("div"); opts.className="askopts";
    var otherIn=document.createElement("textarea"); otherIn.className="askother"; otherIn.rows=1;
    otherIn.placeholder="自己写…"; otherIn.style.display="none";
    function clearSel(){ Array.prototype.forEach.call(opts.querySelectorAll(".askopt"), function(x){x.classList.remove("sel");}); }
    (q.options||[]).forEach(function(o, oi){
      var b=document.createElement("button"); b.type="button"; b.className="askopt";
      b.innerHTML='<span class="aol">'+esc((o.label||"").trim())+'</span>'+
        ((o.description||"").trim()?'<span class="aod">'+esc(o.description.trim())+'</span>':'');
      b.onclick=function(){
        if(st.multi){
          var k=st.chosen.indexOf(oi);
          if(k>=0){ st.chosen.splice(k,1); b.classList.remove("sel"); }
          else { st.chosen.push(oi); b.classList.add("sel"); }
        } else {
          st.chosen=[oi]; clearSel(); b.classList.add("sel");
          st.other=null; otherIn.value=""; otherIn.style.display="none";
        }
      };
      opts.appendChild(b);
    });
    var otherBtn=document.createElement("button"); otherBtn.type="button"; otherBtn.className="askopt other";
    otherBtn.textContent="✎ 其它…";
    otherBtn.onclick=function(){
      if(!st.multi){ clearSel(); st.chosen=[]; }
      otherBtn.classList.add("sel"); otherIn.style.display="block"; otherIn.focus();
    };
    otherIn.addEventListener("input",function(){
      st.other=otherIn.value.trim()||null;
      otherIn.style.height="auto"; otherIn.style.height=Math.min(120,otherIn.scrollHeight)+"px";
    });
    opts.appendChild(otherBtn);
    qd.appendChild(opts); qd.appendChild(otherIn);
    wrap.appendChild(qd);
  });
  var submit=document.createElement("button"); submit.type="button"; submit.className="asksubmit"; submit.textContent="提交回答 ▸";
  var submitted=false;
  submit.onclick=function(){
    if(submitted) return;
    var lines=[], missing=false;
    questions.forEach(function(q, qi){
      var st=state[qi];
      var picks=st.chosen.map(function(oi){ return ((q.options||[])[oi].label||"").trim(); });
      if(st.other) picks.push(st.other);
      if(!picks.length) missing=true;
      lines.push("问："+(q.question||"").trim()+"\n答："+(picks.length?picks.join("、"):"（未回答）"));
    });
    if(missing && !confirm("还有问题没选，确定就这样提交吗？")) return;
    submitted=true;
    Array.prototype.forEach.call(wrap.querySelectorAll("button,textarea"), function(b){ b.disabled=true; });
    submit.textContent="✓ 已提交";
    g.sub("用户对你的提问回答如下：\n\n"+lines.join("\n\n"));   // 交给闸门，等其它项也完成才继续
  };
  wrap.appendChild(submit);
  am.appendChild(wrap); scrollConvBottom(sid);
}
function handleDenials(denials, am, sid, cwd){
  if(!denials||!denials.length) return;
  // 每条待批准命令登记到本轮闸门；批准/跳过都算「处理完一项」。批准执行的结果是实质反馈、
  // 跳过只算备注。要等本轮所有项（含可能同时存在的问答卡）都完成，闸门才汇总回喂继续。
  var g=gateOf(am, sid, cwd);
  denials.forEach(function(d){
    g.add();
    var inp=d.tool_input||{};
    var cmd=inp.command||inp.cmd||"";
    if(!cmd){
      // 不是 shell 命令的工具（如 Workflow/多代理编排）：阅读器代跑不了，别给「批准执行」误导，
      // 直接说明并让用户去终端跑。计入闸门（算备注，不触发继续）。
      var tn=d.tool_name||"未知工具";
      var nc=document.createElement("div"); nc.className="approval";
      nc.innerHTML='<div class="aphd">🛑 Claude 想用「'+esc(tn)+'」工具，但阅读器里执行不了'+
        '（它不是 shell 命令）。需要的话点右上角「在终端中继续对话」开终端来跑。</div>'+
        '<div class="btns"><button class="no">知道了</button></div>';
      am.appendChild(nc); scrollConvBottom(sid);
      var nb=nc.querySelector(".no"), ncd=false;
      nb.onclick=function(){ if(ncd)return; ncd=true; nb.outerHTML='<span class="chip">已忽略</span>';
        g.note("【工具 "+tn+" 在阅读器里无法执行，已忽略】"); };
      return;
    }
    // 后端判定 auto=true：删除目标都在工作区内、未触及保护区与系统目录 -> 自动放行，
    // 不弹批准按钮，直接代执行（复用同一条 /api/run 链路），界面只留一条「已自动放行」记录。
    if(d.auto && cmd){
      var oneLineA=cmd.replace(/\s*\n\s*/g," ⏎ ").trim();
      var descA=(inp.description||"").trim();
      var labelA=descA || (oneLineA.length>72?oneLineA.slice(0,72)+"…":oneLineA);
      var ac=document.createElement("div"); ac.className="approval";
      ac.innerHTML='<div class="aphd" title="'+esc(oneLineA)+'">🟢 已自动放行（工作区内）：<span class="apdesc">'+esc(labelA)+'</span></div>'+
        '<div class="btns"><span class="chip">执行中…</span></div>';
      am.appendChild(ac); scrollConvBottom(sid);
      var abtns=ac.querySelector(".btns");
      fetch("/api/run",{method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({sid:sid,cwd:cwd,command:cmd})})
      .then(function(r){return r.json();}).then(function(res){
        abtns.innerHTML='<span class="chip">'+(res.ok?"✓ 已自动执行":"✗ 执行失败")+'</span>';
        scrollConvBottom(sid);
        g.sub("已自动放行并执行（删除目标在工作区内）：\n```\n"+cmd+"\n```\n执行"+(res.ok?"成功":"失败")+
              "（exit "+res.code+"），输出如下：\n```\n"+(res.output||"(无输出)")+"\n```");
      }).catch(function(e){
        abtns.innerHTML='<span class="chip">请求失败：'+esc(String(e))+'</span>';
        g.sub("自动执行请求失败：\n```\n"+cmd+"\n```\n"+String(e));
      });
      return;
    }
    // 卡片用大白话说明要做什么（取命令自带的 description）；原始命令放 title 悬停可见
    var oneLine=cmd.replace(/\s*\n\s*/g," ⏎ ").trim();
    var desc=(inp.description||"").trim();
    var label=desc || (oneLine.length>72?oneLine.slice(0,72)+"…":oneLine);
    var card=document.createElement("div"); card.className="approval";
    card.innerHTML='<div class="aphd" title="'+esc(oneLine)+'">⚠️ 待批准：<span class="apdesc">'+esc(label)+'</span></div>'+
      '<div class="btns"><button class="ok">✅ 批准</button><button class="no">✗ 跳过</button></div>';
    am.appendChild(card); scrollConvBottom(sid);
    var cardDone=false, btns=card.querySelector(".btns");
    var tok=d.token||"";   // 整轮所有待批准卡共用同一个 token（合并批准）
    var myResolver=null;
    function clearWatch(){
      if(tok && REMOTE_WATCH[tok] && myResolver){
        var a=REMOTE_WATCH[tok].fns, i=a.indexOf(myResolver); if(i>=0) a.splice(i,1);
      }
    }
    // 远程批准同步：这条命令若被微信「yes 编号」远程批准掉，poller 会调到这里——把卡片标成
    // 「已在微信批准」并按 note 收尾（不再本地执行，服务端已代跑+续跑，避免重复执行/重复续跑）。
    if(tok){
      myResolver=function(){
        if(cardDone)return; cardDone=true;
        btns.innerHTML='<span class="chip">🟢 已在微信批准并执行</span>'; scrollConvBottom(sid);
        g.note("【这条已在微信远程批准并执行（服务端已代跑并续跑）】\n```\n"+cmd+"\n```");
      };
      if(!REMOTE_WATCH[tok]) REMOTE_WATCH[tok]={sid:sid, fns:[]};
      REMOTE_WATCH[tok].fns.push(myResolver);
    }
    card.querySelector(".no").onclick=function(){
      if(cardDone)return; cardDone=true; clearWatch(); btns.innerHTML='<span class="chip">已跳过，未执行</span>';
      g.note("【你跳过了，未执行】\n```\n"+cmd+"\n```");
    };
    card.querySelector(".ok").onclick=function(){
      if(cardDone)return; cardDone=true; clearWatch(); btns.innerHTML='<span class="chip">执行中…</span>';
      fetch("/api/run",{method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({sid:sid,cwd:cwd,command:cmd})})
      .then(function(r){return r.json();}).then(function(res){
        // 界面只留一个小标记，不展示执行输出（省空间）；完整输出仍随回喂给模型看
        btns.innerHTML='<span class="chip">'+(res.ok?"✓ 已执行":"✗ 执行失败")+'</span>';
        scrollConvBottom(sid);
        g.sub("已批准并执行：\n```\n"+cmd+"\n```\n执行"+(res.ok?"成功":"失败")+
              "（exit "+res.code+"），输出如下：\n```\n"+(res.output||"(无输出)")+"\n```");
      }).catch(function(e){
        btns.innerHTML='<span class="chip">请求失败：'+esc(String(e))+'</span>';
        g.sub("命令执行请求失败：\n```\n"+cmd+"\n```\n"+String(e));
      });
    };
  });
}

(function(){
  var ta=document.getElementById("chatin");
  function send(){
    var v=ta.value.trim(); if(!v||BUSY[CUR]) return;   // 只挡当前会话在跑；别的会话能照发
    ta.value=""; ta.style.height="44px"; chatTurn(v,{});
  }
  document.getElementById("chatsend").onclick=send;
  document.getElementById("chatstop").onclick=function(){ stopTurn(CUR); };
  ta.addEventListener("keydown",function(e){
    if(e.key==="Enter" && !e.shiftKey){ e.preventDefault(); send(); }
  });
  function autoGrow(){ ta.style.height="44px"; ta.style.height=Math.min(170, ta.scrollHeight)+"px"; }
  ta.addEventListener("input",autoGrow);
  // 粘贴文件/文件夹：浏览器拿不到本地真实路径，转交后端读剪贴板(CF_HDROP)，把绝对路径插进来，
  // 复刻终端「复制文件→粘贴出地址」。只在剪贴板没有文本时才接管（有文本就正常粘贴）。
  ta.addEventListener("paste",function(e){
    var cd=e.clipboardData; if(!cd) return;
    var txt=""; try{ txt=cd.getData("text/plain")||""; }catch(_){}
    if(txt) return;                       // 有文本：走默认粘贴
    e.preventDefault();
    fetch("/api/clipboard-files").then(function(r){return r.json();}).then(function(d){
      var ps=(d&&d.paths)||[];
      if(!ps.length) return;
      var ins=ps.map(function(p){ return /\s/.test(p)?('"'+p+'"'):p; }).join(" ");
      var s=ta.selectionStart, en=ta.selectionEnd, v=ta.value;
      ta.value=v.slice(0,s)+ins+v.slice(en);
      var pos=s+ins.length; ta.selectionStart=ta.selectionEnd=pos;
      autoGrow(); ta.focus();
    }).catch(function(){});
  });
})();
</script>
</body>
</html>"""


def _edge_exe():
    """找 Edge 可执行文件，找不到返回 None。"""
    cands = [
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%LocalAppData%\Microsoft\Edge\Application\msedge.exe"),
    ]
    for p in cands:
        if p and os.path.isfile(p):
            return p
    return None


def open_browser_async(url):
    """延迟 1 秒后自动打开浏览器；多重兜底，任一成功即返回。
    浏览器选择来自 config.json 的 browser："edge"(默认,独立应用窗口) / "default"(系统默认浏览器) / "none"(不自动打开)。"""
    import threading
    import time

    choice = (CONFIG.get("browser") or "edge").strip().lower()
    if choice == "none":
        return   # 用户选择不自动打开浏览器

    def _go():
        try:
            time.sleep(1.0)
        except Exception:
            pass
        openers = []
        edge = _edge_exe() if choice == "edge" else None
        if edge:
            # --app 模式：开一个独立的应用窗口（无地址栏/标签栏）。这种窗口允许网页自己
            # 调 window.close() 关掉——「关闭阅读器」按钮就能真的把这个页面关掉了。
            openers.append(lambda: subprocess.Popen(
                [edge, "--app=" + url, "--start-maximized"]))                # 指定 Edge·app 窗口·最大化全屏
            openers.append(lambda: subprocess.Popen([edge, url]))            # 退回普通标签
        openers += [
            lambda: os.startfile("microsoft-edge:" + url),                   # Edge 协议兜底
            lambda: os.startfile(url),                                       # 系统默认浏览器
            lambda: webbrowser.open(url),
            lambda: subprocess.Popen(["cmd", "/c", "start", "", url]),
        ]
        for fn in openers:
            try:
                fn()
                return
            except Exception:
                continue

    threading.Thread(target=_go, daemon=True).start()


def main():
    if not os.path.isdir(PROJECTS_DIR):
        print("找不到目录:", PROJECTS_DIR)
        sys.exit(1)
    url = "http://127.0.0.1:{}/".format(PORT)
    bar = "=" * 52
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as e:
        print(bar)
        print("  启动失败：端口 {} 可能已被占用。".format(PORT))
        print("  多半是阅读器已经在另一个窗口里跑着了。")
        print("  请直接在浏览器打开： " + url)
        print("  (错误详情: {})".format(e))
        print(bar)
        try:
            input("按回车键关闭本窗口…")
        except Exception:
            pass
        return
    print(bar)
    print("  ClaudeDeck Pro Max 已启动")
    print("  网址：  " + url)
    print("  浏览器应会自动打开；若没弹出，手动复制上面网址即可。")
    print("  这个窗口请保持开着 —— 关闭它 = 停止服务。")
    print(bar)
    open_browser_async(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出。")


if __name__ == "__main__":
    main()
