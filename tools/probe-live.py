"""Replays the captured live compaction against the running backend, with the view kept or dropped."""
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import shim

BACKEND = "http://127.0.0.1:8081/v1/chat/completions"
CFG = shim.CONFIG["normalize"]


def post(body, timeout=600):
    request = urllib.request.Request(BACKEND, json.dumps(body).encode("utf-8"), {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as reply:
        return json.loads(reply.read())


def variants(messages):
    out = {}
    user = messages[1]["content"]
    out["as-is"] = messages

    stripped = re.sub(r"<chat>.*?</chat>", "<chat>\n(view omitted for this compaction)\n</chat>", user, flags=re.S)
    out["no-view"] = [messages[0], {"role": "user", "content": stripped}]

    match = re.search(r"<chat>(.*?)</chat>", user, flags=re.S)
    if match:
        view = match.group(1)
        tail = view[-2000:]
        out["tail-2k"] = [messages[0], {"role": "user", "content": user[: match.start(1)] + tail + user[match.end(1) :]}]
    return out


def main():
    body = json.loads((ROOT / "prompts" / "live-capture.json").read_text(encoding="utf-8"))
    names = sys.argv[1:] or ["as-is", "no-view", "tail-2k"]
    for name, messages in variants(body["messages"]).items():
        if name not in names:
            continue
        payload = dict(body)
        payload.update({"messages": messages, "stream": False, "max_tokens": int(CFG.get("max_output_tokens", 256)),
                        "temperature": float(CFG.get("temperature", 0.0)), "stop": CFG.get("stop")})
        payload.pop("stream_options", None)
        started = time.time()
        try:
            reply = post(payload)
        except Exception as exc:
            print("%-8s failed after %.1fs: %s" % (name, time.time() - started, exc))
            continue
        elapsed = time.time() - started
        choice = (reply.get("choices") or [{}])[0]
        content = ((choice.get("message") or {}).get("content")) or ""
        usage = reply.get("usage") or {}
        whole = " ".join(shim.text_of(m) for m in messages)
        line, why = shim.normalize(content, whole, CFG)
        print("%-8s %6.2fs prompt_tokens=%-6s bytes=%-5d finish=%-6s verdict=%s" % (
            name, elapsed, usage.get("prompt_tokens"), len(content.encode("utf-8")), choice.get("finish_reason"),
            why or ("accepted: " + line[:90])))
        if line is None:
            print("         raw:", content[:200].replace("\n", " "))


if __name__ == "__main__":
    main()
