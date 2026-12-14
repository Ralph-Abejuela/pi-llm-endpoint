"""Compares prompt-level fixes for merge compactions on the captured live request."""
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
SUFFIX = ("\n\nFor this reply: write a new sentence in your own words that keeps the facts.\n"
          "Never repeat or continue the input's wording. Stop before 400 characters.\n")


def post(body, timeout=600):
    request = urllib.request.Request(BACKEND, json.dumps(body).encode("utf-8"), {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as reply:
        return json.loads(reply.read())


def strip_view(messages):
    user = messages[1]["content"]
    out = re.sub(r"<chat>.*?</chat>", "<chat>\n(view omitted)\n</chat>", user, flags=re.S)
    return [messages[0], {"role": "user", "content": out}]


def main():
    body = json.loads((ROOT / "prompts" / "live-capture.json").read_text(encoding="utf-8"))
    base = body["messages"]
    with_suffix = [{"role": "system", "content": base[0]["content"] + SUFFIX}, base[1]]
    cases = [
        ("instruct", with_suffix, 256, 0.0),
        ("instruct-warm", with_suffix, 256, 0.3),
        ("cap160", base, 160, 0.0),
        ("noview-instruct", [{"role": "system", "content": base[0]["content"] + SUFFIX}, strip_view(base)[1]], 256, 0.0),
    ]
    wanted = set(sys.argv[1:]) or None
    for name, messages, max_tokens, temp in cases:
        if wanted and name not in wanted:
            continue
        payload = dict(body)
        payload.update({"messages": messages, "stream": False, "max_tokens": max_tokens, "temperature": temp,
                        "stop": CFG.get("stop")})
        payload.pop("stream_options", None)
        started = time.time()
        try:
            reply = post(payload)
        except Exception as exc:
            print("%-16s failed after %.1fs: %s" % (name, time.time() - started, exc))
            continue
        elapsed = time.time() - started
        choice = (reply.get("choices") or [{}])[0]
        content = ((choice.get("message") or {}).get("content")) or ""
        usage = reply.get("usage") or {}
        whole = " ".join(shim.text_of(m) for m in messages)
        line, why = shim.normalize(content, whole, CFG)
        print("%-16s %6.2fs prompt=%-6s bytes=%-4d finish=%-6s verdict=%s" % (
            name, elapsed, usage.get("prompt_tokens"), len(content.encode("utf-8")), choice.get("finish_reason"),
            why or ("accepted: " + line[:100])))
        print("     raw:", content[:220].replace("\n", " "))


if __name__ == "__main__":
    main()
