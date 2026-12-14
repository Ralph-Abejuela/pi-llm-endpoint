"""Measures copy metrics on two known replies: a verbatim paste and a restructured merge."""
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


def source_of(whole):
    cut = shim.task_at(whole)
    region = whole[cut:] if cut >= 0 else whole
    blocks = list(shim.INPUT_BLOCK.finditer(region))
    return blocks[-1].group(1) if blocks else ""


def longest_run(text, hay, floor=40):
    flat = shim.squash(text).lower()
    source = shim.squash(hay).lower()
    best = 0
    step = 20
    for start in range(0, max(0, len(flat) - floor), step):
        window = flat[start:start + floor]
        if window and window in source:
            end = start + floor
            while end < len(flat) and flat[start:end + 1] in source:
                end += 1
            best = max(best, end - start)
    return best


def main():
    body = json.loads((ROOT / "prompts" / "live-capture.json").read_text(encoding="utf-8"))
    base = body["messages"]
    with_suffix = [{"role": "system", "content": base[0]["content"] + SUFFIX}, base[1]]
    no_view = [{"role": "system", "content": base[0]["content"] + SUFFIX}, strip(base)[1]]
    cases = [("asis", base), ("noview-instruct", no_view)]
    for name, messages in cases:
        payload = dict(body)
        payload.update({"messages": messages, "stream": False, "max_tokens": 256, "temperature": 0.0,
                        "stop": CFG.get("stop")})
        payload.pop("stream_options", None)
        started = time.time()
        reply = post(payload)
        elapsed = time.time() - started
        content = ((reply.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        whole = " ".join(shim.text_of(m) for m in messages)
        source = source_of(whole)
        body_text = shim.squash(shim.ID_PREFIX.sub("", shim.squash(content)).strip())
        n = len(body_text.encode("utf-8"))
        s = len(source.encode("utf-8"))
        print("%-16s %5.1fs bytes=%d source=%d ratio=%.2f share_source=%.2f share_prompt=%.2f run=%d" % (
            name, elapsed, n, s, n / s, shim.copied_share(body_text, source), shim.copied_share(body_text, whole),
            longest_run(body_text, source)))
        print("   text:", body_text[:420].replace("\n", " "))
        print()


def strip(messages):
    user = messages[1]["content"]
    return [messages[0], {"role": "user", "content": re.sub(r"<chat>.*?</chat>", "<chat>\n(view omitted)\n</chat>", user, flags=re.S)}]


if __name__ == "__main__":
    main()
