#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MoleClis 面板 — 基于 Mole CLI (mo) 的本地可视化操作面板
单文件、零第三方依赖，仅监听 127.0.0.1。

用法:
    python3 mole_panel.py                # 启动并自动打开独立窗口
    python3 mole_panel.py --no-open      # 只启动服务，不打开浏览器
    python3 mole_panel.py --port 8899    # 指定端口

端口：
    优先级 --port > ~/Library/Application Support/MolePanel/settings.json > 8791。
    交互式启动时若端口被占用，会弹窗让用户自行选择端口；面板内「其他工具 → 面板端口」
    也可以随时切换，切换后自动重启到新端口。

桌面应用：
    浏览器打开首页时，若尚未安装，会自动把面板装成 macOS 应用
    （~/Applications/MoleClis.app，图标取 logo.svg），之后可从启动台直接打开。
"""

import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

APP_TITLE = "MoleClis 面板"
HOME = os.path.expanduser("~")
STATE_DIR = os.path.join(HOME, "Library", "Application Support", "MolePanel")
SESSION_FILE = os.path.join(STATE_DIR, "session.json")
SETTINGS_FILE = os.path.join(STATE_DIR, "settings.json")
DEFAULT_PORT = 8791
PORT_MIN = 1024
PORT_MAX = 65535
MAX_OUTPUT_LINES = 3000

# 桌面应用（.app）相关
APP_BUNDLE_NAME = "MoleClis.app"
APP_BUNDLE_ID = "com.evantop.moleclis"
APP_DIRS = [os.path.join(HOME, "Applications"), "/Applications"]
APP_STATE = {"state": "idle", "message": "", "path": "", "icon": False}
APP_LOCK = threading.Lock()

ANSI_RE = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")


# ---------------------------------------------------------------- mo 定位

def find_mo():
    cands = []
    found = shutil.which("mo")
    if found:
        cands.append(found)
    cands += [
        os.path.join(HOME, ".local/bin/mo"),
        "/usr/local/bin/mo",
        "/opt/homebrew/bin/mo",
    ]
    for c in cands:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


MO = find_mo()


def find_fan():
    """定位 fan CLI（@iyowei/fan-cli，macOS 风扇查看与手动控制）"""
    cands = []
    found = shutil.which("fan")
    if found:
        cands.append(found)
    cands += [
        os.path.join(HOME, ".local/bin/fan"),
        "/opt/homebrew/bin/fan",
        "/usr/local/bin/fan",
    ]
    for c in cands:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


FAN = find_fan()
FAN_SOCKET = "/Library/Application Support/iyowei-fan/fan.sock"


def fan_env():
    """fan 由私有 bun 运行时驱动，需保证 ~/.local/bin 等在 PATH 内"""
    env = os.environ.copy()
    env["NO_COLOR"] = "1"
    env["TERM"] = "dumb"
    dirs = []
    for d in [
        os.path.join(HOME, ".local/bin"),
        os.path.dirname(FAN) if FAN else "",
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]:
        if d and d not in dirs:
            dirs.append(d)
    path = env.get("PATH", "")
    for d in reversed(dirs):
        if d not in path.split(":"):
            path = d + ":" + path
    env["PATH"] = path
    return env


def child_env():
    env = os.environ.copy()
    env["NO_COLOR"] = "1"
    env["TERM"] = "dumb"
    env.pop("MO_DEBUG", None)
    # 保证 mo 所在目录在 PATH 里，mo 内部可能再调用自身
    mo_dir = os.path.dirname(MO) if MO else ""
    if mo_dir and mo_dir not in env.get("PATH", "").split(":"):
        env["PATH"] = mo_dir + ":" + env.get("PATH", "")
    return env


# ---------------------------------------------------------------- 命令白名单

def _safe_app_names(names, allow_list):
    """校验应用名合法且存在于 mo uninstall --list 结果中"""
    out = []
    for n in names:
        n = str(n).strip()
        if not n:
            continue
        if n not in allow_list:
            raise ValueError("未知应用：%s" % n)
        out.append(n)
    if not out:
        raise ValueError("未选择应用")
    if len(out) > 30:
        raise ValueError("单次最多卸载 30 个应用")
    return out


def _safe_path(path):
    if not path:
        return HOME
    path = str(path).strip()
    if not path.startswith("/"):
        raise ValueError("请填写绝对路径")
    path = os.path.normpath(path)
    if not os.path.exists(path):
        raise ValueError("路径不存在：%s" % path)
    return path


def build_command(action, payload, apps_cache):
    """把前端动作翻译成受控 argv，返回 (argv, 是否删除类)"""
    payload = payload or {}

    if action == "clean.preview":
        return [MO, "clean", "--dry-run"], False
    if action == "clean.run":
        return [MO, "clean"], True
    if action == "optimize.preview":
        return [MO, "optimize", "--dry-run"], False
    if action == "optimize.run":
        return [MO, "optimize"], True
    if action == "purge.preview":
        return [MO, "purge", "--dry-run"], False
    if action == "installer.preview":
        return [MO, "installer", "--dry-run"], False
    if action == "slim.preview":
        return [MO, "slim", "--dry-run"], False

    if action == "uninstall.preview":
        names = _safe_app_names(payload.get("apps"), apps_cache)
        return [MO, "uninstall", "--dry-run"] + names, False
    if action == "uninstall.run":
        names = _safe_app_names(payload.get("apps"), apps_cache)
        argv = [MO, "uninstall"]
        if payload.get("with_data"):
            argv.append("--with-data")
        else:
            argv.append("--keep-data")
        if payload.get("permanent"):
            argv.append("--permanent")
        return argv + names, True

    if action == "mole.update":
        return [MO, "update"], False
    if action == "mole.update-nightly":
        return [MO, "update", "--nightly"], False

    raise ValueError("不支持的动作：%s" % action)


DELETE_ACTIONS = {"clean.run", "optimize.run", "uninstall.run"}

# 这些操作只允许跳回终端交互执行（CLI 未暴露非交互的按条选择）
TERMINAL_ACTIONS = {
    "purge": "mo purge",
    "installer": "mo installer",
    "slim": "mo slim",
    "clean-whitelist": "mo clean --whitelist",
    "optimize-whitelist": "mo optimize --whitelist",
    "uninstall": "mo uninstall",
    "main": "mo",
}


# ---------------------------------------------------------------- 任务管理

CONFIRM_RE = re.compile(r"enter confirm|press enter|enter continue|enter to confirm", re.I)
PASSWORD_RE = re.compile(r"[Pp]assword:|[Pp]assword for ", re.I)


class Job(object):
    """在非交互管道里运行 mo。Mole 对非终端环境有内建保护：预览只读输出、危险动作拒绝执行。"""

    def __init__(self, argv, label, mode="preview"):
        self.id = uuid.uuid4().hex[:12]
        self.argv = argv
        self.label = label
        self.mode = mode            # run = 用户已确认，可回车推进；preview = 遇到确认按 ESC 收尾
        self.lines = []
        self.status = "running"     # running / done / failed / killed
        self.rc = None
        self.started = time.time()
        self.ended = None
        self.proc = None
        self.note = ""
        self.lock = threading.Lock()

    def append(self, line):
        line = ANSI_RE.sub("", line).rstrip()
        with self.lock:
            if not line:
                if not self.lines or self.lines[-1] == "":
                    return
            elif self.lines and self.lines[-1] == line:
                return
            self.lines.append(line)
            if len(self.lines) > MAX_OUTPUT_LINES:
                del self.lines[: len(self.lines) - MAX_OUTPUT_LINES]

    def snapshot(self, offset=0):
        with self.lock:
            return {
                "id": self.id,
                "label": self.label,
                "status": self.status,
                "rc": self.rc,
                "note": self.note,
                "lines": self.lines[offset:],
                "total": len(self.lines),
                "elapsed": round((self.ended or time.time()) - self.started, 1),
            }

    def run(self):
        return self._run_pipe()

    def _run_pipe(self):
        try:
            self.proc = subprocess.Popen(
                self.argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env=child_env(),
                cwd=HOME,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
        except Exception as exc:  # noqa: BLE001
            self.append("[启动失败] %s" % exc)
            self.status = "failed"
            self.rc = -1
            self.ended = time.time()
            return

        try:
            for raw in iter(self.proc.stdout.readline, ""):
                line = ANSI_RE.sub("", raw.rstrip("\n"))
                if PASSWORD_RE.search(line):
                    self.note = "需要管理员密码，请到终端执行"
                elif "interactive terminal" in line:
                    self.note = "Mole 要求交互终端，请到终端执行"
                self.append(line)
        finally:
            try:
                self.proc.stdout.close()
            except Exception:
                pass
            rc = self.proc.wait()
            with self.lock:
                self.rc = rc
                if self.status != "killed":
                    self.status = "done" if rc == 0 else "failed"
                self.ended = time.time()

    def kill(self):
        if not self.proc or self.proc.poll() is not None:
            return False
        try:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
        except Exception:
            try:
                self.proc.terminate()
            except Exception:
                return False
        self.status = "killed"
        self.append("[已中止] 用户手动停止")
        return True


JOBS = {}
JOBS_LOCK = threading.Lock()


def start_job(argv, label, mode="preview"):
    job = Job(argv, label, mode)
    with JOBS_LOCK:
        JOBS[job.id] = job
    t = threading.Thread(target=job.run, daemon=True)
    t.start()
    return job


# ---------------------------------------------------------------- 只读数据缓存

CACHE = {"status": (0, None), "apps": (0, None), "history": (0, None), "meta": (0, None)}
CACHE_LOCK = threading.Lock()


def run_json(argv, timeout=120):
    out = subprocess.run(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        env=child_env(),
        cwd=HOME,
        timeout=timeout,
    )
    text = ANSI_RE.sub("", out.stdout.decode("utf-8", "replace")).strip()
    if not text:
        err = out.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(err or "命令无输出（退出码 %d）" % out.returncode)
    return json.loads(text)


# ---------------------------------------------------------------- fan CLI 集成
# fan 由 @iyowei/fan-cli 提供：只读查询免 sudo；写转速/装守护首次需 root，
# 非 TTY 下会返回 PERMISSION_DENIED（sudo 读不到密码），此时改为在终端执行。

FAN_LANGS = ("system", "en", "zh")
FAN_SPEED_RE = re.compile(r"^(?:\d{1,3}%|\d{1,5})$")
FAN_INDEX_RE = re.compile(r"^\d{1,2}$")
FAN_TERM_ONLY = {"persist-install", "persist-uninstall", "uninstall-run"}


def _fan_speed(value):
    value = str(value if value is not None else "").strip()
    if not FAN_SPEED_RE.match(value):
        raise ValueError("转速需为 RPM 数字（如 3000）或百分比（如 60%）")
    if value.endswith("%"):
        if not 0 <= int(value[:-1]) <= 100:
            raise ValueError("百分比需在 0–100 之间")
    elif not 200 <= int(value) <= 12000:
        raise ValueError("RPM 需在 200–12000 之间")
    return value


def _fan_index(value):
    if value in (None, "", "all"):
        return None
    value = str(value).strip()
    if not FAN_INDEX_RE.match(value):
        raise ValueError("风扇编号非法")
    return value


def build_fan_command(action, payload):
    """把前端风扇动作翻译成受控 argv（不含 fan 本体），返回 (argv, 是否只能走终端)"""
    payload = payload or {}
    idx = _fan_index(payload.get("fan"))
    fan_opt = ["--fan", idx] if idx is not None else []
    fixed = ["--fixed"] if payload.get("fixed") else []
    once = ["--once"] if payload.get("once") else []

    if action == "status":
        return (["status"] + fan_opt + ["--json"], False)
    if action == "set":
        return (["set"] + fan_opt + [_fan_speed(payload.get("speed"))] + fixed + once + ["--json"], False)
    if action == "min":
        return (["min"] + fan_opt + fixed + once + ["--json"], False)
    if action == "max":
        return (["max"] + fan_opt + once + ["--json"], False)
    if action == "auto":
        return (["auto"] + fan_opt + once + ["--json"], False)
    if action == "apply":
        return (["apply", "--json"], False)
    if action == "persist-status":
        return (["persist", "status", "--json"], False)
    if action == "persist-sync":
        return (["persist", "sync", "--json"], False)
    if action == "persist-install":
        return (["persist", "install", "--json"], True)
    if action == "persist-uninstall":
        return (["persist", "uninstall", "--json"], True)
    if action == "lang-get":
        return (["lang", "--json"], False)
    if action == "lang-set":
        lang = str(payload.get("lang") or "").strip()
        if lang not in FAN_LANGS:
            raise ValueError("语言仅支持 system / en / zh")
        return (["lang", lang, "--json"], False)
    if action == "update-check":
        return (["update", "--check", "--json"], False)
    if action == "update":
        return (["update", "--json"], False)
    if action == "uninstall-preview":
        return (["uninstall", "--dry-run", "--json"], False)
    if action == "uninstall-run":
        return (["uninstall", "--yes"], True)
    raise ValueError("不支持的风扇动作：%s" % action)


def fan_cmd(argv):
    return " ".join(shlex.quote(x) for x in [FAN or "fan"] + list(argv))


def fan_exec(argv, timeout=60):
    if not FAN:
        raise RuntimeError("未安装 fan CLI")
    started = time.time()
    try:
        proc = subprocess.run(
            [FAN] + list(argv),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            env=fan_env(),
            timeout=timeout,
            text=True,
        )
        out = ANSI_RE.sub("", proc.stdout or "").strip()
        err = ANSI_RE.sub("", proc.stderr or "").strip()
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        return {
            "ok": False, "rc": None, "data": None, "stdout": "", "stderr": "命令超时（%ss）" % timeout,
            "need_terminal": False, "cmd": fan_cmd(argv), "elapsed": round(time.time() - started, 1),
        }
    data = None
    for line in reversed([out] + out.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                data = json.loads(line)
                break
            except ValueError:
                continue
    code = ""
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        code = str(data["error"].get("code") or "")
    need_term = code in ("PERMISSION_DENIED",) or bool(PASSWORD_RE.search(err)) \
        or "terminal is required" in err or "a password is required" in err
    ok = rc == 0 and not (isinstance(data, dict) and data.get("ok") is False)
    return {
        "ok": ok, "rc": rc, "data": data, "stdout": out[-8000:], "stderr": err[-4000:],
        "need_terminal": need_term, "cmd": fan_cmd(argv), "elapsed": round(time.time() - started, 1),
    }


def get_fan_status():
    if not FAN:
        return {"installed": False}
    r = fan_exec(["status", "--json"], timeout=20)
    return {
        "installed": True, "ok": r["ok"], "status": r["data"], "stderr": r["stderr"],
        "need_terminal": r["need_terminal"], "cmd": r["cmd"], "elapsed": r["elapsed"],
    }


def get_fan_info():
    if not FAN:
        return {"installed": False, "path": None, "version": "", "persist": None, "lang": None}
    ver = ""
    try:
        vp = subprocess.run(
            [FAN, "--version"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=fan_env(), timeout=15, text=True,
        )
        ver = ANSI_RE.sub("", vp.stdout or "").strip().splitlines()[0] if vp.stdout.strip() else ""
    except Exception:  # noqa: BLE001
        ver = ""
    persist = fan_exec(["persist", "status", "--json"], timeout=25)
    lang = fan_exec(["lang", "--json"], timeout=20)
    return {
        "installed": True,
        "path": FAN,
        "version": ver,
        "persist": persist.get("data"),
        "persist_err": persist.get("stderr"),
        "lang": lang.get("data"),
        "lang_err": lang.get("stderr"),
        "socket_path": FAN_SOCKET,
        "socket_ready": os.path.exists(FAN_SOCKET),
    }


def get_status(force=False):
    now = time.time()
    with CACHE_LOCK:
        ts, val = CACHE["status"]
        if val and not force and now - ts < 2.5:
            return val
    val = run_json([MO, "status", "--json"], timeout=30)
    with CACHE_LOCK:
        CACHE["status"] = (time.time(), val)
    return val


def get_apps(force=False):
    now = time.time()
    with CACHE_LOCK:
        ts, val = CACHE["apps"]
        if val is not None and not force and now - ts < 300:
            return val, ts
    val = run_json([MO, "uninstall", "--list"], timeout=180)
    ts = time.time()
    with CACHE_LOCK:
        CACHE["apps"] = (ts, val)
    return val, ts


def get_history():
    return run_json([MO, "history", "--json"], timeout=60)


def get_meta(force=False):
    now = time.time()
    with CACHE_LOCK:
        ts, val = CACHE["meta"]
        if val and now - ts < 60 and not force:
            return val
    ver = subprocess.run(
        [MO, "--version"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        env=child_env(),
        timeout=30,
    )
    raw = ANSI_RE.sub("", ver.stdout.decode("utf-8", "replace"))
    m = re.search(r"Mole version\s+([\d.]+)", raw)
    val = {
        "mo": MO,
        "version": m.group(1) if m else "unknown",
        "host": os.uname().nodename,
        "user": os.environ.get("USER", ""),
        "home": HOME,
    }
    with CACHE_LOCK:
        CACHE["meta"] = (time.time(), val)
    return val


def warm_cache():
    def _work():
        try:
            get_status()
        except Exception:
            pass
        try:
            get_apps()
        except Exception:
            pass
    threading.Thread(target=_work, daemon=True).start()


# ---------------------------------------------------------------- HTTP

TOKEN = secrets.token_urlsafe(24)


class Handler(BaseHTTPRequestHandler):
    server_version = "MolePanel/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # ---------- 工具

    def _token_ok(self):
        given = self.headers.get("X-Mole-Token")
        if not given:
            q = parse_qs(urlparse(self.path).query)
            given = (q.get("t") or [""])[0]
        return bool(given) and secrets.compare_digest(given, TOKEN)

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _error(self, msg, code=400):
        self._json({"error": str(msg)}, code)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    # ---------- GET

    def do_GET(self):
        path = urlparse(self.path).path

        if path in ("/", "/mole", "/index.html"):
            # 服务只绑回环地址，首页免 token：访问 127.0.0.1:8791 即可，token 由服务端注入页面。
            # 首次被访问时顺手把面板装进应用程序（后台线程，不阻塞页面）。
            auto_install_app()
            self._send(200, HTML.replace("__TOKEN__", TOKEN), "text/html; charset=utf-8")
            return
        if path == "/favicon.ico":
            self._send(204, "", "image/x-icon")
            return
        if path == "/logo.svg":
            here = os.path.dirname(os.path.abspath(__file__))
            data = None
            for cand in (os.path.join(here, "logo.svg"),
                         os.path.join(os.path.dirname(here), "logo.svg")):
                try:
                    with open(cand, "rb") as fh:
                        data = fh.read()
                    break
                except OSError:
                    continue
            if data is None:
                self._error("logo.svg not found", 404)
            else:
                self._send(200, data, "image/svg+xml")
            return

        if path == "/api/ping":
            self._json({"ok": True})
            return

        if not self._token_ok():
            self._error("unauthorized", 401)
            return

        try:
            if path == "/api/app/status":
                self._json(app_status())
                return
            if path == "/api/port":
                self._json(port_status(self.server.server_address[1]))
                return
            if path == "/api/meta":
                q = parse_qs(urlparse(self.path).query)
                self._json(get_meta((q.get("refresh") or ["0"])[0] == "1"))
                return
            if path == "/api/status":
                self._json(get_status())
                return
            if path == "/api/history":
                self._json(get_history())
                return
            if path == "/api/apps":
                q = parse_qs(urlparse(self.path).query)
                force = (q.get("refresh") or ["0"])[0] == "1"
                apps, ts = get_apps(force)
                self._json({"apps": apps, "ts": ts})
                return
            if path == "/api/fan/status":
                self._json(get_fan_status())
                return
            if path == "/api/fan/info":
                self._json(get_fan_info())
                return
            if path == "/api/job":
                q = parse_qs(urlparse(self.path).query)
                jid = (q.get("id") or [""])[0]
                offset = int((q.get("offset") or ["0"])[0])
                job = JOBS.get(jid)
                if not job:
                    self._error("任务不存在", 404)
                    return
                self._json(job.snapshot(offset))
                return
        except Exception as exc:  # noqa: BLE001
            self._error(exc, 500)
            return

        self._error("not found", 404)

    # ---------- POST

    def do_POST(self):
        path = urlparse(self.path).path
        if not self._token_ok():
            self._error("unauthorized", 401)
            return
        body = self._body()

        try:
            if path == "/api/run":
                action = body.get("action") or ""
                payload = body.get("payload") or {}
                if MO is None:
                    self._error("未找到 mo 命令，请先安装 Mole CLI", 500)
                    return
                if action in DELETE_ACTIONS and not body.get("confirm"):
                    self._error("危险操作需要确认标记", 400)
                    return
                apps, _ = get_apps()
                names = {a.get("uninstall_name") for a in apps if a.get("uninstall_name")}
                argv, destructive = build_command(action, payload, names)
                label = body.get("label") or action
                job = start_job(argv, label, "run" if destructive else "preview")
                self._json({"job": job.id, "argv": argv[1:], "destructive": destructive})
                return

            if path == "/api/fan/action":
                if not FAN:
                    self._error("未安装 fan CLI", 500)
                    return
                action = body.get("action") or ""
                payload = body.get("payload") or {}
                argv, term_only = build_fan_command(action, payload)
                if term_only:
                    self._json({
                        "ok": False, "need_terminal": True, "cmd": fan_cmd(argv), "data": None,
                        "stderr": "该动作需要 root 权限，需在终端输入密码执行",
                    })
                    return
                res = fan_exec(argv, timeout=int(body.get("timeout") or 120))
                self._json(res)
                return

            if path == "/api/analyze":
                if MO is None:
                    self._error("未找到 mo 命令", 500)
                    return
                target = _safe_path(body.get("path"))
                data = run_json([MO, "analyze", "--json", target], timeout=300)
                self._json(data)
                return

            if path == "/api/job/kill":
                job = JOBS.get(body.get("id") or "")
                if not job:
                    self._error("任务不存在", 404)
                    return
                self._json({"killed": job.kill()})
                return

            if path == "/api/reveal":
                target = _safe_path(body.get("path"))
                if os.path.isdir(target):
                    subprocess.Popen(["open", target])
                    self._json({"ok": True, "path": target, "kind": "dir"})
                else:
                    subprocess.Popen(["open", "-R", target])
                    self._json({"ok": True, "path": os.path.dirname(target) or "/", "kind": "file"})
                return

            if path == "/api/open_terminal":
                cmd = None
                action = body.get("action") or ""
                fan_req = body.get("fan")
                if fan_req:
                    argv, _ = build_fan_command(fan_req.get("action") or "", fan_req.get("payload") or {})
                    cmd = fan_cmd(argv)
                elif action:
                    if action not in DELETE_ACTIONS and action not in TERMINAL_ACTIONS:
                        self._error("不支持的动作", 400)
                        return
                    apps, _ = get_apps()
                    names = {a.get("uninstall_name") for a in apps if a.get("uninstall_name")}
                    argv, _ = build_command(action, body.get("payload") or {}, names)
                    cmd = " ".join(shlex.quote(x) for x in argv)
                else:
                    cmd = TERMINAL_ACTIONS.get(body.get("target") or "")
                if not cmd:
                    self._error("不支持的目标", 400)
                    return
                script = 'tell application "Terminal"\nactivate\ndo script "cd %s && %s"\nend tell' % (
                    HOME.replace('"', ""),
                    cmd.replace("\\", "\\\\").replace('"', '\\"'),
                )
                subprocess.Popen(["osascript", "-e", script])
                self._json({"ok": True, "cmd": cmd})
                return

            if path == "/api/app/install":
                auto_install_app(force=bool(body.get("force")))
                self._json(app_status())
                return

            if path == "/api/port":
                want = body.get("port")
                try:
                    want = int(want)
                except Exception:
                    self._error("端口必须是数字", 400)
                    return
                if not valid_port(want):
                    self._error("端口范围需在 %d-%d 之间" % (PORT_MIN, PORT_MAX), 400)
                    return
                cur = self.server.server_address[1]
                if want == cur:
                    self._json({"ok": True, "port": cur, "changed": False})
                    return
                if port_in_use(want):
                    self._error("端口 %d 已被其他程序占用，请换一个" % want, 409)
                    return
                save_settings({"port": want})
                spawn_restart(want)
                self._json({"ok": True, "port": want, "changed": True})
                threading.Timer(0.3, lambda: os._exit(0)).start()
                return

            if path == "/api/restart":
                port = self.server.server_address[1]
                spawn_restart(port)
                self._json({"ok": True, "port": port})
                threading.Timer(0.3, lambda: os._exit(0)).start()
                return

            if path == "/api/shutdown":
                self._json({"ok": True})
                threading.Timer(0.4, lambda: os._exit(0)).start()
                return
        except ValueError as exc:
            self._error(exc, 400)
            return
        except subprocess.TimeoutExpired:
            self._error("命令超时", 504)
            return
        except Exception as exc:  # noqa: BLE001
            self._error(exc, 500)
            return

        self._error("not found", 404)


# ---------------------------------------------------------------- 前端

HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MoleClis 面板</title>
<style>
  /* ================= EvanMarvis 设计系统 ================= */
  * { box-sizing: border-box; margin: 0; padding: 0; }
  :root {
    --lime: #C8F135; --lime-deep: #9FCB2B; --lime-dark: #5F7A00; --on-lime: #101211;
    --bg: #F4F4EF; --card: #FFFFFF; --line: #E3E3DC;
    --ink: #101211; --muted: #5F635C; --soft: #F7FFDF;
    --danger: #C0392B; --warnc: #A9660F; --okc: #4B6200;
    --track: #EDEDE4; --rowline: #F0F0EA;
    --radius: 22px; --pill: 999px; --rail: 224px;
    --shadow: 0 1px 2px rgba(16,18,17,.04);
    --shadow-lg: 0 10px 28px rgba(16,18,17,.07);
    --glow: rgba(200,241,53,.45);
    /* 兼容旧变量名 */
    --text: var(--ink); --sub: var(--muted); --accent: var(--lime);
  }
  /* 配色方案 */
  html[data-palette="purple"] {
    --lime: #B79CFF; --lime-deep: #9A7BEA; --lime-dark: #5B47A8; --on-lime: #140F24;
    --soft: #F3EEFF; --glow: rgba(183,156,255,.5);
  }
  html[data-palette="cyan"] {
    --lime: #7FE3D4; --lime-deep: #4FC5B4; --lime-dark: #146E60; --on-lime: #081917;
    --soft: #E6FBF6; --glow: rgba(127,227,212,.5);
  }
  html[data-palette="blue"] {
    --lime: #86BFFF; --lime-deep: #5C9FEC; --lime-dark: #1F5C9E; --on-lime: #07131F;
    --soft: #E9F2FE; --glow: rgba(134,191,255,.5);
  }
  html[data-palette="coral"] {
    --lime: #F58A5C; --lime-deep: #DD6C3C; --lime-dark: #9A431A; --on-lime: #21100A;
    --soft: #FDEBE2; --glow: rgba(245,138,92,.5);
  }
  html[data-palette="rose"] {
    --lime: #F07AAE; --lime-deep: #D95C93; --lime-dark: #96335E; --on-lime: #2B0A1A;
    --soft: #FBE7F0; --glow: rgba(240,122,174,.5);
  }
  /* 深色 */
  html.dark {
    --ink: #EDEFE8; --bg: #0E100F; --card: #161917; --line: #262A25;
    --muted: #98A093; --soft: #1E2614; --danger: #F07A6B; --warnc: #E0A75C; --okc: #C8F135;
    --track: #22261F; --rowline: #1E221C;
    --shadow: 0 1px 2px rgba(0,0,0,.5);
    --shadow-lg: 0 10px 28px rgba(0,0,0,.55);
    --glow: rgba(200,241,53,.35);
  }

  html, body { height: 100%; }
  body {
    font: 14px/1.5 -apple-system, "SF Pro Text", "PingFang SC", Inter, system-ui, sans-serif;
    background: var(--bg); color: var(--ink); display: flex; height: 100vh; overflow: hidden;
    -webkit-font-smoothing: antialiased;
  }

  /* ---------------- 侧边导航 ---------------- */
  aside {
    width: var(--rail); flex: 0 0 var(--rail); background: var(--card);
    border-right: 1px solid var(--line); display: flex; flex-direction: column;
    padding: 22px 16px 16px; gap: 22px;
  }
  .brand { display: flex; align-items: center; gap: 10px; padding: 0 6px; }
  .brand .mark {
    width: 30px; height: 30px; border-radius: 10px; background: var(--lime);
    display: flex; align-items: center; justify-content: center;
    overflow: hidden; flex: 0 0 30px;
  }
  .brand .mark img { width: 100%; height: 100%; display: block; object-fit: cover; }
  .brand .txt { display: flex; flex-direction: column; line-height: 1.25; min-width: 0; }
  .brand .txt b { font-size: 14px; font-weight: 600; letter-spacing: -.1px; }
  .brand small { font-size: 11px; font-weight: 400; color: var(--muted); margin-top: 2px; }

  nav { display: flex; flex-direction: column; gap: 4px; flex: 1; overflow-y: auto; }
  nav button {
    display: flex; align-items: center; gap: 10px;
    text-align: left; border: 0; background: transparent; color: var(--muted);
    padding: 9px 12px; border-radius: var(--pill); font-size: 13px; font-weight: 600;
    cursor: pointer; font-family: inherit; transition: background .16s, color .16s;
  }
  nav button::before {
    content: ""; width: 6px; height: 6px; border-radius: 50%; background: var(--line);
    flex: 0 0 6px; transition: background .16s;
  }
  nav button:hover { background: var(--soft); color: var(--ink); }
  nav button.on { background: var(--lime); color: var(--on-lime); }
  nav button.on::before { background: var(--on-lime); }
  nav .sep { height: 1px; background: var(--line); margin: 8px 10px; }

  .rail-tools { display: flex; align-items: center; gap: 10px; padding: 0 6px; }
  .pal-dots { display: flex; gap: 7px; }
  .pal-dots button {
    width: 14px; height: 14px; border-radius: 50%; border: 1px solid rgba(16,18,17,.1);
    cursor: pointer; padding: 0; transition: transform .14s, box-shadow .14s;
  }
  .pal-dots button:hover { transform: translateY(-1px); }
  .pal-dots button.on { box-shadow: 0 0 0 2px var(--card), 0 0 0 3.5px var(--muted); }
  .pal-dots button[data-pal="lime"] { background: #C8F135; }
  .pal-dots button[data-pal="purple"] { background: #B79CFF; }
  .pal-dots button[data-pal="cyan"] { background: #7FE3D4; }
  .pal-dots button[data-pal="blue"] { background: #86BFFF; }
  .pal-dots button[data-pal="coral"] { background: #F58A5C; }
  .pal-dots button[data-pal="rose"] { background: #F07AAE; }
  button.ghost {
    margin-left: auto; border: 1px solid var(--line); background: var(--card); color: var(--muted);
    border-radius: var(--pill); padding: 4px 11px; font-size: 11px; font-weight: 600;
    cursor: pointer; font-family: inherit; box-shadow: var(--shadow);
  }
  button.ghost:hover { background: var(--soft); color: var(--ink); border-color: var(--lime); }

  .foot { border-top: 1px solid var(--line); padding: 12px 6px 2px; font-size: 11px; color: var(--muted); line-height: 1.6; }
  .foot a { color: var(--ink); opacity: .78; text-decoration: none; font-weight: 600; }
  .foot a:hover { color: var(--danger); }

  /* ---------------- 主体 ---------------- */
  main { flex: 1; overflow-y: auto; padding: 24px 32px 64px; }
  main > .view { max-width: 1180px; margin: 0 auto; }

  h1 { font-size: 26px; font-weight: 600; letter-spacing: -.4px; margin-bottom: 6px; }
  .lede { color: var(--muted); font-size: 12px; margin-bottom: 20px; max-width: 760px; line-height: 1.65; }

  .card {
    background: var(--card); border: 1px solid var(--line); border-radius: var(--radius);
    padding: 18px 20px; margin-bottom: 14px; box-shadow: var(--shadow);
  }
  .card h2 {
    font-size: 13px; font-weight: 600; color: var(--ink); letter-spacing: .2px;
    margin-bottom: 12px; text-transform: none;
  }
  .row { display: flex; gap: 14px; flex-wrap: wrap; }
  .row > .card { flex: 1 1 260px; margin-bottom: 0; }
  .grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
  .grid4 { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px; }

  /* KPI 卡 */
  .grid4 > .card {
    display: flex; flex-direction: column; gap: 2px; min-height: 132px; padding: 16px 18px 15px;
  }
  .grid4 > .card:first-child { background: linear-gradient(180deg, var(--soft), var(--card) 62%); }
  .grid4 > .card h2 { font-size: 12px; color: var(--muted); margin-bottom: 4px; }
  .grid4 > .card .k:last-child {
    margin-top: auto; border-top: 1px dashed var(--line); padding-top: 8px;
  }
  /* 与 KPI 卡同构的双列卡（总览热点温度 / 风扇） */
  .kpi {
    display: flex; flex-direction: column; gap: 2px; min-height: 132px; padding: 16px 18px 15px; margin-bottom: 0;
  }
  .kpi h2 { font-size: 12px; color: var(--muted); margin-bottom: 4px; }
  .kpi .k:last-child { margin-top: auto; border-top: 1px dashed var(--line); padding-top: 8px; }
  .kpi .metric { font-size: clamp(26px, 2.5vw, 34px); }
  .metric {
    font-size: clamp(26px, 2.5vw, 34px); font-weight: 600; letter-spacing: -1.1px;
    line-height: 1.15; font-variant-numeric: tabular-nums;
  }
  .metric small { font-size: 14px; font-weight: 600; letter-spacing: 0; color: var(--muted); margin-left: 2px; }
  .gauge { display: flex; align-items: baseline; gap: 6px; }
  .gauge b { font-size: 34px; font-weight: 600; letter-spacing: -1.3px; line-height: 1.1; font-variant-numeric: tabular-nums; }
  .gauge .k { font-size: 11px; }

  .k { color: var(--muted); font-size: 12px; font-weight: 500; }
  .v { font-size: 13px; font-weight: 600; font-variant-numeric: tabular-nums; }
  .kv { display: flex; justify-content: space-between; gap: 12px; padding: 6px 0; border-bottom: 1px dashed var(--rowline); }
  .kv:last-child { border-bottom: 0; }

  .bar { height: 6px; border-radius: var(--pill); background: var(--track); overflow: hidden; margin: 8px 0 6px; }
  .bar > i { display: block; height: 100%; width: 0; background: var(--lime); border-radius: var(--pill); transition: width .45s ease; }
  .bar > i.warn { background: #E9A23B; }
  .bar > i.bad { background: var(--danger); }
  .bar > i.ok { background: var(--lime-deep); }

  /* 按钮 */
  button.act {
    border: 1px solid var(--line); background: var(--card); color: var(--ink); border-radius: var(--pill);
    padding: 7px 16px; font-size: 12px; font-weight: 600; cursor: pointer; font-family: inherit;
    box-shadow: var(--shadow); transition: background .16s, border-color .16s, transform .06s;
    display: inline-flex; align-items: center; gap: 6px;
  }
  button.act:hover { background: var(--soft); border-color: var(--lime); }
  button.act:active { transform: translateY(1px); }
  button.act:disabled { opacity: .45; cursor: default; transform: none; }
  button.primary { background: var(--lime); border-color: var(--lime); color: var(--on-lime); }
  button.primary:hover { background: var(--lime-deep); border-color: var(--lime-deep); }
  button.danger { background: var(--card); border-color: #EBD3CF; color: var(--danger); }
  html.dark button.danger { border-color: #4A2A26; }
  button.danger:hover { background: #FDF3F1; border-color: var(--danger); }
  html.dark button.danger:hover { background: #2A1A18; }

  .toolbar { display: flex; gap: 10px; align-items: center; margin-bottom: 14px; flex-wrap: wrap; }
  .toolbar .spacer { flex: 1; }
  .toolbar.mid { justify-content: center; margin: 12px 0 0; }

  input[type=text], input[type=search], input.txt, select {
    border: 1px solid var(--line); border-radius: var(--pill); padding: 7px 14px; font-size: 12px;
    font-family: inherit; background: var(--card); color: var(--ink); outline: none;
    font-weight: 500; transition: border-color .16s, box-shadow .16s;
  }
  input[type=text]:focus, input[type=search]:focus, input.txt:focus, select:focus {
    border-color: var(--lime-deep); box-shadow: 0 0 0 3px var(--glow);
  }
  select { padding: 7px 10px; }

  pre.log {
    background: #0F120E; color: #E7EDDD; border-radius: 16px; padding: 14px 16px; font-size: 11.5px;
    line-height: 1.6; font-family: "SF Mono", Menlo, monospace; max-height: 340px; overflow: auto;
    white-space: pre-wrap; word-break: break-all; min-height: 64px; border: 1px solid #23261F;
  }
  pre.log:empty::after { content: "暂无输出"; color: #7C8873; }

  /* 标签 */
  .tag {
    display: inline-flex; align-items: center; gap: 5px; font-size: 11px; font-weight: 600;
    padding: 3px 10px; border-radius: var(--pill); background: var(--track); color: var(--muted);
  }
  .tag.ok { background: var(--soft); color: var(--lime-dark); }
  .tag.bad { background: #FBEAE7; color: var(--danger); }
  html.dark .tag.bad { background: #2E1A17; }
  .tag.run { background: var(--soft); color: var(--lime-dark); }
  .tag.warn { background: #FDF1E0; color: var(--warnc); }
  html.dark .tag.warn { background: #2B2114; }

  /* 表格 */
  table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  th, td { text-align: left; padding: 9px 8px; border-bottom: 1px solid var(--rowline); }
  th {
    color: var(--muted); font-weight: 600; font-size: 11px; letter-spacing: .5px;
    text-transform: uppercase; border-bottom: 1px solid var(--line);
  }
  td { font-variant-numeric: tabular-nums; }
  tr:last-child td { border-bottom: 0; }
  tbody tr:hover { background: var(--soft); }

  /* 应用列表 */
  .applist { max-height: 420px; overflow: auto; border: 1px solid var(--line); border-radius: 16px; background: var(--card); }
  .app {
    display: flex; align-items: center; gap: 10px; padding: 8px 12px;
    border-bottom: 1px solid var(--rowline); cursor: pointer;
  }
  .app:last-child { border-bottom: 0; }
  .app:hover { background: var(--soft); }
  .app input { margin: 0; accent-color: var(--lime-deep); }
  .app .name { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 500; }
  .app .sz { color: var(--muted); font-size: 11.5px; font-variant-numeric: tabular-nums; }
  .app .id { color: var(--muted); opacity: .75; font-size: 11px; max-width: 190px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

  .hint { font-size: 11.5px; color: var(--muted); margin-top: 8px; line-height: 1.6; }
  .empty { color: var(--muted); padding: 28px; text-align: center; font-size: 12.5px; }
  .dot { width: 7px; height: 7px; border-radius: 50%; display: inline-block; margin-right: 5px; }
  .dot.ok { background: var(--lime-deep); } .dot.warn { background: #E9A23B; } .dot.bad { background: var(--danger); }
  .view { display: none; } .view.on { display: block; }

  /* 磁盘行 */
  .diskrow { display: flex; align-items: center; gap: 12px; padding: 7px 0; border-bottom: 1px dashed var(--rowline); }
  .diskrow:last-child { border-bottom: 0; }
  .diskrow .nm { flex: 0 0 210px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 500; }
  .diskrow .b { flex: 1; height: 8px; background: var(--track); border-radius: var(--pill); overflow: hidden; }
  .diskrow .b i { display: block; height: 100%; background: var(--lime); }
  .diskrow .sz2 { flex: 0 0 92px; text-align: right; color: var(--muted); font-variant-numeric: tabular-nums; font-size: 11.5px; }
  .clickable { cursor: pointer; } .clickable:hover .nm { color: var(--lime-dark); text-decoration: underline; }

  ::-webkit-scrollbar { width: 10px; height: 10px; }
  ::-webkit-scrollbar-thumb { background: #D5D8CB; border-radius: var(--pill); border: 3px solid var(--bg); }
  html.dark ::-webkit-scrollbar-thumb { background: #30352C; }

  /* ---------------- 风扇控制页 ---------------- */
  .chk { display: inline-flex; align-items: center; gap: 7px; font-size: 12px; font-weight: 500; cursor: pointer; color: var(--muted); }
  .chk input { accent-color: var(--lime-deep); }
  input[type=range] {
    -webkit-appearance: none; appearance: none; height: 6px; width: 240px;
    border-radius: var(--pill); background: var(--track); outline: none;
  }
  input[type=range]::-webkit-slider-thumb {
    -webkit-appearance: none; width: 16px; height: 16px; border-radius: 50%;
    background: var(--lime); border: 2px solid var(--card);
    box-shadow: 0 1px 4px rgba(16,18,17,.28); cursor: pointer;
  }
  .ctlrow { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 12px; }
  .ctlrow:last-child { margin-bottom: 0; }
  .seg {
    display: inline-flex; border: 1px solid var(--line); border-radius: var(--pill);
    overflow: hidden; background: var(--card); box-shadow: var(--shadow);
  }
  .seg button {
    border: 0; border-radius: 0; background: transparent; padding: 6px 13px; font-size: 12px;
    font-family: inherit; cursor: pointer; color: var(--muted); font-weight: 600; transition: background .16s, color .16s;
  }
  .seg button:hover { background: var(--soft); color: var(--ink); }
  .seg button.on { background: var(--lime); color: var(--on-lime); }
  .fanbox { display: flex; gap: 12px; flex-wrap: wrap; }
  .fanitem {
    flex: 1 1 210px; border: 1px solid var(--line); border-radius: 18px; padding: 14px 16px;
    background: linear-gradient(180deg, var(--soft), var(--card) 70%);
  }
  html.dark .fanitem { background: var(--card); }
  .fanitem .rpm {
    font-size: 28px; font-weight: 600; letter-spacing: -1px; font-variant-numeric: tabular-nums;
    line-height: 1.15;
  }
  .fanitem .rpm small { font-size: 11.5px; font-weight: 600; color: var(--muted); margin-left: 3px; letter-spacing: 0; }
  .fanitem .sub { color: var(--muted); font-size: 11.5px; margin-top: 5px; }
  .hr { height: 1px; background: var(--line); margin: 14px 0; }
  .mono { font-family: "SF Mono", Menlo, monospace; font-size: 11.5px; word-break: break-all; text-align: right; max-width: 64%; color: var(--muted); }
  .needterm {
    display: none; border: 1px solid #E8D8AE; background: #FDF8EA; border-radius: 16px;
    padding: 12px 14px; margin-bottom: 12px; font-size: 12px; line-height: 1.7; color: #6F5518;
  }
  html.dark .needterm { border-color: #4A3D22; background: #241E12; color: #D8C48D; }
  .needterm code { font-family: "SF Mono", Menlo, monospace; font-size: 11.5px; word-break: break-all; }
  .needterm button { margin-top: 9px; }

  /* 深色模式对比度修正 */
  html.dark .tag.ok, html.dark .tag.run { background: #1E2614; color: var(--lime); }
  html.dark .tag.bad { background: #2E1A17; color: #F79080; }
  html.dark .grid4 > .card:first-child { background: linear-gradient(180deg, #1B2211, var(--card) 62%); }
  html.dark .clickable:hover .nm { color: var(--lime); }
  html.dark .foot a { color: var(--ink); opacity: .85; }
  html.dark .brand .mark { color: #101211; }
</style>
</head>
<body>
<script>
(function () {
  var KEY = "mole.ui.v1";
  var rt = document.documentElement;
  function read() { try { return JSON.parse(localStorage.getItem(KEY) || "{}"); } catch (e) { return {}; } }
  function write(p) { var s = read(); for (var k in p) s[k] = p[k];
    try { localStorage.setItem(KEY, JSON.stringify(s)); } catch (e) {} }
  var st = read();
  if (st.dark) rt.classList.add("dark");
  if (st.pal) rt.setAttribute("data-palette", st.pal);
  document.addEventListener("DOMContentLoaded", function () {
    var dots = Array.prototype.slice.call(document.querySelectorAll(".pal-dots button"));
    function sync() {
      var cur = rt.getAttribute("data-palette") || "lime";
      dots.forEach(function (b) { b.classList.toggle("on", b.getAttribute("data-pal") === cur); });
    }
    dots.forEach(function (b) {
      b.addEventListener("click", function () {
        var pal = b.getAttribute("data-pal");
        if (pal === "lime") rt.removeAttribute("data-palette");
        else rt.setAttribute("data-palette", pal);
        write({ pal: pal }); sync();
      });
    });
    sync();
    var tb = document.getElementById("ui-theme");
    if (tb) {
      var label = function () { tb.textContent = rt.classList.contains("dark") ? "浅色" : "深色"; };
      label();
      tb.addEventListener("click", function () {
        rt.classList.toggle("dark");
        write({ dark: rt.classList.contains("dark") }); label();
      });
    }
  });
})();
</script>
<aside>
  <div class="brand">
    <div class="mark"><img src="/logo.svg" alt="MoleClis"></div>
    <div class="txt"><b>MoleClis 面板</b><small id="brand-sub">本地 CLI 控制台</small></div>
  </div>
  <nav>
    <button data-view="overview" class="on">系统总览</button>
    <button data-view="clean">深度清理</button>
    <button data-view="optimize">系统优化</button>
    <button data-view="uninstall">卸载应用</button>
    <button data-view="disk">磁盘分析</button>
    <div class="sep"></div>
    <button data-view="purge">项目产物</button>
    <button data-view="installer">安装包清理</button>
    <button data-view="slim">应用瘦身</button>
    <div class="sep"></div>
    <button data-view="history">清理历史</button>
    <button data-view="tools">其他工具</button>
    <div class="sep"></div>
    <button data-view="fan">风扇控制</button>
  </nav>
  <div class="rail-tools">
    <div class="pal-dots" role="group" aria-label="配色方案">
      <button data-pal="lime" title="青柠"></button>
      <button data-pal="purple" title="紫罗兰"></button>
      <button data-pal="cyan" title="薄荷"></button>
      <button data-pal="blue" title="海蓝"></button>
      <button data-pal="coral" title="珊瑚"></button>
      <button data-pal="rose" title="玫瑰"></button>
    </div>
    <button class="ghost" id="ui-theme">深色</button>
  </div>
  <div class="foot">
    <div id="ver">版本读取中…</div>
    <div style="margin-top:6px;display:flex;gap:8px;align-items:center">
      <a href="#" id="restart" title="结束当前面板进程并启动新进程">重启</a>
      <span style="opacity:.3">|</span>
      <a href="#" id="btn-mole-update" title="检查并更新 MoleClis 到最新稳定版">更新</a>
      <span style="opacity:.3">|</span>
      <a href="#" id="quit">退出</a>
    </div>
  </div>
</aside>

<div id="upd-mask" style="display:none;position:fixed;inset:0;background:rgba(18,20,16,.46);z-index:200;align-items:center;justify-content:center">
  <div class="card" style="width:min(820px,92vw);display:flex;flex-direction:column;gap:10px">
    <div style="display:flex;align-items:center;justify-content:space-between;gap:12px">
      <h2 style="margin:0">Mole 版本更新 <span class="tag run" id="upd-state">运行中…</span></h2>
      <button class="act" id="upd-close">关闭</button>
    </div>
    <div class="k" id="upd-sub">正在检查并安装最新稳定版…</div>
    <pre class="log" id="upd-log" style="max-height:52vh;overflow:auto"></pre>
  </div>
</div>

<main>
  <!-- 总览 -->
  <section class="view on" id="v-overview">
    <h1>系统总览</h1>
    <div class="lede" id="ov-sub">读取中…</div>
    <div class="grid4" style="margin-bottom:13px">
      <div class="card"><h2>健康分</h2><div class="gauge"><b id="ov-health">—</b><span class="k" id="ov-healthmsg"></span></div></div>
      <div class="card"><h2>CPU</h2><div class="metric" id="ov-cpu">—<small>%</small></div><div class="bar"><i id="ov-cpubar"></i></div><div class="k" id="ov-load"></div></div>
      <div class="card"><h2>内存</h2><div class="metric" id="ov-mem">—<small>%</small></div><div class="bar"><i id="ov-membar"></i></div><div class="k" id="ov-meminfo"></div></div>
      <div class="card"><h2>磁盘</h2><div class="metric" id="ov-disk">—<small>%</small></div><div class="bar"><i id="ov-diskbar"></i></div><div class="k" id="ov-diskinfo"></div></div>
    </div>
    <div class="grid2">
      <div class="card">
        <h2>网络</h2>
        <div id="ov-net"></div>
      </div>
      <div class="card">
        <h2>机器信息</h2>
        <div id="ov-hw"></div>
      </div>
    </div>
    <div class="grid2" style="margin-top:13px">
      <div class="card kpi">
        <h2>热点温度</h2>
        <div id="ov-temp"><div class="empty">读取中…</div></div>
      </div>
      <div class="card kpi">
        <h2 style="display:flex;align-items:center;gap:8px">风扇<span class="tag" id="ov-fan-tag">读取中…</span></h2>
        <div id="ov-fans"><div class="empty">读取中…</div></div>
      </div>
    </div>
    <div class="card" style="margin-top:13px">
      <h2>快捷操作</h2>
      <div class="toolbar" style="margin:0">
        <button class="act" onclick="openTerminal('main')">打开交互式主菜单</button>
        <button class="act" onclick="go('fan')">去控风扇</button>
        <button class="act" onclick="go('clean')">去清理</button>
        <button class="act" onclick="go('uninstall')">去卸载应用</button>
        <button class="act" onclick="go('disk')">去分析磁盘</button>
      </div>
    </div>
  </section>

  <!-- 风扇控制 -->
  <section class="view" id="v-fan">
    <h1>风扇控制</h1>
    <div class="lede">读取 AppleSMC 风扇与热点温度，可手动设定转速。只读查询免密码；写入转速需 root，面板会改在终端执行。</div>
    <div class="toolbar">
      <button class="act primary" id="btn-fan-refresh">刷新</button>
      <label class="chk"><input type="checkbox" id="fan-live"> 实时刷新（1s）</label>
      <span class="tag" id="fan-ver">fan —</span>
      <span class="tag" id="fan-daemon">守护 未知</span>
    </div>

    <div class="card">
      <h2>风扇与温度</h2>
      <div class="fanbox" id="fan-fans"><div class="empty">读取中…</div></div>
      <div class="hr"></div>
      <div class="kv"><span class="k">热点温度</span><span class="v" id="fan-temp">—</span></div>
      <div class="kv"><span class="k">已存预设</span><span class="v" id="fan-persisted">—</span></div>
      <div class="kv"><span class="k">Macs Fan Control</span><span class="v" id="fan-mfc">—</span></div>
      <div id="fan-warn"></div>
    </div>

    <div class="card">
      <h2>转速控制</h2>
      <div class="ctlrow">
        <span class="k" style="width:64px">作用对象</span>
        <select id="fan-target"><option value="all">全部风扇</option></select>
      </div>
      <div class="ctlrow">
        <span class="k" style="width:64px">目标转速</span>
        <input type="range" id="fan-range" min="0" max="100" step="1" value="50">
        <input type="text" id="fan-value" class="txt" style="width:92px" value="50%">
        <span class="k">可填 RPM（如 3000）或百分比（如 60%）</span>
      </div>
      <div class="ctlrow">
        <span class="k" style="width:64px">模式</span>
        <label class="chk"><input type="checkbox" id="fan-fixed"> 恒定锁定（禁用 65°C 以上自动提速）</label>
        <label class="chk"><input type="checkbox" id="fan-once"> 仅本次生效（不写预设）</label>
      </div>
      <div class="toolbar" style="margin:14px 0 0">
        <button class="act primary" id="btn-fan-set">设定转速</button>
        <button class="act" id="btn-fan-min">最低起转</button>
        <button class="act" id="btn-fan-max">全速</button>
        <button class="act" id="btn-fan-auto">交还系统</button>
        <button class="act" id="btn-fan-apply">重应用预设</button>
      </div>
      <div class="k" style="margin-top:10px">默认语义为「保底下限」：不低于该转速，温度超过 65°C 自动继续提速、降温后回落；勾选恒定锁定则只跑该转速。「交还系统」后低负载可停转至 0 RPM。</div>
    </div>

    <div class="card">
      <h2>持久化守护（LaunchDaemon）</h2>
      <div class="kv"><span class="k">服务状态</span><span class="v" id="pd-state">—</span></div>
      <div class="kv"><span class="k">IPC 套接字</span><span class="v mono" id="pd-ipc">—</span></div>
      <div class="kv"><span class="k">服务标签</span><span class="v" id="pd-label">—</span></div>
      <div class="kv"><span class="k">plist</span><span class="v mono" id="pd-plist">—</span></div>
      <div class="kv"><span class="k">守护脚本</span><span class="v mono" id="pd-daemon">—</span></div>
      <div class="kv"><span class="k">状态文件</span><span class="v mono" id="pd-statepath">—</span></div>
      <div class="kv"><span class="k">日志</span><span class="v mono" id="pd-log">—</span></div>
      <div class="hr"></div>
      <div class="toolbar" style="margin:0">
        <button class="act primary" id="btn-pd-install">安装 / 修复守护</button>
        <button class="act" id="btn-pd-sync">幂等同步</button>
        <button class="act danger" id="btn-pd-uninstall">卸载守护</button>
      </div>
      <div class="k" style="margin-top:9px">安装与卸载需 root：点按钮后在终端输入密码执行。守护就绪后，面板设定转速不再需要密码，合盖/睡眠唤醒也会自动恢复预设。</div>
    </div>

    <div class="card">
      <h2>语言 / 版本 / 卸载</h2>
      <div class="ctlrow">
        <span class="k" style="width:64px">界面语言</span>
        <div class="seg" id="fan-lang">
          <button data-lang="system">跟随系统</button>
          <button data-lang="en">English</button>
          <button data-lang="zh">中文</button>
        </div>
        <span class="k" id="fan-lang-cur"></span>
      </div>
      <div class="hr"></div>
      <div class="kv"><span class="k">版本</span><span class="v" id="fan-upd">—</span></div>
      <div class="toolbar mid">
        <button class="act" id="btn-fan-check">检查更新</button>
        <button class="act" id="btn-fan-update">立即更新</button>
      </div>
      <div class="hr"></div>
      <div class="kv"><span class="k">安装位置</span><span class="v mono" id="fan-path">—</span></div>
      <div class="toolbar mid">
        <button class="act" id="btn-fan-unipv">预览卸载</button>
        <button class="act danger" id="btn-fan-uni">彻底卸载 fan</button>
      </div>
    </div>

    <div class="card">
      <h2>执行输出</h2>
      <div class="needterm" id="fan-needterm"></div>
      <pre class="log" id="fan-log">—</pre>
    </div>
  </section>

  <!-- 清理 -->
  <section class="view" id="v-clean">
    <h1>深度清理</h1>
    <div class="lede">清理缓存、日志、临时文件与已卸载应用残留。先预览，确认后再执行。</div>
    <div class="toolbar">
      <button class="act primary" id="btn-clean-preview">① 预览清理</button>
      <button class="act danger" id="btn-clean-run" disabled>② 在终端执行清理</button>
      <button class="act" onclick="openTerminal('clean-whitelist')">管理保护名单</button>
      <span class="spacer"></span>
      <span class="tag" id="clean-state">未开始</span>
    </div>
    <div class="card"><h2>输出</h2><pre class="log" id="clean-log"></pre></div>
    <div class="hint">提示：清理会永久删除文件（不进废纸篓）。默认会清空废纸篓，想保留废纸篓项请在「管理保护名单」中勾选 Trash。逐项挑选请用交互式主菜单。</div>
  </section>

  <!-- 优化 -->
  <section class="view" id="v-optimize">
    <h1>系统优化</h1>
    <div class="lede">刷新 DNS、QuickLook 与图标缓存，维护系统数据库。同样支持先预览。</div>
    <div class="toolbar">
      <button class="act primary" id="btn-opt-preview">① 预览优化</button>
      <button class="act danger" id="btn-opt-run" disabled>② 在终端执行优化</button>
      <button class="act" onclick="openTerminal('optimize-whitelist')">管理排除项</button>
      <span class="spacer"></span>
      <span class="tag" id="opt-state">未开始</span>
    </div>
    <div class="card"><h2>输出</h2><pre class="log" id="opt-log"></pre></div>
  </section>

  <!-- 卸载 -->
  <section class="view" id="v-uninstall">
    <h1>卸载应用</h1>
    <div class="lede">移除应用及其相关文件，默认走废纸篓可恢复。勾选后先预览，再执行。</div>
    <div class="toolbar">
      <input type="search" id="app-search" placeholder="搜索应用名或 bundle id" style="width:230px">
      <button class="act" id="btn-app-refresh">刷新列表</button>
      <span class="spacer"></span>
      <span class="k" id="app-sel">已选 0 项</span>
    </div>
    <div class="applist" id="app-list"><div class="empty">加载中…</div></div>
    <div class="toolbar" style="margin-top:11px">
      <label class="k"><input type="checkbox" id="app-withdata"> 同时删除个人数据</label>
      <label class="k"><input type="checkbox" id="app-permanent"> 直接永久删除（不进废纸篓）</label>
      <span class="spacer"></span>
      <button class="act primary" id="btn-uni-preview">① 预览卸载</button>
      <button class="act danger" id="btn-uni-run" disabled>② 在终端执行卸载</button>
    </div>
    <div class="card"><h2>输出</h2><pre class="log" id="uni-log"></pre></div>
    <div class="hint">需逐项挑选要保留的个人数据路径时，请用「打开交互式主菜单」→ 卸载。</div>
  </section>

  <!-- 磁盘 -->
  <section class="view" id="v-disk">
    <h1>磁盘分析</h1>
    <div class="lede">按占用空间浏览目录，点击文件夹可继续下钻。只读，不会删除任何文件。</div>
    <div class="toolbar">
      <input type="text" id="disk-path" style="flex:1;min-width:280px">
      <button class="act primary" id="btn-disk-go">分析</button>
      <button class="act" id="btn-disk-reveal" title="在访达中打开当前分析的文件夹">文件位置</button>
      <button class="act" id="btn-disk-home">回到主目录</button>
      <button class="act" id="btn-disk-up">上一级</button>
    </div>
    <div class="card">
      <h2>目录占用 <span class="k" id="disk-total"></span></h2>
      <div id="disk-list"><div class="empty">输入路径后点击「分析」</div></div>
    </div>
    <div class="card"><h2>大文件</h2><div id="disk-files"><div class="empty">—</div></div></div>
  </section>

  <!-- 项目产物 -->
  <section class="view" id="v-purge">
    <h1>项目构建产物</h1>
    <div class="lede">扫描 node_modules、target、dist 等可重建目录。CLI 不支持按条指定，逐项挑选请用交互式界面。</div>
    <div class="toolbar">
      <button class="act primary" id="btn-purge-preview">扫描 / 预览</button>
      <button class="act" onclick="openTerminal('purge')">交互式挑选并清理</button>
      <span class="spacer"></span><span class="tag" id="purge-state">未开始</span>
    </div>
    <div class="card"><h2>输出</h2><pre class="log" id="purge-log"></pre></div>
    <div class="hint">为避免误删，面板不提供「全选一键清除」。CLI 的 --yes 会清掉所有候选产物，风险过高，已刻意不暴露。</div>
  </section>

  <!-- 安装包 -->
  <section class="view" id="v-installer">
    <h1>安装包清理</h1>
    <div class="lede">查找下载目录、桌面、Homebrew 缓存等位置的 dmg / pkg / iso / zip 安装包。</div>
    <div class="toolbar">
      <button class="act primary" id="btn-ins-preview">扫描 / 预览</button>
      <button class="act" onclick="openTerminal('installer')">交互式挑选并清理</button>
      <span class="spacer"></span><span class="tag" id="ins-state">未开始</span>
    </div>
    <div class="card"><h2>输出</h2><pre class="log" id="ins-log"></pre></div>
  </section>

  <!-- 瘦身 -->
  <section class="view" id="v-slim">
    <h1>应用瘦身</h1>
    <div class="lede">移除通用应用中的 Intel 代码，仅保留 Apple Silicon 部分。会重签名并替换原应用。</div>
    <div class="toolbar">
      <button class="act primary" id="btn-slim-preview">扫描 / 预览</button>
      <button class="act" onclick="openTerminal('slim')">交互式挑选并瘦身</button>
      <span class="spacer"></span><span class="tag" id="slim-state">未开始</span>
    </div>
    <div class="card"><h2>输出</h2><pre class="log" id="slim-log"></pre></div>
  </section>

  <!-- 历史 -->
  <section class="view" id="v-history">
    <h1>清理历史</h1>
    <div class="lede">来自 ~/Library/Logs/mole/operations.log 的操作记录。</div>
    <div class="toolbar">
      <button class="act" id="btn-hist-refresh">刷新</button>
      <span class="spacer"></span><span class="k" id="hist-sub"></span>
    </div>
    <div class="card"><div id="hist-table"><div class="empty">加载中…</div></div></div>
  </section>

  <!-- 其他 -->
  <section class="view" id="v-tools">
    <h1>其他工具</h1>
    <div class="lede">这些命令没有结构化输出，直接在终端里执行更合适。</div>
    <div class="card">
      <h2>系统与维护</h2>
      <div class="toolbar" style="margin:0">
        <button class="act" onclick="openTerminal('main')">交互式主菜单</button>
        <button class="act" onclick="openTerminal('uninstall')">卸载（交互式）</button>
      </div>
    </div>
    <div class="card">
      <h2>面板端口</h2>
      <div class="toolbar" style="margin:0">
        <span>当前端口 <b id="port-now">—</b></span>
        <input type="text" id="port-input" inputmode="numeric" placeholder="8791" style="width:120px">
        <button class="act" id="port-save">切换端口</button>
      </div>
      <div class="lede" style="margin:10px 0 0" id="port-hint">端口保存在本机配置（~/Library/Application Support/MolePanel/settings.json），下次启动自动沿用。切换后面板会重启一次并自动跳到新地址。</div>
    </div>
    <div class="card">
      <h2>桌面应用</h2>
      <div class="toolbar" style="margin:0">
        <span>状态 <b id="app-state">检查中…</b></span>
        <button class="act" id="app-install">安装 / 重新安装到应用程序</button>
      </div>
      <div class="lede" style="margin:10px 0 0" id="app-path">首次打开面板会自动安装为 macOS 应用（~/Applications/MoleClis.app，图标取 logo.svg），之后可从启动台直接打开。</div>
    </div>
    <div class="card">
      <h2>命令速查</h2>
      <div id="tools-cmds"></div>
    </div>
  </section>
</main>

<script>
const TOKEN = "__TOKEN__";
const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));

async function api(path, opts) {
  opts = opts || {};
  const res = await fetch(path, {
    method: opts.method || "GET",
    headers: Object.assign({"X-Mole-Token": TOKEN}, opts.body ? {"Content-Type": "application/json"} : {}),
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  const txt = await res.text();
  let data = null;
  try { data = txt ? JSON.parse(txt) : {}; } catch (e) { data = {raw: txt}; }
  if (!res.ok) throw new Error((data && data.error) || ("HTTP " + res.status));
  return data;
}

function fmtBytes(n) {
  n = Number(n) || 0;
  if (n <= 0) return "0 B";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0, v = n;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return (v >= 100 ? v.toFixed(0) : v.toFixed(1)) + " " + u[i];
}
function parseSize(s) {
  if (typeof s === "number") return s;
  const m = String(s || "").match(/([\d.]+)\s*([KMGT]?)B/i);
  if (!m) return 0;
  const mul = {B: 1, K: 1024, M: 1048576, G: 1073741824, T: 1099511627776}[ (m[2] || "B").toUpperCase() ];
  return parseFloat(m[1]) * (mul || 1);
}
function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
}
function barClass(p) { return p >= 90 ? "bad" : p >= 75 ? "warn" : "ok"; }

/* ---------------- 视图切换 ---------------- */
const VIEWS = ["overview","fan","clean","optimize","uninstall","disk","purge","installer","slim","history","tools"];
function go(name) {
  VIEWS.forEach(v => {
    const el = $("#v-" + v); if (el) el.classList.toggle("on", v === name);
  });
  $$("nav button").forEach(b => b.classList.toggle("on", b.dataset.view === name));
  if (name === "fan") { loadFanInfo(); loadFanStatus(); }
  if (name === "tools") { loadPortInfo(); loadAppInfo(true); }
  if (name === "history") loadHistory();
  if (name === "uninstall") loadApps();
  if (name === "disk" && !$("#disk-path").value) { $("#disk-path").value = HOME; analyzeDisk(HOME); }
}
$$("nav button").forEach(b => b.onclick = () => go(b.dataset.view));
let HOME = "";

/* ---------------- 任务运行与日志 ---------------- */
const running = {};

async function runJob(action, payload, opts) {
  opts = opts || {};
  const logEl = opts.log, stateEl = opts.state, label = opts.label || action;
  if (logEl) { logEl.textContent = ""; }
  if (stateEl) { stateEl.className = "tag run"; stateEl.textContent = "运行中…"; }
  const started = Date.now();
  let offset = 0, jobId = null;
  try {
    const r = await api("/api/run", {method: "POST", body: {action, payload, label, confirm: !!opts.confirm}});
    jobId = r.job;
  } catch (e) {
    if (logEl) logEl.textContent = "启动失败：" + e.message;
    if (stateEl) { stateEl.className = "tag bad"; stateEl.textContent = "失败"; }
    return {ok: false, status: "failed", lines: []};
  }
  running[jobId] = true;
  let snap = null;
  while (true) {
    await new Promise(r => setTimeout(r, 600));
    try {
      snap = await api("/api/job?id=" + jobId + "&offset=" + offset);
    } catch (e) { break; }
    if (snap.lines && snap.lines.length) {
      offset += snap.lines.length;
      if (logEl) {
        logEl.textContent += snap.lines.join("\n") + "\n";
        logEl.scrollTop = logEl.scrollHeight;
      }
    }
    if (snap.status !== "running") break;
  }
  delete running[jobId];
  const ok = snap && snap.status === "done";
  if (stateEl && snap) {
    stateEl.className = "tag " + (ok ? "ok" : "bad");
    stateEl.textContent = ok ? ("完成 · " + snap.elapsed + "s") : (snap.status === "killed" ? "已中止" : "失败");
  }
  return {ok, status: snap && snap.status, lines: (snap && snap.lines) || [], job: jobId};
}

const TTY_TARGETS = new Set(["purge", "installer", "slim", "clean-whitelist", "optimize-whitelist", "uninstall", "main"]);
async function openTerminal(action, payload, opts) {
  if (payload && typeof payload === "object" && !opts) { opts = payload; payload = null; }
  opts = opts || {};
  const body = TTY_TARGETS.has(action) ? {target: action} : {action: action, payload: payload || {}};
  try {
    const r = await api("/api/open_terminal", {method: "POST", body});
    if (opts.log) opts.log.innerHTML = '$ ' + esc(r.cmd) + '<div class="muted">→ 终端已弹出，命令已填好，回车即执行。</div>';
    if (opts.state) opts.state.textContent = "已在终端打开";
    return r;
  } catch (e) {
    if (opts.state) opts.state.textContent = "打开终端失败";
    alert("打开终端失败：" + e.message);
    return null;
  }
}

/* ---------------- 总览 ---------------- */
function hintText(n) {
  return (n && n.ip) ? n.ip : "未连接";
}
async function loadOverview() {
  try {
    const s = await api("/api/status");
    const h = s.hardware || {};
    const cpu = s.cpu || {}, mem = s.memory || {};
    const d = (s.disks || [])[0] || {};
    $("#ver").textContent = "MoleClis " + (META.version || "");
    $("#ov-sub").textContent = [h.model, h.cpu_model, h.total_ram, h.os_version].filter(Boolean).join(" · ") +
      (s.uptime ? " · 已运行 " + s.uptime : "");
    $("#ov-health").textContent = s.health_score != null ? s.health_score : "—";
    $("#ov-healthmsg").textContent = s.health_score_msg || "";
    const cpuP = Number(cpu.usage || 0);
    $("#ov-cpu").innerHTML = cpuP.toFixed(1) + "<small>%</small>";
    const cb = $("#ov-cpubar"); cb.style.width = Math.min(cpuP, 100) + "%"; cb.className = barClass(cpuP);
    $("#ov-load").textContent = "负载 " + [cpu.load1, cpu.load5, cpu.load15].map(x => (x||0).toFixed(2)).join(" / ") +
      " · " + (cpu.core_count || cpu.logical_cpu || "?") + " 核";
    const memP = Number(mem.used_percent || 0);
    $("#ov-mem").innerHTML = memP.toFixed(0) + "<small>%</small>";
    const mb = $("#ov-membar"); mb.style.width = Math.min(memP, 100) + "%"; mb.className = barClass(memP);
    $("#ov-meminfo").textContent = fmtBytes(mem.used) + " / " + fmtBytes(mem.total) +
      (mem.swap_used ? " · swap " + fmtBytes(mem.swap_used) : "");
    const diskP = Number(d.used_percent || 0);
    $("#ov-disk").innerHTML = diskP.toFixed(0) + "<small>%</small>";
    const db = $("#ov-diskbar"); db.style.width = Math.min(diskP, 100) + "%"; db.className = barClass(diskP);
    $("#ov-diskinfo").textContent = "剩余 " + fmtBytes((d.total || 0) - (d.used || 0)) + " / " + fmtBytes(d.total);
    const nets = (s.network || []).filter(n => n.rx_rate_mbs || n.tx_rate_mbs || n.ip);
    $("#ov-net").innerHTML = nets.length ? nets.slice(0, 4).map(n =>
      `<div class="kv"><span class="k">${esc(n.name)} ${esc(hintText(n))}</span>
       <span class="v">↓ ${(n.rx_rate_mbs||0).toFixed(2)} / ↑ ${(n.tx_rate_mbs||0).toFixed(2)} MB/s</span></div>`
    ).join("") : '<div class="k">无网络数据</div>' +
      ((s.proxy && s.proxy.enabled) ? `<div class="kv"><span class="k">代理</span><span class="v">${esc(s.proxy.type)} ${esc(s.proxy.host)}</span></div>` : "");
    if (s.proxy && s.proxy.enabled) {
      $("#ov-net").innerHTML += `<div class="kv"><span class="k">代理</span><span class="v">${esc(s.proxy.type)} ${esc(s.proxy.host)}</span></div>`;
    }
    const hw = [];
    hw.push(["处理器", h.cpu_model || "—"]);
    hw.push(["内存", h.total_ram || "—"]);
    hw.push(["磁盘容量", h.disk_size || "—"]);
    hw.push(["系统", h.os_version || "—"]);
    hw.push(["进程数", s.procs != null ? s.procs : "—"]);
    if (d.purgeable) hw.push(["可清理空间", fmtBytes(d.purgeable)]);
    if (d.smart_status) hw.push(["磁盘健康", d.smart_status]);
    $("#ov-hw").innerHTML = hw.map(([k, v]) =>
      `<div class="kv"><span class="k">${esc(k)}</span><span class="v">${esc(v)}</span></div>`).join("");
  } catch (e) {
    $("#ov-sub").textContent = "读取失败：" + e.message;
  }
  loadOverviewFan();
}

let OVFAN_TS = 0;
async function loadOverviewFan() {
  const box = $("#ov-fans"), tbox = $("#ov-temp"), tag = $("#ov-fan-tag");
  if (!box || !tbox || !tag) return;
  if (Date.now() - OVFAN_TS < 15000) return;
  OVFAN_TS = Date.now();
  const fail = (cls, label, msg) => {
    tag.className = cls; tag.textContent = label;
    const html = '<div class="empty">' + msg + '</div>';
    box.innerHTML = html;
    tbox.innerHTML = html;
  };
  try {
    const d = await api("/api/fan/status");
    if (!d || !d.installed) {
      fail("tag", "fan CLI 未安装", "未检测到 fan CLI，可在「风扇控制」页安装后再查看转速。");
      return;
    }
    const s = d.status;
    if (!s) {
      fail("tag bad", "读取失败", esc(d.stderr || "SMC 读取失败"));
      return;
    }
    const fans = s.fans || [];
    const manual = fans.some(f => f.mode && f.mode !== "auto");
    tag.className = "tag " + (manual ? "warn" : "ok");
    tag.textContent = manual ? "手动控制中" : "系统自动";
    const tC = s.hotspotTempC;
    const tColor = tC == null ? "" : (tC >= 85 ? "#D9534F" : tC >= 70 ? "#E9A23B" : "");
    tbox.innerHTML = `<div class="metric"${tColor ? ` style="color:${tColor}"` : ""}>${tC != null ? tC : "—"}<small>°C</small></div>
      <div class="k">AppleSMC · ${fans.length ? fans.length + " 个可控风扇" : "无风扇数据"}</div>
      <div class="k">${s.macsFanControlRunning ? "Macs Fan Control 运行中（会争抢控制权）" : "Macs Fan Control 未运行"}</div>`;
    box.innerHTML = fans.length ? fans.map(f => {
      const pct = f.maxRpm ? Math.round((f.actualRpm / f.maxRpm) * 100) : 0;
      return `<div class="metric">${Math.round(f.actualRpm || 0)}<small>RPM</small></div>
        <div class="bar"><i class="${pct >= 85 ? "warn" : "ok"}" style="width:${Math.max(2, Math.min(pct, 100))}%"></i></div>
        <div class="k">风扇 ${f.index} · ${(f.mode && f.mode !== "auto") ? "手动 " + esc(f.mode) : "系统自动"}</div>
        <div class="k">目标 ${Math.round(f.targetRpm || 0)} · 区间 ${Math.round(f.minRpm || 0)}–${Math.round(f.maxRpm || 0)} · 占位 ${f.percent != null ? f.percent + "%" : Math.max(0, pct) + "%"}</div>`;
    }).join("") : '<div class="empty">无风扇数据</div>';
  } catch (e) {
    fail("tag bad", "读取失败", esc(e.message));
  }
}

/* ---------------- 清理 / 优化 ---------------- */
let cleanPreviewed = false, optPreviewed = false;

$("#btn-clean-preview").onclick = async () => {
  const r = await runJob("clean.preview", {}, {log: $("#clean-log"), state: $("#clean-state"), label: "清理预览"});
  cleanPreviewed = r.ok;
  $("#btn-clean-run").disabled = !r.ok;
  if (r.ok) $("#clean-state").textContent = "预览完成，可执行";
};
$("#btn-clean-run").onclick = async () => {
  if (!cleanPreviewed) return;
  if (!confirm("确认执行清理？\n\n这会永久删除上面的清单内容（不进废纸篓），可能包含废纸篓与浏览器缓存。\n此操作不可撤销。\n\nMole 要求危险动作在真实终端里确认，将为你打开终端并填好命令。")) return;
  await openTerminal("clean.run", {}, {log: $("#clean-log"), state: $("#clean-state")});
  cleanPreviewed = false;
};

$("#btn-opt-preview").onclick = async () => {
  const r = await runJob("optimize.preview", {}, {log: $("#opt-log"), state: $("#opt-state"), label: "优化预览"});
  optPreviewed = r.ok;
  $("#btn-opt-run").disabled = !r.ok;
};
$("#btn-opt-run").onclick = async () => {
  if (!optPreviewed) return;
  if (!confirm("确认执行系统优化？会刷新缓存与服务、重建数据库索引。\n\n将为你打开终端并填好命令。")) return;
  await openTerminal("optimize.run", {}, {log: $("#opt-log"), state: $("#opt-state")});
  optPreviewed = false;
};

/* ---------------- 卸载 ---------------- */
let APPS = [];
let selected = new Set();

function renderApps() {
  const q = ($("#app-search").value || "").toLowerCase().trim();
  const list = $("#app-list");
  const items = APPS.filter(a =>
    !q || String(a.name || "").toLowerCase().includes(q) || String(a.bundle_id || "").toLowerCase().includes(q));
  if (!items.length) { list.innerHTML = '<div class="empty">没有匹配的应用</div>'; return; }
  list.innerHTML = items.map((a, i) => {
    const nm = a.uninstall_name || a.name;
    const checked = selected.has(nm) ? "checked" : "";
    return `<label class="app">
      <input type="checkbox" data-name="${esc(nm)}" ${checked}>
      <span class="name">${esc(a.name)}</span>
      <span class="id">${esc(a.bundle_id || "")}</span>
      <span class="sz">${esc(a.size || "")}</span>
    </label>`;
  }).join("");
  list.querySelectorAll("input[type=checkbox]").forEach(cb => {
    cb.onchange = () => {
      if (cb.checked) selected.add(cb.dataset.name); else selected.delete(cb.dataset.name);
      updateSel();
    };
  });
  updateSel();
}
function updateSel() {
  let total = 0;
  APPS.forEach(a => { if (selected.has(a.uninstall_name || a.name)) total += parseSize(a.size); });
  $("#app-sel").textContent = "已选 " + selected.size + " 项" + (selected.size ? " · " + fmtBytes(total) : "");
  $("#btn-uni-run").disabled = selected.size === 0;
}
async function loadApps(force) {
  try {
    const r = await api("/api/apps" + (force ? "?refresh=1" : ""));
    APPS = r.apps || [];
    renderApps();
  } catch (e) {
    $("#app-list").innerHTML = '<div class="empty">加载失败：' + esc(e.message) + '</div>';
  }
}
$("#app-search").oninput = renderApps;
$("#btn-app-refresh").onclick = () => loadApps(true);
$("#btn-uni-preview").onclick = async () => {
  const apps = Array.from(selected);
  if (!apps.length) { alert("请先勾选要卸载的应用"); return null; }
  const r = await runJob("uninstall.preview", {apps}, {log: $("#uni-log"), state: null, label: "卸载预览"});
  if (r.ok) { $("#btn-uni-preview").dataset.ready = "1"; }
  return r;
};
$("#btn-uni-run").onclick = async () => {
  const apps = Array.from(selected);
  if (!apps.length) return;
  if (!$("#btn-uni-preview").dataset.ready) { alert("请先点击「预览卸载」，确认清单后再执行。"); return; }
  const withData = $("#app-withdata").checked;
  const permanent = $("#app-permanent").checked;
  const msg = "确认卸载以下 " + apps.length + " 个应用？\n\n" + apps.join("\n") +
    "\n\n" + (permanent ? "⚠️ 将直接永久删除，不进废纸篓。" : "默认移入废纸篓，可从废纸篓恢复。") +
    (withData ? "\n⚠️ 已勾选同时删除个人数据。" : "\n个人数据将保留。");
  if (!confirm(msg + "\n\nMole 禁止 agent 代按确认键，将为你打开终端并填好命令，回车即执行。")) return;
  await openTerminal("uninstall.run", {apps, with_data: withData, permanent}, {log: $("#uni-log"), state: null});
  $("#btn-uni-preview").dataset.ready = "";
  selected.clear();
};

/* ---------------- 磁盘 ---------------- */
async function analyzeDisk(path, pushState) {
  const list = $("#disk-list"), files = $("#disk-files");
  list.innerHTML = '<div class="empty">扫描中…（首次分析较大目录可能需要几十秒）</div>';
  files.innerHTML = '<div class="empty">—</div>';
  $("#disk-total").textContent = "";
  try {
    const data = await api("/api/analyze", {method: "POST", body: {path}});
    $("#disk-path").value = data.path || path;
    const entries = (data.entries || []).slice().sort((a, b) => (b.size || 0) - (a.size || 0));
    const total = data.total_size || entries.reduce((s, e) => s + (e.size || 0), 0);
    $("#disk-total").textContent = "共 " + fmtBytes(total) + " · " + (data.total_files != null ? data.total_files.toLocaleString() : "?") + " 个文件" +
      (data.scan_status && data.scan_status !== "complete" ? " · 扫描状态：" + data.scan_status : "");
    if (!entries.length) { list.innerHTML = '<div class="empty">该目录为空或不可读</div>'; return; }
    const max = entries[0].size || 1;
    list.innerHTML = entries.slice(0, 40).map(e => `
      <div class="diskrow ${e.is_dir ? "clickable" : ""}" data-path="${esc(e.path)}" data-dir="${e.is_dir ? 1 : 0}">
        <div class="nm">${e.is_dir ? "📁 " : "📄 "}${esc(e.name)}</div>
        <div class="b"><i style="width:${Math.max(2, (e.size || 0) / max * 100)}%"></i></div>
        <div class="sz2">${fmtBytes(e.size || 0)}</div>
      </div>`).join("");
    list.querySelectorAll(".diskrow").forEach(row => {
      row.onclick = () => {
        if (row.dataset.dir === "1") analyzeDisk(row.dataset.path);
      };
    });
    const lf = (data.large_files || []).slice().sort((a, b) => (b.size || 0) - (a.size || 0)).slice(0, 20);
    files.innerHTML = lf.length ? `<table><tr><th>文件</th><th style="width:100px">大小</th></tr>` +
      lf.map(f => `<tr><td style="max-width:520px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(f.path || f.name)}</td>
        <td>${fmtBytes(f.size || 0)}</td></tr>`).join("") + "</table>" : '<div class="empty">无</div>';
  } catch (e) {
    list.innerHTML = '<div class="empty">分析失败：' + esc(e.message) + '</div>';
  }
}
$("#btn-disk-go").onclick = () => analyzeDisk($("#disk-path").value);
$("#btn-disk-reveal").onclick = async () => {
  const btn = $("#btn-disk-reveal");
  const p = ($("#disk-path").value || "").trim() || HOME;
  btn.disabled = true;
  try {
    const r = await api("/api/reveal", {method: "POST", body: {path: p}});
    if (r && r.ok === false) throw new Error(r.error || "无法打开该位置");
  } catch (e) {
    alert("打开失败：" + e.message);
  } finally {
    btn.disabled = false;
  }
};
$("#disk-path").onkeydown = (e) => { if (e.key === "Enter") analyzeDisk($("#disk-path").value); };
$("#btn-disk-home").onclick = () => analyzeDisk(HOME);
$("#btn-disk-up").onclick = () => {
  const p = $("#disk-path").value || HOME;
  const up = p.replace(/\/+$/, "").split("/").slice(0, -1).join("/") || "/";
  analyzeDisk(up);
};

/* ---------------- 预览类 ---------------- */
$("#btn-purge-preview").onclick = () =>
  runJob("purge.preview", {}, {log: $("#purge-log"), state: $("#purge-state"), label: "项目产物扫描"});
$("#btn-ins-preview").onclick = () =>
  runJob("installer.preview", {}, {log: $("#ins-log"), state: $("#ins-state"), label: "安装包扫描"});
$("#btn-slim-preview").onclick = () =>
  runJob("slim.preview", {}, {log: $("#slim-log"), state: $("#slim-state"), label: "瘦身扫描"});

/* ---------------- 历史 ---------------- */
async function loadHistory() {
  const box = $("#hist-table");
  try {
    const h = await api("/api/history");
    const ss = (h.sessions || []);
    $("#hist-sub").textContent = "共 " + ss.length + " 条会话";
    if (!ss.length) { box.innerHTML = '<div class="empty">暂无清理记录</div>'; return; }
    box.innerHTML = `<table>
      <tr><th>开始时间</th><th>命令</th><th>条目</th><th>释放</th><th>动作</th><th>状态</th></tr>` +
      ss.map(s => {
        const a = s.actions || {};
        const failed = (a.failed || 0) + (s.failed_tasks || 0);
        return `<tr>
          <td>${esc(s.started_at || "—")}</td>
          <td>${esc(s.command || "—")}</td>
          <td>${s.items != null ? s.items : "—"}</td>
          <td>${esc(s.size || "—")}</td>
          <td class="k">删除 ${a.removed || 0} · 废纸篓 ${a.trashed || 0} · 跳过 ${a.skipped || 0}${failed ? " · 失败 " + failed : ""}</td>
          <td>${s.ended_at ? '<span class="tag ok">完成</span>' : '<span class="tag">未结束</span>'}</td>
        </tr>`;
      }).join("") + "</table>";
  } catch (e) {
    box.innerHTML = '<div class="empty">读取失败：' + esc(e.message) + '</div>';
  }
}
$("#btn-hist-refresh").onclick = loadHistory;

/* ---------------- 风扇控制 ---------------- */
let FANINFO = null, fanTimer = null;

function flatKV(o) {
  if (o == null) return "—";
  if (typeof o !== "object") return String(o);
  const parts = Object.keys(o).map(k => {
    const v = o[k];
    return k + "=" + (v && typeof v === "object" ? JSON.stringify(v) : String(v));
  });
  return parts.length ? parts.join(" · ") : "—";
}

function renderFanStatus(d) {
  const box = $("#fan-fans");
  if (!d || !d.installed) {
    box.innerHTML = '<div class="empty">未检测到 fan CLI，先安装 @iyowei/fan-cli。</div>';
    return;
  }
  const s = d.status;
  if (!s) {
    box.innerHTML = '<div class="empty">' + esc(d.stderr || "读取失败") + '</div>';
    return;
  }
  const fans = s.fans || [];
  box.innerHTML = fans.length ? fans.map(f => {
    const pct = f.maxRpm ? Math.round((f.actualRpm / f.maxRpm) * 100) : 0;
    const manual = f.mode && f.mode !== "auto";
    return `<div class="fanitem">
      <div class="k">风扇 ${f.index} · ${manual ? "手动 " + esc(f.mode) : "系统自动"}</div>
      <div class="rpm">${Math.round(f.actualRpm || 0)}<small>RPM</small></div>
      <div class="bar"><i class="${pct >= 85 ? "warn" : "ok"}" style="width:${Math.max(2, Math.min(pct, 100))}%"></i></div>
      <div class="sub">目标 ${Math.round(f.targetRpm || 0)} · 区间 ${Math.round(f.minRpm || 0)}–${Math.round(f.maxRpm || 0)}</div>
      <div class="sub">占位 ${f.percent != null ? f.percent + "%" : "—"}</div>
    </div>`;
  }).join("") : '<div class="empty">本机未暴露可控风扇（可能为无风扇机型或 SMC 不可读）。</div>';
  $("#fan-temp").textContent = s.hotspotTempC != null ? s.hotspotTempC + " °C" : "—";
  $("#fan-persisted").textContent = s.persisted ? flatKV(s.persisted) : "未保存预设";
  $("#fan-mfc").textContent = s.macsFanControlRunning ? "运行中（会争抢风扇控制权）" : "未运行";
  $("#fan-warn").innerHTML = (s.warnings && s.warnings.length)
    ? '<div class="hr"></div>' + s.warnings.map(w =>
        `<div class="kv"><span class="k">提示</span><span class="v">${esc(w)}</span></div>`).join("")
    : "";
  const sel = $("#fan-target");
  const cur = sel.value || "all";
  const opts = ['<option value="all">全部风扇</option>']
    .concat(fans.map(f => `<option value="${f.index}">风扇 ${f.index}</option>`)).join("");
  if (sel.innerHTML !== opts) sel.innerHTML = opts;
  sel.value = cur;
}

async function loadFanStatus() {
  try {
    renderFanStatus(await api("/api/fan/status"));
  } catch (e) {
    $("#fan-fans").innerHTML = '<div class="empty">读取失败：' + esc(e.message) + '</div>';
  }
}

async function loadFanInfo() {
  const log = $("#fan-log");
  try {
    const i = await api("/api/fan/info");
    FANINFO = i;
    if (!i.installed) {
      $("#fan-ver").textContent = "fan 未安装";
      $("#fan-ver").className = "tag bad";
      $("#fan-path").textContent = "未找到 fan 命令";
      $("#fan-daemon").textContent = "守护 未安装";
      return;
    }
    $("#fan-ver").textContent = i.version || "fan";
    $("#fan-ver").className = "tag ok";
    $("#fan-path").textContent = i.path || "—";
    $("#fan-upd").textContent = i.version || "—";
    const p = i.persist || {};
    const dt = $("#fan-daemon");
    if (!p.installed) { dt.className = "tag"; dt.textContent = "守护 未安装"; }
    else if (p.running && p.ipcReady) { dt.className = "tag ok"; dt.textContent = "守护 就绪"; }
    else if (p.running) { dt.className = "tag warn"; dt.textContent = "守护 运行中·IPC 未就绪"; }
    else { dt.className = "tag warn"; dt.textContent = "守护 已装未运行"; }
    $("#pd-state").textContent = p.state != null ? flatKV(p.state) : (p.stateError ? "读取异常：" + p.stateError : (p.installed ? "—" : "未安装"));
    $("#pd-ipc").textContent = (p.ipcReady ? "就绪" : "未就绪") + " · " + (p.socketPath || i.socket_path || "—");
    $("#pd-label").textContent = p.label || "—";
    $("#pd-plist").textContent = p.plistPath || "—";
    $("#pd-daemon").textContent = p.daemonScriptPath || "—";
    $("#pd-statepath").textContent = p.statePath || "—";
    $("#pd-log").textContent = p.logPath || "—";
    const lg = i.lang || {};
    const cur = lg.preference || "system";
    $$("#fan-lang button").forEach(b => b.classList.toggle("on", b.dataset.lang === cur));
    $("#fan-lang-cur").textContent = lg.locale
      ? "生效：" + lg.locale + "（来源 " + (lg.source || "?") + "）" : "";
  } catch (e) {
    $("#fan-ver").textContent = "读取失败";
    if (log) log.textContent = "读取 fan 信息失败：" + e.message;
  }
}

function showNeedTerm(action, payload, cmd) {
  const box = $("#fan-needterm");
  box.style.display = "block";
  box.innerHTML = `<div>该动作需要 root 权限，需在终端输入密码执行。命令：<code>${esc(cmd || "")}</code></div>
    <button class="act primary" id="btn-needterm">在终端执行</button>`;
  $("#btn-needterm").onclick = async () => {
    try {
      const r = await api("/api/open_terminal", {method: "POST", body: {fan: {action, payload}}});
      box.innerHTML = '<div>已在终端打开：<code>' + esc(r.cmd) + '</code><br>输入密码回车即可，完成后点「刷新」查看结果。</div>';
    } catch (e) {
      alert("打开终端失败：" + e.message);
    }
  };
}

async function fanAction(action, payload, opts) {
  opts = opts || {};
  const log = $("#fan-log"), box = $("#fan-needterm");
  box.style.display = "none";
  box.innerHTML = "";
  log.textContent = "» fan " + action + " …";
  let d;
  try {
    d = await api("/api/fan/action", {method: "POST", body: {action, payload: payload || {}, timeout: opts.timeout || 120}});
  } catch (e) {
    log.textContent = "执行失败：" + e.message;
    return null;
  }
  const txt = [d.stdout || "", d.stderr || ""].filter(Boolean).join("\n");
  log.textContent = txt || (d.ok ? "完成" : "失败（无输出）");
  log.scrollTop = log.scrollHeight;
  if (d.need_terminal) showNeedTerm(action, payload || {}, d.cmd);
  if (opts.after !== false) {
    await loadFanStatus();
    if (["persist-install", "persist-uninstall", "persist-sync", "auto"].indexOf(action) >= 0) loadFanInfo();
  }
  return d;
}

function fanPayload() {
  const p = {fan: $("#fan-target").value || "all"};
  if ($("#fan-fixed").checked) p.fixed = true;
  if ($("#fan-once").checked) p.once = true;
  return p;
}
function fanScopeText() {
  const sel = $("#fan-target");
  return sel.selectedOptions && sel.selectedOptions[0] ? sel.selectedOptions[0].textContent : "全部风扇";
}
function fanModeText(p) {
  return (p.fixed ? "恒定锁定" : "保底下限") + (p.once ? " · 仅本次" : " · 写入预设");
}

$("#btn-fan-refresh").onclick = () => { loadFanInfo(); loadFanStatus(); };
$("#fan-live").onchange = () => {
  if (fanTimer) { clearInterval(fanTimer); fanTimer = null; }
  if ($("#fan-live").checked) {
    fanTimer = setInterval(() => { if ($("#v-fan").classList.contains("on")) loadFanStatus(); }, 1000);
  }
};
$("#fan-range").oninput = () => { $("#fan-value").value = $("#fan-range").value + "%"; };
$("#fan-value").oninput = () => {
  const v = $("#fan-value").value.trim().replace("%", "");
  if (/^\d+$/.test(v)) $("#fan-range").value = Math.min(100, Math.max(0, parseInt(v, 10)));
};

$("#btn-fan-set").onclick = () => {
  const p = fanPayload();
  p.speed = ($("#fan-value").value || "").trim();
  if (!/^\d{1,5}%?$/.test(p.speed)) { alert("请填写转速：RPM 数字（如 3000）或百分比（如 60%）"); return; }
  if (!confirm("设定「" + fanScopeText() + "」转速为 " + p.speed + "（" + fanModeText(p) + "）？")) return;
  fanAction("set", p);
};
$("#btn-fan-min").onclick = () => {
  const p = fanPayload();
  if (!confirm("将「" + fanScopeText() + "」设为硬件最低起转转速（" + fanModeText(p) + "）？不会停转。")) return;
  fanAction("min", p);
};
$("#btn-fan-max").onclick = () => {
  const p = fanPayload();
  if (!confirm("将「" + fanScopeText() + "」拉满至最高转速？噪声会明显增大（" + fanModeText(p) + "）。")) return;
  fanAction("max", p);
};
$("#btn-fan-auto").onclick = () => {
  const p = fanPayload();
  fanAction("auto", p);
};
$("#btn-fan-apply").onclick = () => fanAction("apply", {});

$("#btn-pd-install").onclick = () => fanAction("persist-install", {});
$("#btn-pd-sync").onclick = () => fanAction("persist-sync", {});
$("#btn-pd-uninstall").onclick = () => {
  if (!confirm("卸载守护服务并切回系统自动温控？state.json 里的预设会保留。")) return;
  fanAction("persist-uninstall", {});
};
$$("#fan-lang button").forEach(b => {
  b.onclick = async () => {
    await fanAction("lang-set", {lang: b.dataset.lang}, {after: false});
    loadFanInfo();
  };
});
$("#btn-fan-check").onclick = async () => {
  const d = await fanAction("update-check", {}, {after: false, timeout: 90});
  const r = d && d.data;
  if (r && r.currentVersion) {
    $("#fan-upd").textContent = "当前 " + r.currentVersion + " · 远端 " + (r.latestVersion || "?") +
      (r.updateAvailable ? " · 可更新" : " · 已是最新") + (r.origin ? " · " + r.origin : "");
  }
};
$("#btn-fan-update").onclick = async () => {
  if (!confirm("立即更新 fan 到最新版本？更新期间风扇预设保持不变。")) return;
  const d = await fanAction("update", {}, {after: false, timeout: 300});
  if (d && d.ok) loadFanInfo();
};
$("#btn-fan-unipv").onclick = async () => {
  const d = await fanAction("uninstall-preview", {}, {after: false});
  const r = d && d.data;
  if (r && r.binName) {
    $("#fan-log").textContent = [
      "将移除命令：" + (r.packageAction && r.packageAction.binPath ? r.packageAction.binPath : "—"),
      "安装目录：" + (r.packageAction && r.packageAction.appDir ? r.packageAction.appDir : "—"),
      "配置目录：" + (r.configDir || "—") + (r.willRemoveConfig ? "（会删除）" : "（保留）"),
      "安装方式：" + (r.origin || "—"),
    ].join("\n");
  }
};
$("#btn-fan-uni").onclick = () => {
  if (!confirm("彻底卸载 fan？将移除命令本体、后台守护与配置目录。建议先「预览卸载」查看清单。")) return;
  fanAction("uninstall-run", {});
};

/* ---------------- 其他工具 ---------------- */
const CMDS = [
  ["mo", "交互式主菜单"],
  ["mo clean", "深度清理与已卸载应用残留"],
  ["mo uninstall", "卸载应用及其残留"],
  ["mo optimize", "刷新系统缓存与服务"],
  ["mo analyze", "磁盘空间浏览"],
  ["mo status", "实时系统健康看板"],
  ["mo purge", "清理项目构建产物"],
  ["mo installer", "查找并删除安装包"],
  ["mo slim", "移除通用应用里的 Intel 代码"],
  ["mo touchid", "配置终端 Touch ID 指纹提权"],
  ["mo completion", "配置命令行 Tab 自动补全"],
  ["mo update", "检查并更新 Mole"],
  ["mo update --nightly", "更新到最新开发版（仅脚本安装）"],
  ["mo remove", "从系统完全卸载 Mole"],
  ["mo --help", "查看帮助"],
  ["mo --version", "查看版本"],
];
$("#tools-cmds").innerHTML = CMDS.map(([c, d]) =>
  `<div class="kv"><span class="v" style="font-family:'SF Mono',Menlo,monospace">${esc(c)}</span>
   <span class="k" style="text-align:right;max-width:60%">${esc(d)}</span></div>`).join("");

/* ---------------- 启动 ---------------- */
let META = {};
(async function boot() {
  try {
    META = await api("/api/meta");
    HOME = META.home || "/Users";
    $("#ver").textContent = "MoleClis " + META.version;
    $("#disk-path").value = HOME;
  } catch (e) {}
  loadOverview();
  loadPortInfo();
  ensureAppInstalled();
  const h = (location.hash || "").replace("#", "");
  if (h && VIEWS.indexOf(h) >= 0) go(h);
  setInterval(() => { if ($("#v-overview").classList.contains("on")) loadOverview(); }, 5000);
})();

$("#upd-close").onclick = () => { $("#upd-mask").style.display = "none"; };
$("#btn-mole-update").onclick = async (e) => {
  e.preventDefault();
  if (running["mole-update"]) { $("#upd-mask").style.display = "flex"; return; }
  if (!confirm("检查并更新 Mole 到最新稳定版？\n\n将执行 mo update：下载并替换当前 mo 命令与 ~/.config/mole 脚本，面板本身不受影响。")) return;
  running["mole-update"] = true;
  $("#upd-mask").style.display = "flex";
  $("#upd-log").textContent = "";
  $("#upd-sub").textContent = "当前版本 " + (META.version || "?") + " · 正在检查并安装最新稳定版…";
  try {
    const r = await runJob("mole.update", {}, {log: $("#upd-log"), state: $("#upd-state"), label: "Mole 版本更新"});
    try {
      META = await api("/api/meta?refresh=1");
      $("#ver").textContent = "MoleClis " + (META.version || "");
    } catch (err) {}
    $("#upd-sub").textContent = r.ok
      ? "更新流程结束 · 当前版本 " + (META.version || "?")
      : "更新失败，请查看日志或到终端执行 mo update";
  } finally {
    delete running["mole-update"];
  }
};

$("#restart").onclick = async (e) => {
  e.preventDefault();
  if (!confirm("重启 MoleClis 面板？正在运行的任务会被中断，服务会在约 2 秒后恢复。")) return;
  try { await api("/api/restart", {method: "POST", body: {}}); } catch (err) {}
  const box = document.createElement("div");
  box.style.cssText = "position:fixed;inset:0;z-index:300;display:flex;align-items:center;justify-content:center;background:rgba(18,20,16,.72);color:#f2f3ef;font-size:14px;letter-spacing:.2px";
  box.textContent = "面板重启中…";
  document.body.appendChild(box);
  let tries = 0;
  const timer = setInterval(async () => {
    tries += 1;
    try {
      const r = await fetch("/api/ping", {cache: "no-store"});
      if (r.ok) { clearInterval(timer); location.reload(); return; }
    } catch (err) {}
    if (tries > 40) { clearInterval(timer); box.textContent = "重启超时，请到终端运行 ./start-panel.sh"; }
  }, 500);
};

$("#quit").onclick = async (e) => {
  e.preventDefault();
  if (!confirm("退出 MoleClis 面板？正在运行的任务会被中断。")) return;
  try { await api("/api/shutdown", {method: "POST", body: {}}); } catch (err) {}
  document.body.innerHTML = '<div style="margin:auto;color:#6e6e73">面板已退出，可关闭此窗口。</div>';
};

/* ---------------- 轻提示 ---------------- */
function toast(msg, ms) {
  let el = document.getElementById("mc-toast");
  if (!el) {
    el = document.createElement("div");
    el.id = "mc-toast";
    el.style.cssText = "position:fixed;left:50%;bottom:28px;transform:translateX(-50%);background:#1B2211;color:#f2f3ef;border:1px solid #3A4230;border-radius:10px;padding:10px 16px;font-size:13px;line-height:1.5;max-width:72vw;z-index:600;box-shadow:0 10px 28px rgba(0,0,0,.32);opacity:0;transition:opacity .2s";
    document.body.appendChild(el);
  }
  el.textContent = msg;
  el.style.opacity = "1";
  clearTimeout(el._hide);
  el._hide = setTimeout(() => { el.style.opacity = "0"; }, ms || 3600);
}

/* ---------------- 面板端口 ---------------- */
const PORTINFO = {cur: 0};

async function loadPortInfo() {
  try {
    const r = await api("/api/port");
    PORTINFO.cur = r.current;
    const now = $("#port-now");
    if (now) now.textContent = r.current;
    const box = $("#port-input");
    if (box && !box.value.trim()) box.value = r.current;
    const hint = $("#port-hint");
    if (hint) hint.textContent = "当前 " + r.current + " · 默认 " + r.default + " · 可选范围 " + r.min + "-" + r.max + "。端口保存在 ~/Library/Application Support/MolePanel/settings.json，下次启动自动沿用；切换后面板会重启一次并自动跳到新地址。";
  } catch (e) {}
}

function probePort(port) {
  return fetch("http://127.0.0.1:" + port + "/api/ping", {mode: "no-cors", cache: "no-store"})
    .then(() => true).catch(() => false);
}

$("#port-save").onclick = async () => {
  const raw = ($("#port-input").value || "").trim();
  const p = parseInt(raw, 10);
  if (!p || p < 1024 || p > 65535) { toast("端口需在 1024-65535 之间"); return; }
  if (p === PORTINFO.cur) { toast("这已经是当前端口"); return; }
  if (!confirm("把面板端口切换为 " + p + " 并重启一次？正在运行的任务会被中断。")) return;
  const btn = $("#port-save");
  btn.disabled = true;
  try {
    await api("/api/port", {method: "POST", body: {port: p}});
  } catch (e) {
    btn.disabled = false;
    toast("切换失败：" + e.message);
    return;
  }
  const box = document.createElement("div");
  box.style.cssText = "position:fixed;inset:0;z-index:300;display:flex;align-items:center;justify-content:center;background:rgba(18,20,16,.72);color:#f2f3ef;font-size:14px;letter-spacing:.2px";
  box.textContent = "面板重启中，正在切换到端口 " + p + " …";
  document.body.appendChild(box);
  let tries = 0;
  const timer = setInterval(async () => {
    tries += 1;
    if (await probePort(p)) {
      clearInterval(timer);
      location.replace("http://127.0.0.1:" + p + "/#tools");
      return;
    }
    if (tries > 60) {
      clearInterval(timer);
      box.textContent = "切换超时，请手动打开 http://127.0.0.1:" + p + "/";
    }
  }, 500);
};

/* ---------------- 桌面应用 ---------------- */
function applyAppStatus(r) {
  if (!r) return;
  const st = $("#app-state"), info = $("#app-path");
  if (r.installed) {
    if (st) st.textContent = "已安装";
    if (info) info.textContent = "位置：" + r.path + "（可在启动台或聚焦搜索「MoleClis」打开）";
  } else if (r.state === "running") {
    if (st) st.textContent = "安装中…";
  } else if (r.state === "failed") {
    if (st) st.textContent = "安装失败";
    if (info) info.textContent = r.message || "安装失败，可点右侧按钮重试。";
  } else {
    if (st) st.textContent = "未安装";
  }
}

async function loadAppInfo(render) {
  try {
    const r = await api("/api/app/status");
    if (render !== false) applyAppStatus(r);
    return r;
  } catch (e) { return null; }
}

async function ensureAppInstalled() {
  const r = await loadAppInfo(true);
  if (!r || r.installed) return;
  try { await api("/api/app/install", {method: "POST", body: {}}); } catch (e) {}
  let tries = 0;
  const timer = setInterval(async () => {
    tries += 1;
    const s = await loadAppInfo(true);
    if (!s) return;
    if (s.installed) {
      clearInterval(timer);
      toast("MoleClis 已安装到应用程序，可从启动台直接打开。");
      return;
    }
    if (s.state === "failed") {
      clearInterval(timer);
      toast("安装到应用程序失败：" + (s.message || "未知原因"));
      return;
    }
    if (tries > 60) clearInterval(timer);
  }, 1000);
  toast("正在把面板安装到应用程序（~/Applications/MoleClis.app）…");
}

$("#app-install").onclick = async () => {
  const btn = $("#app-install");
  btn.disabled = true;
  try {
    await api("/api/app/install", {method: "POST", body: {force: true}});
  } catch (e) {
    btn.disabled = false;
    toast("安装失败：" + e.message);
    return;
  }
  let tries = 0;
  const timer = setInterval(async () => {
    tries += 1;
    const s = await loadAppInfo(true);
    if (!s) return;
    if (s.installed && s.state !== "running") {
      clearInterval(timer);
      btn.disabled = false;
      toast("已安装到应用程序：" + s.path);
    } else if (s.state === "failed") {
      clearInterval(timer);
      btn.disabled = false;
      toast("安装失败：" + (s.message || "未知原因"));
    } else if (tries > 90) {
      clearInterval(timer);
      btn.disabled = false;
    }
  }, 1000);
};
</script>
</body>
</html>
"""


# ---------------------------------------------------------------- 启动

def port_in_use(port):
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("127.0.0.1", port))
        return False
    except OSError:
        return True
    finally:
        s.close()


# ---------------------------------------------------------------- 设置与端口

def valid_port(p):
    try:
        p = int(p)
    except Exception:
        return False
    return PORT_MIN <= p <= PORT_MAX


def load_settings():
    try:
        with open(SETTINGS_FILE, "r") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_settings(patch):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        data = load_settings()
        data.update(patch or {})
        with open(SETTINGS_FILE, "w") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        try:
            os.chmod(SETTINGS_FILE, 0o600)
        except Exception:
            pass
        return data
    except Exception:
        return None


def configured_port():
    p = load_settings().get("port")
    return int(p) if valid_port(p) else DEFAULT_PORT


def port_status(current):
    return {
        "current": current,
        "configured": configured_port(),
        "default": DEFAULT_PORT,
        "min": PORT_MIN,
        "max": PORT_MAX,
    }


def spawn_restart(port):
    """脱离当前会话重启面板，可指定新端口。"""
    script = os.path.abspath(__file__)
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
    except Exception:
        pass
    logf = os.path.join(STATE_DIR, "panel.log")
    inner = "sleep 1; cd %s && exec %s %s --no-open --port %d >> %s 2>&1" % (
        shlex.quote(os.path.dirname(script) or HOME),
        shlex.quote(sys.executable),
        shlex.quote(script),
        int(port),
        shlex.quote(logf),
    )
    subprocess.Popen(
        ["/bin/sh", "-c", inner],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def ask_port_dialog(busy_port):
    """端口被占用时弹原生对话框，让用户自己填一个端口。取消返回 None。"""
    for _ in range(3):
        msg = "端口 %d 已被占用。\\n请输入要使用的端口（%d-%d）：" % (busy_port, PORT_MIN, PORT_MAX)
        script = (
            'display dialog "%s" default answer "%d" with title "MoleClis 面板" '
            'buttons {"退出", "使用此端口"} default button "使用此端口" with icon note'
        ) % (msg, DEFAULT_PORT)
        try:
            out = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, text=True, timeout=300,
            )
        except Exception:
            return None
        if out.returncode != 0:
            return None
        raw = out.stdout or ""
        val = raw.split("text returned:", 1)[1] if "text returned:" in raw else ""
        val = re.sub(r"\D", "", val)
        if not val:
            continue
        p = int(val)
        if not valid_port(p) or p == busy_port or port_in_use(p):
            busy_port = p if valid_port(p) else busy_port
            continue
        return p
    return None


# ---------------------------------------------------------------- 装成 macOS 应用

def find_logo():
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in (os.path.join(here, "logo.svg"),
                 os.path.join(os.path.dirname(here), "logo.svg")):
        if os.path.isfile(cand):
            return cand
    return None


def app_bundle_paths():
    return [os.path.join(base, APP_BUNDLE_NAME) for base in APP_DIRS]


def app_installed_path():
    for bundle in app_bundle_paths():
        if os.path.isfile(os.path.join(bundle, "Contents", "MacOS", "MoleClis")):
            return bundle
    return ""


def make_icns(logo_path, out_icns):
    """logo.svg → 多尺寸 png → AppIcon.icns。失败返回 False，不影响主流程。"""
    chrome = chrome_binary()
    sips = "/usr/bin/sips"
    iconutil = "/usr/bin/iconutil"
    if not os.path.isfile(sips) or not os.path.isfile(iconutil):
        return False
    work = os.path.join(STATE_DIR, "appicon")
    try:
        shutil.rmtree(work, ignore_errors=True)
        iconset = os.path.join(work, "AppIcon.iconset")
        os.makedirs(iconset, exist_ok=True)
        html = os.path.join(work, "logo.html")
        with open(html, "w") as f:
            f.write(
                '<!DOCTYPE html><html><head><meta charset="utf-8">'
                '<style>html,body{margin:0;padding:0;background:transparent}'
                'img{width:1024px;height:1024px;display:block}</style></head>'
                '<body><img src="file://%s"></body></html>' % quote(logo_path)
            )
        png = os.path.join(work, "logo1024.png")
        ok = False
        if chrome:
            subprocess.run(
                [chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                 "--no-first-run", "--no-default-browser-check",
                 "--user-data-dir=" + os.path.join(work, "chrome-profile"),
                 "--default-background-color=00000000",
                 "--force-device-scale-factor=1", "--window-size=1024,1024",
                 "--screenshot=" + png, "file://" + quote(html)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120,
            )
            ok = os.path.isfile(png) and os.path.getsize(png) > 1024
        if not ok:
            # 没有 Chrome 时用系统快速预览兜底渲染
            try:
                subprocess.run(
                    ["/usr/bin/qlmanage", "-t", "-s", "1024", "-o", work, logo_path],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=25,
                )
            except Exception:
                pass
            cand = os.path.join(work, os.path.basename(logo_path) + ".png")
            if os.path.isfile(cand) and os.path.getsize(cand) > 1024:
                shutil.copy2(cand, png)
                ok = True
        if not ok:
            return False
        specs = [
            (16, "icon_16x16.png"), (32, "icon_16x16@2x.png"),
            (32, "icon_32x32.png"), (64, "icon_32x32@2x.png"),
            (128, "icon_128x128.png"), (256, "icon_128x128@2x.png"),
            (256, "icon_256x256.png"), (512, "icon_256x256@2x.png"),
            (512, "icon_512x512.png"), (1024, "icon_512x512@2x.png"),
        ]
        for size, name in specs:
            subprocess.run(
                [sips, "-z", str(size), str(size), png, "--out", os.path.join(iconset, name)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
            )
        subprocess.run(
            [iconutil, "-c", "icns", iconset, "-o", out_icns],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120,
        )
        return os.path.isfile(out_icns) and os.path.getsize(out_icns) > 1024
    except Exception:
        return False
    finally:
        shutil.rmtree(os.path.join(work, "chrome-profile"), ignore_errors=True)


INFO_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key><string>MoleClis</string>
    <key>CFBundleDisplayName</key><string>MoleClis 面板</string>
    <key>CFBundleIdentifier</key><string>%(bundle_id)s</string>
    <key>CFBundleVersion</key><string>%(version)s</string>
    <key>CFBundleShortVersionString</key><string>%(version)s</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleExecutable</key><string>MoleClis</string>
    %(icon_key)s<key>LSMinimumSystemVersion</key><string>11.0</string>
    <key>NSHighResolutionCapable</key><true/>
    <key>LSApplicationCategoryType</key><string>public.app-category.developer-tools</string>
</dict>
</plist>
"""

LAUNCHER = """#!/bin/sh
# MoleClis 面板启动器 —— 由面板自动生成，请勿手改。
PY="%(py)s"
SCRIPT="%(script)s"
LOG="$HOME/Library/Application Support/MolePanel/panel.log"
mkdir -p "$(dirname "$LOG")"
if [ ! -f "$SCRIPT" ]; then
    osascript -e 'display dialog "找不到 mole_panel.py，请重新运行安装脚本。" buttons {"好"} with title "MoleClis 面板"' >/dev/null 2>&1
    exit 1
fi
if [ ! -x "$PY" ]; then
    for c in /usr/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
        if [ -x "$c" ]; then PY="$c"; break; fi
    done
fi
if [ ! -x "$PY" ]; then PY="$(command -v python3 2>/dev/null)"; fi
if [ ! -x "$PY" ]; then
    osascript -e 'display dialog "未找到 python3，请先安装 Xcode 命令行工具（xcode-select --install）后重试。" buttons {"好"} with title "MoleClis 面板"' >/dev/null 2>&1
    exit 1
fi
cd "$(dirname "$SCRIPT")" || exit 1
exec "$PY" "$SCRIPT" >> "$LOG" 2>&1
"""


def install_mac_app(force=False):
    """把面板装成 ~/Applications/MoleClis.app，图标取 logo.svg。"""
    script = os.path.abspath(__file__)
    logo = find_logo()
    last_err = ""
    for base in APP_DIRS:
        try:
            os.makedirs(base, exist_ok=True)
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
            continue
        bundle = os.path.join(base, APP_BUNDLE_NAME)
        marker = os.path.join(bundle, "Contents", "Resources", "source.txt")
        if os.path.isdir(bundle) and not force:
            try:
                with open(marker, "r") as f:
                    same_src = f.read().strip() == script
            except Exception:
                same_src = False
            if same_src and os.path.isfile(os.path.join(bundle, "Contents", "MacOS", "MoleClis")):
                return {"installed": True, "path": bundle, "already": True,
                        "icon": os.path.isfile(os.path.join(bundle, "Contents", "Resources", "AppIcon.icns"))}
        try:
            if os.path.isdir(bundle):
                shutil.rmtree(bundle, ignore_errors=True)
            macos = os.path.join(bundle, "Contents", "MacOS")
            res = os.path.join(bundle, "Contents", "Resources")
            os.makedirs(macos, exist_ok=True)
            os.makedirs(res, exist_ok=True)

            icon_ok = False
            if logo:
                shutil.copy2(logo, os.path.join(res, "logo.svg"))
                icon_ok = make_icns(logo, os.path.join(res, "AppIcon.icns"))
            icon_key = "<key>CFBundleIconFile</key><string>AppIcon</string>\n    " if icon_ok else ""
            version = (get_meta(False).get("version") or "1.0").replace(" ", "") or "1.0"
            with open(os.path.join(bundle, "Contents", "Info.plist"), "w") as f:
                f.write(INFO_PLIST % {"bundle_id": APP_BUNDLE_ID, "version": version, "icon_key": icon_key})
            launcher = os.path.join(macos, "MoleClis")
            with open(launcher, "w") as f:
                f.write(LAUNCHER % {"py": sys.executable or "/usr/bin/python3", "script": script})
            os.chmod(launcher, 0o755)
            with open(marker, "w") as f:
                f.write(script)
            return {"installed": True, "path": bundle, "already": False, "icon": icon_ok}
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
            continue
    return {"installed": False, "error": last_err or "无可写入的应用程序目录"}


def _install_worker(force):
    try:
        res = install_mac_app(force=force)
    except Exception as exc:  # noqa: BLE001
        res = {"installed": False, "error": str(exc)}
    with APP_LOCK:
        if res.get("installed"):
            APP_STATE.update({
                "state": "done",
                "message": ("已安装到应用程序：" if not res.get("already") else "已在应用程序中：") + res.get("path", ""),
                "path": res.get("path", ""),
                "icon": bool(res.get("icon")),
            })
        else:
            APP_STATE.update({"state": "failed", "message": res.get("error") or "安装失败"})


def auto_install_app(force=False):
    """后台把面板装进应用程序；已装好则直接返回。"""
    with APP_LOCK:
        if not force and APP_STATE["state"] in ("running", "done"):
            return dict(APP_STATE)
        APP_STATE.update({"state": "running", "message": "正在安装到应用程序…"})
    threading.Thread(target=_install_worker, args=(force,), daemon=True).start()
    return dict(APP_STATE)


def app_status():
    with APP_LOCK:
        st = dict(APP_STATE)
    path = app_installed_path()
    icns = os.path.join(path, "Contents", "Resources", "AppIcon.icns") if path else ""
    return {
        "installed": bool(path),
        "path": path or st.get("path") or "",
        "state": st.get("state") or "idle",
        "message": st.get("message") or "",
        "icon": bool(icns and os.path.isfile(icns)),
        "bundle_id": APP_BUNDLE_ID,
    }


def chrome_binary():
    cands = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        os.path.join(HOME, "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    ]
    for c in cands:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def open_window(url):
    chrome = chrome_binary()
    if chrome:
        try:
            subprocess.Popen(
                [chrome, "--app=" + url, "--window-size=1320,900"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except Exception:
            pass
    subprocess.Popen(["open", url])


def main():
    args = sys.argv[1:]
    port = configured_port()
    auto_open = "--no-open" not in args
    if "--port" in args:
        try:
            port = int(args[args.index("--port") + 1])
        except Exception:
            pass

    if MO is None:
        print("未找到 mo 命令。请先安装 Mole：", file=sys.stderr)
        print("  curl -fsSL https://raw.githubusercontent.com/tw93/mole/main/install.sh | bash", file=sys.stderr)
        sys.exit(1)

    try:
        os.makedirs(STATE_DIR, exist_ok=True)
    except Exception:
        pass

    # 已有实例在跑：直接唤醒，不再起新服务
    if port_in_use(port):
        try:
            with open(SESSION_FILE, "r") as f:
                st = json.load(f)
            if st.get("port") == port:
                if auto_open:
                    open_window("http://127.0.0.1:%d" % port)
                print("面板已在运行：http://127.0.0.1:%d" % port)
                return
        except Exception:
            pass
        if auto_open:
            # 交互式启动遇到端口占用：弹窗让用户自己选端口
            chosen = ask_port_dialog(port)
            if not chosen:
                print("端口 %d 已被占用，未选择新端口，已退出。" % port, file=sys.stderr)
                sys.exit(1)
            port = chosen
            save_settings({"port": port})
            print("已切换到端口 %d" % port)
        else:
            # 后台重启：不弹窗，自动顺延
            for p in range(port + 1, port + 20):
                if not port_in_use(p):
                    port = p
                    break

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = "http://127.0.0.1:%d" % port

    try:
        with open(SESSION_FILE, "w") as f:
            json.dump({"port": port, "token": TOKEN, "pid": os.getpid(), "at": time.time()}, f)
        os.chmod(SESSION_FILE, 0o600)
    except Exception:
        pass

    print("%s 已启动：%s" % (APP_TITLE, url))
    print("Mole: %s" % MO)
    print("按 Ctrl+C 停止服务")

    warm_cache()
    if auto_open:
        threading.Timer(0.6, lambda: open_window(url)).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        try:
            os.remove(SESSION_FILE)
        except Exception:
            pass


if __name__ == "__main__":
    main()
