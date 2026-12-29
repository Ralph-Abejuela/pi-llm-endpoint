"""Checks the memory guard: low memory blocks a start, cooldown blocks, compaction falls back without a model."""
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import shim  # noqa: E402


def post(base, payload):
    request = urllib.request.Request(
        base + "/v1/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as resp:
            return resp.status, resp.read().decode(errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(errors="replace")


def main():
    failures = 0
    real = shim.memory_status()
    ok = real["ram_total_mb"] > 0 and real["ram_avail_mb"] >= 0 and real["commit_total_mb"] > 0
    print("%-36s %s %s" % ("memory_status", "pass" if ok else "FAIL", real))
    failures += 0 if ok else 1

    saved_guard = dict(shim.CONFIG.get("memory_guard") or {})
    guard = shim.CONFIG.setdefault("memory_guard", {})
    base_guard = {"enabled": True, "min_free_mb": 0, "min_commit_mb": 0,
                  "unload_below_free_mb": 0, "unload_below_commit_mb": 0, "cooldown_s": 60}

    def expect_error(name, text, **settings):
        nonlocal failures
        guard.clear()
        guard.update(base_guard)
        guard.update(settings)
        backend = shim.Backend()
        try:
            backend.guard_start()
            ok, detail = text is None, "no error"
        except shim.MemoryGuardError as exc:
            ok, detail = text is not None and text in str(exc), str(exc)
        print("%-36s %s %s" % (name, "pass" if ok else "FAIL", detail[:90]))
        failures += 0 if ok else 1

    expect_error("low free RAM blocks start", "free RAM", min_free_mb=10**9)
    expect_error("low commit blocks start", "commit free", min_commit_mb=10**9)
    expect_error("disabled guard passes", None, enabled=False, min_free_mb=10**9, min_commit_mb=10**9)

    guard.clear()
    guard.update(base_guard)
    backend = shim.Backend()
    backend.blocked_until = time.time() + 30
    try:
        backend.guard_start()
        ok, detail = False, "no error"
    except shim.MemoryGuardError as exc:
        ok, detail = "cooling down" in str(exc), str(exc)
    print("%-36s %s %s" % ("cooldown blocks start", "pass" if ok else "FAIL", detail[:90]))
    failures += 0 if ok else 1

    guard.clear()
    guard.update(base_guard)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **shim.SPAWN)
    backend = shim.Backend()
    backend.proc = proc
    backend.ready_at = time.time()
    ok = (backend.stop_for_memory("memory guard: test low memory") and not backend.alive()
          and backend.blocked_until > time.time() + 50 and proc.poll() is not None)
    print("%-36s %s" % ("low-memory unload sets cooldown", "pass" if ok else "FAIL"))
    failures += 0 if ok else 1
    if proc.poll() is None:
        proc.kill()

    saved_cache = shim.BACKEND_CFG.get("cache_ram_mb")
    shim.BACKEND_CFG["cache_ram_mb"] = 0
    cmd = shim.backend_command(8081)
    cache_ok = any(cmd[i] == "--cache-ram" and cmd[i + 1] == "0" for i in range(len(cmd) - 1))
    if saved_cache is None:
        shim.BACKEND_CFG.pop("cache_ram_mb", None)
    else:
        shim.BACKEND_CFG["cache_ram_mb"] = saved_cache
    print("%-36s %s" % ("backend_command passes --cache-ram 0", "pass" if cache_ok else "FAIL"))
    failures += 0 if cache_ok else 1

    guard.clear()
    guard.update(base_guard)
    guard.update({"min_free_mb": 10**9, "min_commit_mb": 10**9})
    server = ThreadingHTTPServer(("127.0.0.1", 0), shim.Handler)
    server.daemon_threads = True
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        prompt = json.loads((ROOT / "prompts" / "merge.json").read_text(encoding="utf-8"))
        compact = {
            "model": shim.BACKEND_CFG["alias"],
            "stream": False,
            "max_tokens": 256,
            "messages": [
                {"role": "system", "content": prompt["system"]},
                {"role": "user", "content": prompt["task"]},
            ],
        }
        status, body = post("http://127.0.0.1:%d" % port, compact)
        try:
            content = ((json.loads(body).get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        except Exception:
            content = ""
        ok = status == 200 and content.startswith(shim.CLIPPED) and not shim.BACKEND.alive()
        print("%-36s %s HTTP %s %r" % ("compaction falls back, no backend", "pass" if ok else "FAIL", status, content[:60]))
        failures += 0 if ok else 1

        status, body = post("http://127.0.0.1:%d" % port, {
            "model": shim.BACKEND_CFG["alias"], "max_tokens": 8,
            "messages": [{"role": "user", "content": "hi"}],
        })
        ok = status == 503 and "memory guard" in body
        print("%-36s %s HTTP %s %s" % ("plain chat gets 503", "pass" if ok else "FAIL", status, body[:80]))
        failures += 0 if ok else 1
    finally:
        server.shutdown()
        server.server_close()
        shim.CONFIG["memory_guard"] = saved_guard

    print("failures:", failures)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
