import argparse
import http.client
import json
import statistics
import sys
import threading
import time
from urllib.parse import urlparse

results = []
lock = threading.Lock()


def one(index, args, case, barrier):
    host = urlparse(args.url)
    payload = {
        "model": args.model,
        "messages": [
            {"role": "system", "content": case["system"]},
            {"role": "user", "content": case["task"]},
        ],
        "stream": True,
        "max_tokens": args.max_tokens,
    }
    if not args.no_temperature:
        payload["temperature"] = args.temperature
    if args.chat_kwargs:
        payload["chat_template_kwargs"] = json.loads(args.chat_kwargs)
    body = json.dumps(payload).encode()
    conn = http.client.HTTPConnection(host.hostname, host.port, timeout=900)
    started = time.time()
    first = None
    text = []
    thoughts = []
    finish = None
    error = None
    usage = {}
    try:
        if barrier:
            barrier.wait()
        conn.request("POST", host.path, body=body, headers={"Content-Type": "application/json", "Authorization": "Bearer local"})
        resp = conn.getresponse()
        if resp.status != 200:
            error = "HTTP %s %s" % (resp.status, resp.read(500).decode(errors="replace"))
        else:
            while True:
                raw = resp.readline()
                if not raw:
                    break
                line = raw.strip()
                if not line.startswith(b"data:"):
                    continue
                payload = line[5:].strip()
                if payload == b"[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except Exception:
                    continue
                if chunk.get("usage"):
                    usage = chunk["usage"]
                for choice in chunk.get("choices") or []:
                    piece = (choice.get("delta") or {}).get("content")
                    if piece:
                        if first is None:
                            first = time.time()
                        text.append(piece)
                    thought = (choice.get("delta") or {}).get("reasoning_content")
                    if thought:
                        thoughts.append(thought)
                    if choice.get("finish_reason"):
                        finish = choice["finish_reason"]
    except Exception as exc:
        error = repr(exc)
    finally:
        conn.close()
    total = time.time() - started
    out = "".join(text)
    record = {
        "index": index,
        "ttft_s": round(first - started, 2) if first else None,
        "total_s": round(total, 2),
        "bytes": len(out.encode()),
        "reasoning_bytes": len("".join(thoughts).encode()),
        "finish": finish,
        "usage": usage,
        "error": error,
        "text": out,
    }
    with lock:
        results.append(record)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8080/v1/chat/completions")
    parser.add_argument("--model", default="qwen3-8b")
    parser.add_argument("--case", required=True)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--max-tokens", type=int, default=1024)
    parser.add_argument("--temperature", type=float, default=0.2)
    parser.add_argument("--no-temperature", action="store_true")
    parser.add_argument("--show", type=int, default=400)
    parser.add_argument("--chat-kwargs", default=None)
    parser.add_argument("--json", default=None)
    args = parser.parse_args()

    with open(args.case, encoding="utf-8") as fh:
        case = json.load(fh)

    barrier = threading.Barrier(args.repeat) if args.concurrency > 1 and args.repeat > 1 else None
    threads = []
    for i in range(args.repeat):
        case_thread = threading.Thread(target=one, args=(i, args, case, barrier))
        case_thread.start()
        threads.append(case_thread)
        if args.concurrency <= 1:
            case_thread.join()
    for case_thread in threads:
        case_thread.join()

    results.sort(key=lambda r: r["index"])
    if args.json:
        with open(args.json, "a", encoding="utf-8") as fh:
            for record in results:
                fh.write(json.dumps({"model": args.model, "case": case["name"], **record}) + "\n")
    for record in results:
        print("#%d ttft=%ss total=%ss bytes=%s reasoning_bytes=%s finish=%s usage=%s" % (
            record["index"], record["ttft_s"], record["total_s"], record["bytes"], record["reasoning_bytes"], record["finish"],
            json.dumps(record["usage"]) if record["usage"] else "-"))
        if record["error"]:
            print("   ERROR " + record["error"])
        print("   " + record["text"][:args.show].replace("\n", "\\n"))
    totals = [r["total_s"] for r in results if not r["error"]]
    if totals:
        print("\ncase=%s requests=%d errors=%d total_s min=%.2f median=%.2f max=%.2f" % (
            case["name"], len(results), len(results) - len(totals),
            min(totals), statistics.median(totals), max(totals)))
    return 0 if len(totals) == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
