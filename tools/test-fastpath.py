"""Checks the shim's model-free compaction path against a shim whose backend cannot start."""
import json
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8095"

CASES = [
    ("leaf short", "<input>\nlet me check the logs first\n</input>", "let me check the logs first"),
    ("merge two", "<input>\n12+4|wants a local LLM\n13+4|agreed to pin qwen\n</input>",
     "wants a local LLM; agreed to pin qwen"),
    ("raw payload", "<input>\n{\"name\":\"read\",\"arguments\":{\"path\":\"shim.py\"}}\n</input>", None),
    ("over budget", "<input>\n" + ("x" * 900) + "\n</input>", None),
]


def post(text, stream=False):
    payload = {
        "model": "qwen3.5-4b",
        "stream": stream,
        "max_tokens": 512,
        "messages": [
            {"role": "system", "content": "You are OptChat, an AI agent. Each call is a turn or a compaction."},
            {"role": "user", "content": "Compaction: compress message 12 into one line of at most 512 bytes\n" + text},
        ],
    }
    request = urllib.request.Request(
        BASE + "/v1/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as resp:
            body = resp.read().decode(errors="replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(errors="replace")
    if stream:
        return status, body
    data = json.loads(body)
    choice = (data.get("choices") or [{}])[0]
    return status, (choice.get("message") or {}).get("content")


def main():
    failures = 0
    for name, text, expected in CASES:
        status, content = post(text)
        served_locally = status == 200
        if expected is None:
            ok = not served_locally
        else:
            ok = served_locally and str(content).strip() == expected
        failures += 0 if ok else 1
        print("%-12s %-5s %s" % (name, "pass" if ok else "FAIL", str(content)[:90]))
    status, raw = post(CASES[0][1], stream=True)
    frames = [line for line in raw.splitlines() if line.startswith("data: ")]
    text = "".join(
        ((json.loads(frame[6:]).get("choices") or [{}])[0].get("delta") or {}).get("content") or ""
        for frame in frames
        if frame[6:].strip() != "[DONE]"
    )
    ok = status == 200 and text.strip() == CASES[0][2]
    failures += 0 if ok else 1
    print("%-12s %-5s %r" % ("stream", "pass" if ok else "FAIL", text))
    print("failures:", failures)
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()
