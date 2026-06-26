# -*- coding: utf-8 -*-
"""
Claude Reader 本地对话阅读器
- 纯 Python 标准库，零外部依赖，完全离线
- 浏览器里阅读全部历史会话，点「继续此对话」会弹出新终端接着聊
启动:  python claude_reader.py
"""
import json
import os
import sys
import glob
import subprocess
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, unquote

PORT = 8765
CLAUDE_DIR = os.path.join(os.path.expanduser("~"), ".claude")
PROJECTS_DIR = os.path.join(CLAUDE_DIR, "projects")
# Claude Code 按会话缓存的中文标题目录：title-cache/<sessionId>.json -> {"full":..,"short":..}
TITLE_CACHE_DIR = os.path.join(CLAUDE_DIR, "title-cache")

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


def scan_session(path):
    """读取一个 .jsonl，提取元信息（不解析全部正文，快）。"""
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
    return s


def list_sessions():
    sessions = []
    titles = load_titles()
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
            sessions.append(meta)
        except Exception:
            continue
    sessions.sort(key=lambda x: x["mtime"], reverse=True)
    return sessions


def parse_session(path):
    """完整解析一个会话为前端可渲染的消息列表。"""
    msgs = []
    for o in iter_lines(path):
        t = o.get("type")
        if t not in ("user", "assistant"):
            continue
        m = o.get("message") or {}
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        # isMeta=True 的 user 消息是技能/工作流/自动循环等注入的「运行时语句」，不是用户本人说的
        is_meta = bool(o.get("isMeta"))
        ts = o.get("timestamp", "")
        content = m.get("content")
        blocks = []
        if isinstance(content, str):
            if content.strip():
                blocks.append({"kind": "text", "text": content})
        elif isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text":
                    if b.get("text", "").strip():
                        blocks.append({"kind": "text", "text": b["text"]})
                elif bt == "thinking":
                    if b.get("thinking", "").strip():
                        blocks.append({"kind": "thinking", "text": b["thinking"]})
                elif bt == "tool_use":
                    blocks.append({
                        "kind": "tool_use",
                        "name": b.get("name", "tool"),
                        "input": b.get("input", {}),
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
                    blocks.append({"kind": "tool_result", "text": str(rc) if rc is not None else ""})
                elif bt == "image":
                    blocks.append({"kind": "text", "text": "[图片]"})
        if blocks:
            msgs.append({"role": role, "ts": ts, "blocks": blocks, "meta": is_meta})
    return msgs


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

    def do_GET(self):
        p = urlparse(self.path)
        route = p.path
        if route == "/" or route == "/index.html":
            self._send(200, HTML, "text/html; charset=utf-8")
        elif route == "/api/sessions":
            self._send(200, list_sessions())
        elif route.startswith("/api/session/"):
            sid = unquote(route[len("/api/session/"):])
            path = find_path(sid)
            if not path:
                self._send(404, {"error": "not found"})
            else:
                self._send(200, {"id": sid, "messages": parse_session(path)})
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
        else:
            self._send(404, {"error": "not found"})


HTML = r"""<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Claude Reader</title>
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
#conv{flex:1;overflow:auto;padding:24px 0}
.wrap{max-width:820px;margin:0 auto;padding:0 24px}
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
#nav{position:fixed;right:22px;bottom:22px;display:flex;flex-direction:column;gap:8px;z-index:50}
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
</style>
</head>
<body>
<div id="app">
  <div id="side">
    <header>
      <h1>📜 Claude Reader</h1>
      <input id="q" placeholder="搜索标题 / 内容预览…" autocomplete="off">
    </header>
    <div id="count">加载中…</div>
    <div id="list"></div>
  </div>
  <div id="main">
    <div id="bar">
      <div class="info"><div class="ti" id="bti">选择左侧一个会话开始阅读</div><div class="sub" id="bsub"></div></div>
      <button id="resume" disabled>▶ 继续此对话</button>
    </div>
    <div id="mainbody">
      <div id="toc">
        <div id="tochd">📑 我的提问 <span id="toccount"></span>
          <button id="tocClose" title="收起目录">×</button></div>
        <div id="toclist"><div class="tochint">选中一个会话后，这里会列出你在该会话里说过的每一句话，点一下就跳过去。</div></div>
      </div>
      <div id="conv"><div class="empty">← 从左边挑一个历史会话</div></div>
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
var SESS=[], CUR=null;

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
    var main=s.cn_title||s.en_title||s.title;
    var en=(s.cn_title && s.en_title && s.en_title!==s.cn_title)?s.en_title:"";
    el.innerHTML='<div class="t">'+esc(main)+'</div>'+
      (en?'<div class="ten">'+esc(en)+'</div>':'')+
      '<div class="meta"><span>'+fmtTime(s.ts_last)+'</span><span>'+s.count+' 条</span>'+
      (s.branch?'<span>⎇ '+esc(s.branch)+'</span>':'')+'</div>'+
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
    return '<details class="fold tool"><summary>🔧 调用工具 <span class="toolname">'+esc(b.name)+'</span></summary>'+
      '<div class="body"><pre><code>'+esc(inp)+'</code></pre></div></details>';
  }
  if(b.kind==="tool_result"){
    var txt=b.text||""; var big=txt.length>4000; var show=big?txt.slice(0,4000)+"\n…（已截断）":txt;
    return '<details class="fold tool"><summary>↳ 工具结果'+(big?" (较长)":"")+'</summary>'+
      '<div class="body"><pre><code>'+esc(show)+'</code></pre></div></details>';
  }
  return "";
}

function open(s){
  CUR=s.id; renderList(document.getElementById("q").value);
  var main=s.cn_title||s.en_title||s.title;
  var en=(s.cn_title && s.en_title && s.en_title!==s.cn_title)?s.en_title+"  ·  ":"";
  document.getElementById("bti").textContent=main;
  document.getElementById("bsub").textContent=en+s.project_label+"  ·  "+fmtTime(s.ts_first)+"  ·  "+s.count+" 条消息";
  var rb=document.getElementById("resume"); rb.disabled=false;
  rb.onclick=function(){doResume(s.id,rb);};
  var conv=document.getElementById("conv");
  conv.innerHTML='<div class="spin">加载中…</div>';
  fetch("/api/session/"+s.id).then(function(r){
    if(!r.ok) throw new Error("HTTP "+r.status);
    return r.json();
  }).then(function(d){
    if(!d.messages) throw new Error(d.error||"返回数据异常");
    var h='<div class="wrap">';
    if(!d.messages.length){h+='<div class="empty">这个会话没有可显示的消息</div>';}
    var toc=[];
    d.messages.forEach(function(m,gi){
      var isUser=m.role==="user";
      var isCmd=isUser && m.meta;            // 技能/工作流/自动循环等运行时注入，非用户本人
      var roleTxt=isCmd?"⚙ 命令/系统":(isUser?"你":"Claude");
      var cls=isCmd?"cmd":(isUser?"user":"asst");
      var id="m"+gi;
      h+='<div class="msg '+(isCmd?"cmd":m.role)+'" id="'+id+'"><div class="who"><span class="role '+cls+'">'+roleTxt+'</span><span>'+fmtTime(m.ts)+'</span></div>';
      m.blocks.forEach(function(b){
        try{ h+=blockHtml(b); }catch(e){ h+='<div class="bubble">[渲染出错: '+esc(String(e))+']</div>'; }
      });
      h+='</div>';
      if(isUser && !isCmd){            // 只有用户本人真说的话才进「我的提问」
        var ut=firstUserText(m);
        if(ut) toc.push({id:id, text:ut});
      }
    });
    h+='</div>';
    conv.innerHTML=h;
    conv.scrollTop=0;
    renderToc(toc);
  }).catch(function(e){
    conv.innerHTML='<div class="empty">加载失败：'+esc(String(e.message||e))+'<br><br>'+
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

function doDelete(s,btn){
  var name=s.cn_title||s.en_title||s.title;
  if(!confirm('确定删除这个对话吗？\n\n「'+name+'」\n\n会话文件会被送进【回收站】（可还原），\n中文标题缓存也一并清掉。')) return;
  btn.disabled=true; btn.textContent="…";
  fetch("/api/delete/"+encodeURIComponent(s.id),{method:"POST"}).then(function(r){return r.json();}).then(function(d){
    if(!d.ok){ btn.disabled=false; btn.textContent="🗑"; alert("删除失败: "+(d.error||"")); return; }
    var wasOpen=(CUR===s.id);
    SESS=SESS.filter(function(x){return x.id!==s.id;});
    if(wasOpen){
      CUR=null;
      document.getElementById("bti").textContent="选择左侧一个会话开始阅读";
      document.getElementById("bsub").textContent="";
      document.getElementById("conv").innerHTML='<div class="empty">已删除（文件在回收站里，可还原）。← 从左边挑一个历史会话</div>';
      document.getElementById("resume").disabled=true;
      renderToc([]);
    }
    renderList(document.getElementById("q").value);   // 重绘列表（按钮随旧节点一起移除）
  }).catch(function(e){ btn.disabled=false; btn.textContent="🗑"; alert("请求失败: "+e); });
}

// ---- 次级目录：本会话"我的提问"索引 ----
var TOC=[];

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

fetch("/api/sessions").then(function(r){return r.json();}).then(function(d){
  SESS=d; renderList("");
});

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
    """延迟 1 秒后用 Edge 打开；多重兜底，任一成功即返回。"""
    import threading
    import time

    def _go():
        try:
            time.sleep(1.0)
        except Exception:
            pass
        edge = _edge_exe()
        openers = []
        if edge:
            openers.append(lambda: subprocess.Popen([edge, url]))            # 指定 Edge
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
    print("  Claude Reader 已启动")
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
