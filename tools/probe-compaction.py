"""Posts one recorded compaction prompt to the endpoint and prints what comes back."""
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
URL = "http://127.0.0.1:8080/v1/chat/completions"


def main():
    name = sys.argv[1] if len(sys.argv) > 1 else "merge.json"
    prompt = json.loads((ROOT / "prompts" / name).read_text(encoding="utf-8"))
    body = {"model": "qwen3.5-4b", "stream": False, "max_tokens": 256, "messages": [
        {"role": "system", "content": prompt["system"]},
        {"role": "user", "content": prompt["task"]}]}
    request = urllib.request.Request(URL, json.dumps(body).encode("utf-8"), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=240) as reply:
            data = json.loads(reply.read())
    except urllib.error.HTTPError as error:
        print("HTTP", error.code, error.read().decode("utf-8", "replace")[:300])
        return 1
    choice = (data.get("choices") or [{}])[0]
    content = (choice.get("message") or {}).get("content") or ""
    print("finish:", choice.get("finish_reason"), " bytes:", len(content.encode("utf-8")),
          " lines:", content.count("\n") + 1)
    print("content:", content[:160])
    return 0


if __name__ == "__main__":
    sys.exit(main())
