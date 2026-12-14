"""A/B a single compaction case at different sampling settings against a live endpoint."""
import argparse
import json
import time
import urllib.request


def run(url, model, case, temperature, max_tokens):
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": case["system"]},
            {"role": "user", "content": case["task"]},
        ],
        "stream": True,
        "max_tokens": max_tokens,
    }
    if temperature is not None:
        payload["temperature"] = temperature
    body = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "Authorization": "Bearer local"})
    started = time.time()
    parts = []
    try:
        with urllib.request.urlopen(req, timeout=900) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data: "):
                    continue
                data = line[6:]
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                for choice in chunk.get("choices") or []:
                    piece = (choice.get("delta") or {}).get("content")
                    if piece:
                        parts.append(piece)
    except Exception as exc:
        return {"temperature": temperature, "error": str(exc), "total_s": round(time.time() - started, 2)}
    text = "".join(parts)
    encoded = text.encode("utf-8")
    return {
        "temperature": temperature,
        "total_s": round(time.time() - started, 2),
        "bytes": len(encoded),
        "newlines": text.count("\n"),
        "text": text.strip()[:400],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8080/v1/chat/completions")
    ap.add_argument("--model", default="qwen3.5-4b")
    ap.add_argument("--cases", default="prompts/leaf-small.json,prompts/merge.json,prompts/leaf-big.json")
    ap.add_argument("--temps", default="none,0.0,0.2,0.7")
    ap.add_argument("--max-tokens", type=int, default=1024)
    args = ap.parse_args()

    temps = [None if t == "none" else float(t) for t in args.temps.split(",")]
    for path in args.cases.split(","):
        case = json.load(open(path, encoding="utf-8"))
        print(f"=== {case.get('name', path)} (system {len(case['system'])}B, task {len(case['task'])}B) ===")
        for temp in temps:
            result = run(args.url, args.model, case, temp, args.max_tokens)
            label = "none (server default)" if temp is None else f"temp={temp}"
            if "error" in result:
                print(f"  {label:22s} ERROR {result['error'][:90]}")
                continue
            print(f"  {label:22s} {result['total_s']:6.2f}s {result['bytes']:5d}B nl={result['newlines']} :: {result['text']!r}")


if __name__ == "__main__":
    main()
