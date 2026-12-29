import ctypes
import hashlib
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.environ.get("LLM_ENDPOINT_CONFIG") or os.path.join(HERE, "config.json")
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
SPAWN = {"creationflags": CREATE_NO_WINDOW} if os.name == "nt" else {}

with open(CONFIG_PATH, encoding="utf-8") as fh:
    CONFIG = json.load(fh)


def _expand(path):
    return os.path.expandvars(os.path.expanduser(path))


BACKEND_CFG = CONFIG["backend"]
BACKEND_CFG["exe"] = _expand(BACKEND_CFG["exe"])
BACKEND_CFG["model_path"] = _expand(BACKEND_CFG["model_path"])
BACKEND_CFG["path_prepend"] = [_expand(p) for p in (BACKEND_CFG.get("path_prepend") or [])]
LISTEN = CONFIG["listen"]
LOG_DIR = os.path.join(HERE, "logs")
LOG_PATH = os.path.join(LOG_DIR, "llama-server.log")
SHIM_LOG = os.path.join(LOG_DIR, "shim.log")

os.makedirs(LOG_DIR, exist_ok=True)


def log(message):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + message
    try:
        if os.path.exists(SHIM_LOG) and os.path.getsize(SHIM_LOG) > 2_000_000:
            os.replace(SHIM_LOG, SHIM_LOG + ".1")
        with open(SHIM_LOG, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
    print(line, flush=True)


ECHO_STARTS = (
    "i cannot", "i can't", "i'm sorry", "sorry,", "as an ai", "here is", "here's",
    "sure,", "certainly", "compaction:", "compact message", "compacted summary", "task:", "input:",
    "<chat>", "<input>", "<call>", "<tool", "the user's message appears",
)
LABEL_ONLY = re.compile(r"^(summary|compacted|result|output|answer)\s*[:=]\s*$", re.I)
FENCE = re.compile(r"^```[a-zA-Z0-9_-]*\s*$")
ID_PREFIX = re.compile(r"^\d+(?:\+\d+)?\|\s*")
CLIPPED = "(not summarized: zoom it)"


def squash(text):
    return re.sub(r"\s+", " ", text).strip()


def copied_share(text, prompt_text, width=4):
    words = re.findall(r"\w+", text.lower())
    if len(words) < width:
        return 0.0
    hay = " " + " ".join(re.findall(r"\w+", prompt_text.lower())) + " "
    grams = [" " + " ".join(words[i:i + width]) + " " for i in range(len(words) - width + 1)]
    if not grams:
        return 0.0
    return sum(1 for gram in grams if gram in hay) / float(len(grams))


def longest_run(text, hay, floor=40, step=20):
    flat = squash(text).lower()
    source = squash(hay).lower()
    best = 0
    for start in range(0, max(0, len(flat) - floor), step):
        window = flat[start:start + floor]
        if not window or window not in source:
            continue
        end = start + floor
        while end < len(flat) and flat[start:end + 1] in source:
            end += 1
        best = max(best, end - start)
    return best


def fit_budget(text, max_bytes):
    if len(text.encode("utf-8")) <= max_bytes:
        return text, None
    if len(text.encode("utf-8")) > max_bytes * 2:
        return None, "too verbose"
    head = text.encode("utf-8")[: max_bytes - 4].decode("utf-8", "ignore")
    for pattern in (r"[.!?]\s", r"[,;:]\s", r"\s"):
        hits = list(re.finditer(pattern, head))
        if hits:
            return head[: hits[-1].start()].rstrip() + "\u2026", "cut at budget"
    return None, "too verbose"


def normalize(raw, prompt_text, cfg, source=""):
    max_bytes = int(cfg.get("max_bytes", 640))
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n").replace("```", "\n").strip()
    lines = [squash(line) for line in text.split("\n")]
    lines = [line for line in lines if line and not LABEL_ONLY.match(line) and not FENCE.match(line)]
    if not lines:
        return None, "empty"
    joined = squash(" ".join(lines))
    lowered = joined.lower()
    if any(lowered.startswith(start) for start in ECHO_STARTS):
        return None, "echoes the instruction"
    body = ID_PREFIX.sub("", joined).strip()
    if len(body.encode("utf-8")) < 12:
        return None, "too short to be a summary"
    if len(prompt_text) > 4000 and len(joined.encode("utf-8")) < 60:
        return None, "collapsed to a fragment"
    if len(body) >= 20:
        material = source or prompt_text
        size = len(material.encode("utf-8"))
        ratio = len(body.encode("utf-8")) / float(size or 1)
        share = copied_share(body, material)
        run = longest_run(body, material) if source else 0
        if run >= int(cfg.get("copy_run", 200)) or (ratio >= 0.7 and share >= float(cfg.get("copy_share", 0.6))):
            return None, "copied from the input"
    return fit_budget(body, max_bytes)


INPUT_BLOCK = re.compile(r"<input>\s*\n?(.*?)\n?\s*</input>", re.S)
VIEW_LINE = re.compile(r"^\d+(?:\+\d+)?\|(.*)$")
CHAT_BLOCK = re.compile(r"<chat>.*?</chat>", re.S)
TASK_START = re.compile(r"Compaction: (?:compress message|merge lines)")


def task_at(body):
    matches = list(TASK_START.finditer(body))
    return matches[-1].start() if matches else -1


def text_of(message):
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part.get("text") or "" for part in content if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


def text_only(content):
    if isinstance(content, str):
        if not content.lstrip().startswith("["):
            return None
        try:
            parts = json.loads(content)
        except Exception:
            return None
    elif isinstance(content, list):
        parts = content
    else:
        return None
    if not isinstance(parts, list) or not parts:
        return None
    texts = []
    for part in parts:
        if not isinstance(part, dict) or part.get("type") not in (None, "text", "input_text"):
            return None
        if not isinstance(part.get("text"), str):
            return None
        texts.append(part["text"])
    return "".join(texts)


def unwrap_content(payload):
    changed = 0
    for message in payload.get("messages") or []:
        content = message.get("content")
        if isinstance(content, str):
            continue
        flattened = text_only(content)
        if not isinstance(flattened, str):
            continue
        message["content"] = flattened
        changed += 1
    return changed


COMPACT_NOTE = ("\n\nFor this reply: write the summary as a new sentence in your own words.\n"
                "Never repeat or continue the input's wording. Stop well before 400 characters.\n")
VIEW_NOTE = "<chat>\n(view omitted for this compaction; the input block below is the material)\n</chat>"


def reshape_view(payload, cfg):
    messages = payload.get("messages") or []
    replacement = cfg.get("system")
    if messages and isinstance(messages[0], dict) and messages[0].get("role") == "system":
        content = messages[0].get("content")
        if isinstance(replacement, str) and replacement:
            messages[0]["content"] = replacement
        elif isinstance(content, str) and COMPACT_NOTE not in content:
            messages[0]["content"] = content + COMPACT_NOTE
    elif isinstance(replacement, str) and replacement:
        messages.insert(0, {"role": "system", "content": replacement})
    dropped = 0
    for message in messages[1:]:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str) and "<chat>" in content:
            reshaped = CHAT_BLOCK.sub(VIEW_NOTE, content)
            dropped += len(content) - len(reshaped)
            message["content"] = reshaped
    return dropped


def input_source(text):
    cut = task_at(text)
    region = text[cut:] if cut >= 0 else text
    blocks = list(INPUT_BLOCK.finditer(region))
    return blocks[-1].group(1) if blocks else ""


def prompt_text(payload):
    return " ".join(text_of(m) for m in payload.get("messages") or [])


def fastpath(task, cfg):
    max_bytes = int(cfg.get("max_bytes", 640))
    cut = task_at(task)
    region = task[cut:] if cut >= 0 else (task or "")
    blocks = list(INPUT_BLOCK.finditer(region))
    if not blocks:
        return None, "no input block"
    source = blocks[-1].group(1)
    if "[image " in source or "(not summarized yet" in source:
        return None, "needs a model"
    lines = [squash(line) for line in source.splitlines()]
    texts = []
    for line in lines:
        if not line:
            continue
        match = VIEW_LINE.match(line)
        texts.append((match.group(1) if match else line).strip())
    texts = [text for text in texts if text]
    if not texts:
        return None, "nothing to summarize"
    joined = "; ".join(texts)
    if joined[0] in "{[<`" or "<call>" in joined or "</" in joined:
        return None, "raw payload"
    lowered = joined.lower()
    if any(lowered.startswith(start) for start in ECHO_STARTS):
        return None, "echoes the instruction"
    if len(joined.encode("utf-8")) < 12:
        return None, "too short"
    if len(joined.encode("utf-8")) > max_bytes:
        return None, "over budget"
    return joined, "identity" if len(texts) == 1 else "joined %d lines" % len(texts)


def fallback_line(task, cfg):
    """One line from the input's start, for when the model's answer can't be used.

    Shrinks the source so the plugin still accepts it in place of a summary.
    """
    max_bytes = int(cfg.get("max_bytes", 640))
    cut = task_at(task)
    region = task[cut:] if cut >= 0 else (task or "")
    blocks = list(INPUT_BLOCK.finditer(region))
    if not blocks:
        return None, "no input block"
    source = blocks[-1].group(1)
    texts = []
    for line in source.splitlines():
        line = squash(line)
        if not line:
            continue
        match = VIEW_LINE.match(line)
        texts.append(ID_PREFIX.sub("", (match.group(1) if match else line)).strip())
    texts = [text for text in texts if text]
    if not texts:
        return None, "nothing to summarize"
    joined = squash("; ".join(texts))
    if len(joined.encode("utf-8")) < 12:
        return None, "too short"
    if joined.startswith(CLIPPED):
        joined = joined[len(CLIPPED) :].lstrip()
    budget = min(max_bytes, max(48, int(len(source.encode("utf-8")) * 0.75)))
    marker = CLIPPED + " "
    budget = max(int(cfg.get("min_fallback_bytes", 64)), budget - len(marker.encode("utf-8")))
    if len(joined.encode("utf-8")) <= budget:
        return marker + joined, "fallback"
    head = joined.encode("utf-8")[: budget - 4].decode("utf-8", "ignore")
    for pattern in (r"[.!?;]\s", r",\s", r"\s"):
        hits = list(re.finditer(pattern, head))
        if hits:
            return marker + head[: hits[-1].start()].rstrip(" ,;:") + "\u2026", "fallback"
    return marker + head.rstrip() + "\u2026", "fallback"


REFUSALS = {}
REFUSAL_TTL = 900
REFUSAL_MAX = 128


def body_key(body):
    return hashlib.sha1(body or b"").hexdigest()


def refusal_get(key):
    hit = REFUSALS.get(key)
    if not hit:
        return None
    reason, at = hit
    if time.time() - at > REFUSAL_TTL:
        REFUSALS.pop(key, None)
        return None
    return reason


def refusal_put(key, reason):
    if len(REFUSALS) >= REFUSAL_MAX:
        REFUSALS.clear()
    REFUSALS[key] = (reason, time.time())


def port_listening(host, port, timeout=0.4):
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def port_bindable(host, port):
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((host, int(port)))
            return True
        except OSError:
            return False


def list_models(host, port, timeout=3):
    conn = None
    try:
        conn = http.client.HTTPConnection(host, int(port), timeout=timeout)
        conn.request("GET", "/v1/models")
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status != 200:
            return None
        payload = json.loads(raw)
        return [str(item.get("id")) for item in (payload.get("data") or [])
                if isinstance(item, dict) and item.get("id")]
    except Exception:
        return None
    finally:
        if conn is not None:
            conn.close()


MIB = 1024 * 1024
if os.name == "nt":
    class _MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]


class MemoryGuardError(RuntimeError):
    pass


def memory_status():
    if os.name == "nt":
        stat = _MemoryStatusEx()
        stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            raise OSError("GlobalMemoryStatusEx failed")
        return {
            "ram_avail_mb": int(stat.ullAvailPhys // MIB),
            "ram_total_mb": int(stat.ullTotalPhys // MIB),
            "commit_avail_mb": int(stat.ullAvailPageFile // MIB),
            "commit_total_mb": int(stat.ullTotalPageFile // MIB),
        }
    info = {}
    try:
        with open("/proc/meminfo", encoding="ascii", errors="replace") as fh:
            for line in fh:
                name, _, rest = line.partition(":")
                parts = rest.split()
                if parts and parts[0].isdigit():
                    info[name] = int(parts[0])
    except OSError:
        pass
    if "MemTotal" in info:
        commit_total = info.get("CommitLimit", 0) // 1024
        return {
            "ram_avail_mb": info.get("MemAvailable", info.get("MemFree", 0)) // 1024,
            "ram_total_mb": info["MemTotal"] // 1024,
            "commit_avail_mb": max(0, commit_total - info.get("Committed_AS", 0) // 1024),
            "commit_total_mb": commit_total,
        }
    page = os.sysconf("SC_PAGE_SIZE")
    total = int(os.sysconf("SC_PHYS_PAGES") * page // MIB)
    avail = int(os.sysconf("SC_AVPHYS_PAGES") * page // MIB)
    return {"ram_avail_mb": avail, "ram_total_mb": total,
            "commit_avail_mb": avail, "commit_total_mb": total}


def memory_guard_settings():
    g = CONFIG.get("memory_guard") or {}
    return {
        "enabled": bool(g.get("enabled", True)),
        "min_free_mb": int(g.get("min_free_mb", 2560)),
        "min_commit_mb": int(g.get("min_commit_mb", 8192)),
        "unload_below_free_mb": int(g.get("unload_below_free_mb", 512)),
        "unload_below_commit_mb": int(g.get("unload_below_commit_mb", 1536)),
        "cooldown_s": int(g.get("cooldown_s", 60)),
    }


def backend_command(port=None):
    b = BACKEND_CFG
    if port is None:
        port = b["port"]
    cmd = [
        b["exe"],
        "-m", b["model_path"],
        "--alias", b["alias"],
        "--host", b["host"],
        "--port", str(port),
        "-ngl", str(b["gpu_layers"]),
        "-c", str(b["context"]),
        "-np", str(b["parallel"]),
        "-fa", str(b.get("flash_attn", "on")),
        "-ctk", b["kv_cache_type"],
        "-ctv", b["kv_cache_type"],
        "-t", str(b["threads"]),
        "--jinja",
        "--no-webui",
    ]
    cmd.extend(b.get("extra_args") or [])
    if b.get("batch"):
        cmd.extend(["-b", str(b["batch"])])
    if b.get("ubatch"):
        cmd.extend(["-ub", str(b["ubatch"])])
    if b.get("kv_unified"):
        cmd.append("-kvu")
    if b.get("cache_ram_mb") is not None:
        cmd.extend(["--cache-ram", str(int(b["cache_ram_mb"]))])
    if b.get("no_context_shift"):
        cmd.append("--no-context-shift")
    if b.get("cache_reuse"):
        cmd.extend(["--cache-reuse", str(b["cache_reuse"])])
    return [str(part) for part in cmd]


class Backend:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.inflight = 0
        self.last_used = time.time()
        self.started_at = None
        self.ready_at = None
        self.starts = 0
        self.last_error = None
        self.bound_port = None
        self.blocked_until = 0.0

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def port_number(self):
        return int(self.bound_port or BACKEND_CFG["port"])

    def healthy(self):
        port = self.port_number()
        try:
            conn = http.client.HTTPConnection(BACKEND_CFG["host"], port, timeout=3)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            resp.read()
            conn.close()
            if resp.status != 200:
                return False
        except Exception:
            return False
        models = list_models(BACKEND_CFG["host"], port)
        return models is not None and BACKEND_CFG["alias"] in models

    def log_tail(self, limit=800):
        try:
            with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            return text[-limit:].replace("\n", " | ")
        except OSError:
            return "no log"

    def warmup(self):
        if not CONFIG.get("warmup", True):
            return
        body = json.dumps({
            "model": BACKEND_CFG["alias"],
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 1,
            "stream": False,
        }).encode()
        try:
            conn = http.client.HTTPConnection(BACKEND_CFG["host"], self.port_number(), timeout=120)
            conn.request("POST", "/v1/chat/completions", body=body, headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            resp.read()
            conn.close()
            log("warmup finished with status %s" % resp.status)
        except Exception as exc:
            log("warmup failed: " + str(exc))

    def pick_port(self):
        host = BACKEND_CFG["host"]
        configured = int(BACKEND_CFG["port"])
        occupied = port_listening(host, configured)
        if not occupied and port_bindable(host, configured):
            return configured
        models = list_models(host, configured) if occupied else None
        if models:
            owner = ", ".join(models)
        elif occupied:
            owner = "unknown service"
        else:
            owner = "not bindable"
        for candidate in range(configured + 1, configured + 32):
            if not port_listening(host, candidate) and port_bindable(host, candidate):
                log("backend port %s unavailable (%s); using port %s" % (configured, owner, candidate))
                return candidate
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            probe.bind((host, 0))
            candidate = probe.getsockname()[1]
        log("backend port %s unavailable (%s); using port %s" % (configured, owner, candidate))
        return candidate

    def guard_start(self):
        guard = memory_guard_settings()
        if not guard["enabled"]:
            return
        left = self.blocked_until - time.time()
        if left > 0:
            raise MemoryGuardError("memory guard: cooling down %.0fs after a low-memory unload" % left)
        try:
            status = memory_status()
        except Exception as exc:
            log("memory guard: cannot read system memory: " + str(exc))
            return
        if status["ram_avail_mb"] < guard["min_free_mb"] or status["commit_avail_mb"] < guard["min_commit_mb"]:
            raise MemoryGuardError(
                "memory guard: %d MB free RAM (needs %d), %d MB commit free (needs %d); not loading"
                % (status["ram_avail_mb"], guard["min_free_mb"], status["commit_avail_mb"], guard["min_commit_mb"]))

    def start_locked(self):
        if self.alive():
            self.kill_locked()
        self.guard_start()
        if not os.path.exists(BACKEND_CFG["model_path"]):
            raise RuntimeError("model file missing: " + BACKEND_CFG["model_path"])
        port = self.pick_port()
        self.bound_port = port
        cmdline = backend_command(port)
        log("starting backend: " + " ".join(cmdline))
        child_env = dict(os.environ)
        extra_path = BACKEND_CFG.get("path_prepend") or []
        if extra_path:
            child_env["PATH"] = os.pathsep.join(list(extra_path) + [os.environ.get("PATH", "")])
        child_env.update({str(k): str(v) for k, v in (BACKEND_CFG.get("env") or {}).items()})
        try:
            with open(LOG_PATH, "w", encoding="utf-8", errors="replace") as out:
                self.proc = subprocess.Popen(
                    cmdline,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    cwd=HERE,
                    **SPAWN,
                    env=child_env,
                )
        except Exception:
            self.bound_port = None
            raise
        started = time.time()
        self.started_at = started
        deadline = started + CONFIG["startup_timeout_s"]
        while time.time() < deadline:
            if self.proc.poll() is not None:
                code = self.proc.returncode
                self.bound_port = None
                raise RuntimeError("backend exited with code %s on port %s: %s" % (code, port, self.log_tail()))
            if self.healthy():
                self.ready_at = time.time()
                self.starts += 1
                self.last_error = None
                log("backend ready in %.1fs on port %s (pid %s)" % (self.ready_at - started, port, self.proc.pid))
                self.warmup()
                log("serving after %.1fs total" % (time.time() - started))
                return
            time.sleep(0.25)
        self.kill_locked()
        raise RuntimeError("backend did not become ready in %ss on port %s: %s" % (CONFIG["startup_timeout_s"], port, self.log_tail()))

    def kill_locked(self):
        proc = self.proc
        self.proc = None
        self.started_at = None
        self.ready_at = None
        self.bound_port = None
        if proc is None:
            return
        if proc.poll() is None:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    **SPAWN,
                )
            else:
                proc.kill()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                log("backend pid %s did not exit after the kill request" % proc.pid)
        log("backend stopped")

    def ensure(self):
        with self.lock:
            if self.alive():
                return
            try:
                self.start_locked()
            except Exception as exc:
                self.last_error = str(exc)
                log("start failed: " + str(exc))
                raise

    def stop(self):
        with self.lock:
            self.kill_locked()

    def stop_for_memory(self, why):
        with self.lock:
            if not self.alive():
                return False
            cooldown = memory_guard_settings()["cooldown_s"]
            self.blocked_until = time.time() + cooldown
            log("%s; unloading the backend (cooldown %ss)" % (why, cooldown))
            self.kill_locked()
            return True

    def acquire(self):
        self.last_used = time.time()
        with self.lock:
            self.inflight += 1
        try:
            self.ensure()
        except Exception:
            with self.lock:
                self.inflight -= 1
            raise

    def release(self):
        with self.lock:
            self.inflight -= 1
        self.last_used = time.time()

    def status(self):
        running = self.alive()
        try:
            memory = memory_status()
        except Exception as exc:
            memory = {"error": str(exc)}
        guard = memory_guard_settings()
        guard["blocked_seconds"] = round(max(0.0, self.blocked_until - time.time()), 1)
        return {
            "backend_running": running,
            "backend_pid": self.proc.pid if running else None,
            "backend_port": self.port_number() if running else None,
            "configured_port": int(BACKEND_CFG["port"]),
            "model": BACKEND_CFG["alias"],
            "model_path": BACKEND_CFG["model_path"],
            "context": BACKEND_CFG["context"],
            "parallel_slots": BACKEND_CFG["parallel"],
            "inflight": self.inflight,
            "idle_seconds": round(time.time() - self.last_used, 1),
            "idle_timeout_s": CONFIG["idle_timeout_s"],
            "loaded_seconds": round(time.time() - self.ready_at, 1) if running and self.ready_at else None,
            "starts": self.starts,
            "last_error": self.last_error,
            "memory": memory,
            "memory_guard": guard,
        }


BACKEND = Backend()


def idle_watch():
    while True:
        time.sleep(2)
        try:
            if BACKEND.alive():
                guard = memory_guard_settings()
                if guard["enabled"]:
                    status = memory_status()
                    if (status["ram_avail_mb"] < guard["unload_below_free_mb"]
                            or status["commit_avail_mb"] < guard["unload_below_commit_mb"]):
                        BACKEND.stop_for_memory(
                            "memory guard: %d MB free RAM, %d MB commit free"
                            % (status["ram_avail_mb"], status["commit_avail_mb"]))
                        continue
                if BACKEND.inflight == 0 and time.time() - BACKEND.last_used > CONFIG["idle_timeout_s"]:
                    log("idle for %ss, unloading model" % CONFIG["idle_timeout_s"])
                    BACKEND.stop()
        except Exception as exc:
            log("idle watch error: " + str(exc))


def read_chunked(rfile):
    body = bytearray()
    while True:
        line = rfile.readline(65536)
        if not line:
            break
        size_text = line.split(b";")[0].strip()
        if not size_text:
            continue
        size = int(size_text, 16)
        if size == 0:
            while True:
                trailer = rfile.readline(65536)
                if trailer in (b"\r\n", b"\n", b""):
                    break
            break
        body += rfile.read(size)
        rfile.read(2)
    return bytes(body)


HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "accept-encoding",
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "local-llm-endpoint"
    timeout = 900

    def log_message(self, fmt, *args):
        pass

    def send_json(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/health", "/status"):
            self.send_json(200, {"status": "ok", **BACKEND.status()})
            return
        if path == "/v1/models":
            created = int(time.time())
            self.send_json(200, {"object": "list", "data": [
                {"id": BACKEND_CFG["alias"], "object": "model", "created": created, "owned_by": "local"}]})
            return
        if path.startswith("/v1/models/"):
            self.send_json(200, {"id": BACKEND_CFG["alias"], "object": "model", "created": int(time.time()), "owned_by": "local"})
            return
        self.send_json(404, {"error": {"message": "unknown path " + path, "type": "invalid_request_error"}})

    def do_POST(self):
        try:
            self.handle_post()
        except Exception:
            crash = traceback.format_exc()
            log("post crashed: " + crash.replace("\n", " | "))
            try:
                self.send_json(500, {"error": {"message": "shim error: " + crash.strip().splitlines()[-1], "type": "server_error"}})
            except Exception:
                pass

    def handle_post(self):
        body = self.read_body()
        if self.path.split("?")[0] == "/unload":
            BACKEND.stop()
            self.send_json(200, {"unloaded": True, **BACKEND.status()})
            return
        self.normalize_on = False
        self.refusal_key = None
        if self.path.split("?")[0].rstrip("/").endswith("/chat/completions"):
            body = self.prepare(body)
            self.normalize_on = bool((CONFIG.get("normalize") or {}).get("enabled")) and self.matches_normalize(body)
            self.refusal_key = body_key(body)
            reason = refusal_get(self.refusal_key) if self.normalize_on else None
            if reason:
                log("normalize: memoized refusal (%s)" % reason)
                self.send_json(502, {"error": {"message": "summarizer output refused: " + reason, "type": "server_error"}})
                return
            if CONFIG.get("log_requests", True):
                log("request %s" % describe(body))
            if CONFIG.get("dump_request") and b"Compaction:" in body:
                try:
                    with open(os.path.join(os.path.dirname(SHIM_LOG), "last-request.json"), "wb") as fh:
                        fh.write(body)
                except OSError:
                    pass
            if self.normalize_on and (CONFIG.get("normalize") or {}).get("fastpath", True):
                try:
                    payload = json.loads(body)
                except Exception:
                    payload = {}
                line, why = fastpath(prompt_text(payload), CONFIG.get("normalize") or {})
                if line is not None:
                    log("fastpath: %s, %d bytes, no backend call" % (why, len(line.encode("utf-8"))))
                    self.serve_line(payload, line, None, bool(payload.get("stream")))
                    return
                log("fastpath: skipped (%s)" % why)
        try:
            BACKEND.acquire()
        except MemoryGuardError as exc:
            guard_payload = {}
            if self.normalize_on:
                try:
                    parsed = json.loads(body)
                    if isinstance(parsed, dict):
                        guard_payload = parsed
                except Exception:
                    pass
            line, how = fallback_line(prompt_text(guard_payload), CONFIG.get("normalize") or {}) if guard_payload else (None, "no payload")
            if line is None:
                self.send_json(503, {"error": {"message": str(exc), "type": "server_error"}})
                return
            log("memory guard: served a fallback line, no backend start")
            self.serve_line(guard_payload, line, how, bool(guard_payload.get("stream")))
            return
        except Exception as exc:
            self.send_json(503, {"error": {"message": "local model failed to start: " + str(exc), "type": "server_error"}})
            return
        try:
            if self.normalize_on:
                self.proxy_normalized(body)
            else:
                self.proxy(body)
        finally:
            BACKEND.release()

    def serve_line(self, payload, line, why, wants_stream):
        prompt_tokens = max(1, len(prompt_text(payload)) // 4)
        completion_tokens = max(1, len(line) // 4)
        reply = {
            "choices": [{"message": {}}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }
        self.emit_line(reply, payload, line, why, wants_stream)

    def backend_json(self, body):
        conn = http.client.HTTPConnection(BACKEND_CFG["host"], BACKEND.port_number(), timeout=900)
        try:
            conn.request("POST", "/v1/chat/completions", body=body, headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status != 200:
                detail = raw[:300].decode(errors="replace")
                log("backend HTTP %s: %s" % (resp.status, detail))
                self.send_json(502, {"error": {"message": "backend returned HTTP %s: %s" % (resp.status, detail), "type": "server_error"}})
                return None
            return json.loads(raw)
        except Exception as exc:
            self.send_json(502, {"error": {"message": "backend connection failed: " + str(exc), "type": "server_error"}})
            return None
        finally:
            conn.close()

    def proxy_normalized(self, body):
        ncfg = CONFIG.get("normalize") or {}
        try:
            payload = json.loads(body)
        except Exception:
            self.send_json(400, {"error": {"message": "invalid JSON body", "type": "invalid_request_error"}})
            return
        wants_stream = bool(payload.get("stream"))
        payload["stream"] = False
        payload.pop("stream_options", None)
        if ncfg.get("reshape", True):
            dropped = reshape_view(payload, ncfg)
            if dropped:
                log("trim: dropped %d chars of view (reshaped)" % dropped)
            else:
                log("trim: no view block in the task message")
        whole = " ".join(text_of(m) for m in payload.get("messages") or [])
        source = input_source(whole)
        retry = json.loads(json.dumps(payload))
        retry["temperature"] = float(ncfg.get("retry_temperature", 0.3))
        reason = "no attempt made"
        started = time.time()
        for index, attempt in enumerate([payload, retry]):
            reply = self.backend_json(json.dumps(attempt).encode())
            if reply is None:
                return
            choice = (reply.get("choices") or [{}])[0]
            content = ((choice.get("message") or {}).get("content")) or ""
            if choice.get("finish_reason") == "length":
                log("normalize: attempt %d hit the token limit (%d chars)" % (index + 1, len(content)))
                content = re.sub(r"\s*\S*$", "", content) if content and content[-1] not in ".!?;:\u2026\"')" else content
                line, why = normalize(content, whole, ncfg, source) if content else (None, "empty")
                if line is not None:
                    self.emit_line(reply, payload, line, why, wants_stream)
                    log("normalize: served a capped reply in %.2fs" % (time.time() - started))
                    return
                log("normalize: attempt %d rejected the capped text (%s) raw=%r" % (index + 1, why, content[:160]))
                reason = "token limit, capped text %s" % why
                continue
            line, why = normalize(content, whole, ncfg, source)
            if line is None:
                reason = str(why)
                log("normalize: attempt %d refused (%s) raw=%r" % (index + 1, why, content[:200]))
                continue
            self.emit_line(reply, payload, line, why, wants_stream)
            log("normalize: served in %.2fs" % (time.time() - started))
            return
        line, how = fallback_line(whole, ncfg)
        if line is not None and reply is not None:
            log("normalize: model answer unusable after %.2fs (%s), serving a %s" % (time.time() - started, reason, how))
            self.emit_line(reply, payload, line, how, wants_stream)
            return
        log("normalize: refused after %.2fs (%s)" % (time.time() - started, reason))
        if self.refusal_key:
            refusal_put(self.refusal_key, reason)
        self.send_json(502, {"error": {"message": "summarizer output refused: " + reason, "type": "server_error"}})

    def emit_line(self, reply, payload, line, why, wants_stream=False):
        if why:
            log("normalize: %s (%d bytes)" % (why, len(line.encode("utf-8"))))
        else:
            log("normalize: accepted %d bytes" % len(line.encode("utf-8")))
        choice = (reply.get("choices") or [{}])[0]
        choice.setdefault("message", {})
        choice["message"]["content"] = line
        choice.pop("reasoning_content", None)
        choice["finish_reason"] = "stop"
        if not wants_stream:
            self.send_json(200, reply)
            return
        base = {"id": reply.get("id") or "chatcmpl-local", "object": "chat.completion.chunk",
                "created": reply.get("created") or int(time.time()),
                "model": payload.get("model") or BACKEND_CFG["alias"]}
        frames = [
            {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]},
            {**base, "choices": [{"index": 0, "delta": {"content": line}, "finish_reason": None}]},
            {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
             "usage": reply.get("usage")},
        ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for frame in frames:
            chunk = ("data: " + json.dumps(frame) + "\n\n").encode()
            self.wfile.write(("%x\r\n" % len(chunk)).encode() + chunk + b"\r\n")
        done = b"data: [DONE]\n\n"
        self.wfile.write(("%x\r\n" % len(done)).encode() + done + b"\r\n0\r\n\r\n")
        self.wfile.flush()

    def do_DELETE(self):
        self.send_json(404, {"error": {"message": "unsupported method", "type": "invalid_request_error"}})

    def matches_normalize(self, body):
        markers = (CONFIG.get("normalize") or {}).get("match")
        if not markers:
            return True
        text = (body or b"").decode("utf-8", "ignore").lower()
        return any(str(marker).lower() in text for marker in markers)

    def read_body(self):
        encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in encoding:
            return read_chunked(self.rfile)
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return b""
        return self.rfile.read(length)

    def prepare(self, body):
        cap = CONFIG.get("max_tokens_cap")
        kwargs = BACKEND_CFG.get("chat_template_kwargs")
        ncfg = CONFIG.get("normalize") or {}
        if not body:
            return body
        try:
            payload = json.loads(body)
        except Exception:
            return body
        if not isinstance(payload, dict):
            return body
        unwrapped = unwrap_content(payload)
        if unwrapped:
            log("unwrap: turned %d JSON content part list(s) into text" % unwrapped)
        if cap and not payload.get("max_tokens") and not payload.get("max_completion_tokens"):
            payload["max_tokens"] = int(cap)
        limit = ncfg.get("max_output_tokens")
        if limit:
            current = payload.get("max_tokens") or payload.get("max_completion_tokens")
            payload["max_tokens"] = min(int(current), int(limit)) if current else int(limit)
            payload.pop("max_completion_tokens", None)
        if ncfg.get("enabled"):
            if ncfg.get("temperature") is not None:
                payload.setdefault("temperature", ncfg["temperature"])
            if ncfg.get("stop"):
                payload.setdefault("stop", ncfg["stop"])
        if kwargs:
            merged = dict(payload.get("chat_template_kwargs") or {})
            for key, value in kwargs.items():
                merged.setdefault(key, value)
            payload["chat_template_kwargs"] = merged
        return json.dumps(payload).encode()

    def forward_headers(self):
        headers = {}
        for key, value in self.headers.items():
            if key.lower() in HOP_BY_HOP:
                continue
            headers[key] = value
        headers["Content-Type"] = self.headers.get("Content-Type") or "application/json"
        return headers

    def proxy(self, body, retries=1):
        for attempt in range(retries + 1):
            conn = http.client.HTTPConnection(BACKEND_CFG["host"], BACKEND.port_number(), timeout=900)
            try:
                conn.request(self.command, self.path, body=body or None, headers=self.forward_headers())
                resp = conn.getresponse()
            except Exception as exc:
                conn.close()
                self.send_json(502, {"error": {"message": "backend connection failed: " + str(exc), "type": "server_error"}})
                return
            if resp.status == 503 and attempt < retries:
                detail = resp.read(2000)
                resp.close()
                conn.close()
                log("backend not ready, retrying in 2s: " + detail[:300].decode(errors="replace"))
                time.sleep(2)
                BACKEND.ensure()
                continue
            try:
                self.relay(resp)
            finally:
                resp.close()
                conn.close()
            return

    def relay(self, resp):
        self.send_response(resp.status, resp.reason)
        length = resp.getheader("Content-Length")
        chunked = (resp.getheader("Transfer-Encoding") or "").lower().startswith("chunked")
        for key, value in resp.getheaders():
            low = key.lower()
            if low in HOP_BY_HOP or low in ("content-length", "server", "date"):
                continue
            self.send_header(key, value)
        if length is not None and not chunked:
            self.send_header("Content-Length", length)
            self.end_headers()
            remaining = int(length)
            while remaining > 0:
                block = resp.read(min(remaining, 65536))
                if not block:
                    break
                self.wfile.write(block)
                self.wfile.flush()
                remaining -= len(block)
            return
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        while True:
            block = resp.read1(65536)
            if not block:
                break
            self.wfile.write(("%x\r\n" % len(block)).encode() + block + b"\r\n")
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


def describe(body):
    try:
        payload = json.loads(body)
    except Exception:
        return "unparseable body (%d bytes)" % len(body)
    messages = payload.get("messages") or []
    chars = sum(len(text_of(m)) for m in messages)
    system = payload.get("system") if payload.get("system") else ""
    return "model=%s stream=%s max_tokens=%s temp=%s messages=%d chars=%d system=%d" % (
        payload.get("model"),
        payload.get("stream", False),
        payload.get("max_tokens") or payload.get("max_completion_tokens"),
        payload.get("temperature"),
        len(messages),
        chars,
        len(system),
    )


def call_status():
    with socket.create_connection((LISTEN["host"], LISTEN["port"]), timeout=3) as sock:
        sock.sendall(b"GET /health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        chunks = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
    return b"".join(chunks).decode(errors="replace").split("\r\n\r\n", 1)[-1]


def main():
    if sys.stderr is None:
        sys.stderr = open(os.path.join(LOG_DIR, "shim.err"), "a", buffering=1)
    if len(sys.argv) > 1 and sys.argv[1] == "--status":
        try:
            print(call_status())
        except Exception as exc:
            print(json.dumps({"status": "down", "error": str(exc)}))
        return
    if len(sys.argv) > 1 and sys.argv[1] == "--unload":
        with socket.create_connection((LISTEN["host"], LISTEN["port"]), timeout=3) as sock:
            sock.sendall(b"POST /unload HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            sock.recv(65536)
        print(json.dumps({"unloaded": True}))
        return

    try:
        server = ThreadingHTTPServer((LISTEN["host"], LISTEN["port"]), Handler)
    except OSError as exc:
        log("cannot listen on %s:%s: %s" % (LISTEN["host"], LISTEN["port"], exc))
        raise
    server.daemon_threads = True
    threading.Thread(target=idle_watch, daemon=True).start()
    log("listening on http://%s:%s/v1 (idle timeout %ss)" % (LISTEN["host"], LISTEN["port"], CONFIG["idle_timeout_s"]))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        BACKEND.stop()
        server.server_close()


if __name__ == "__main__":
    main()
