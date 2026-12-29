import argparse
import glob
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
PROFILE = Path(os.path.expandvars(r"%USERPROFILE%\.optchat\profiles\test"))
MODELS_JSON = Path(os.path.expandvars(r"%USERPROFILE%\.pi\agent\models.json"))
LIVE_CAPTURE = REPO / "prompts" / "live-capture.json"
VIEW_NOTE = "<chat>\n(view omitted for this compaction; the input block below is the material)\n</chat>"
SHORT_SYSTEM = (
    "You are OptChat's compactor. Answer with exactly one line, at most 512 bytes. "
    "Start it with the speaker (user:, talk:, tool:, echo:, note:, work:) and nothing else, then summarize the material in <input> in your own words. "
    "Never repeat or continue the input's wording. No preamble, no quotes, no headings, no code fences."
)
CHAT_BLOCK = re.compile(r"<chat>.*?</chat>", re.S)
NODE = 512
SOURCE_CAP = 100000
CALL_CAP = 4000
JUDGE_MODEL = "deepseek-v4.1-flash-1214"
JUDGE_HOST = "api.openkodo.dev"
CRITERIA = ("recall", "exactness", "attribution", "accuracy", "usefulness", "format")

JUDGE_SYSTEM = (
    "You are an impartial judge of memory lines for OptChat, an AI agent with persistent memory. "
    "OptChat stores a chat as a tree of one-line summaries; a compactor model turns each message (or pair of lines) into one line of at most 512 bytes. "
    "Compare two candidate lines for the same compaction request and decide which is the better memory line. "
    "Be strict about facts, names, numbers and attribution. Do not prefer longer lines and do not prefer shorter lines. "
    "Judge only from the material in the request. Output valid JSON only, no markdown fences."
)

JUDGE_USER = """## What a good memory line must do (the compactor specification)
<spec>
{spec}
</spec>

## The compaction request the compactor received
{request}

## Candidate A
{a}

## Candidate B
{b}

## Score each candidate on six criteria, integers 0 to 5 (5 best)
- recall: captures the important facts, decisions, actions, outcomes, numbers and names in the material. Omitting a minor item costs little; omitting what the material is mainly about costs a lot.
- exactness: names, numbers, ids, paths, commands, errors and quotes are copied correctly; nothing is altered, invented or garbled.
- attribution: correct kind/speaker tag (user/talk/tool/echo/work/note) and correct credit for who said or did what.
- accuracy: every claim is supported by the material; no overstatement (for example saying "downloaded" when the material is only a script that downloads); no invented outcome.
- usefulness: a reader seeing only this line later can tell what happened and can search for the underlying item; concrete and self-contained.
- format: one line, at most 512 bytes, starts with a kind tag, no preamble, quotes, headings or meta narration, no id head.

Scoring guide: 5 excellent, 4 good with a minor flaw, 3 acceptable, 2 weak, 1 poor, 0 fails or absent.
Judge content criteria independently of length: a concise line that keeps the key facts can score 5, and a longer line that adds accurate detail can also score 5; a longer line that pads or invents loses on accuracy or recall.

Return only this JSON object:
{{"A": {{"recall": 0, "exactness": 0, "attribution": 0, "accuracy": 0, "usefulness": 0, "format": 0}},
 "B": {{"recall": 0, "exactness": 0, "attribution": 0, "accuracy": 0, "usefulness": 0, "format": 0}},
 "winner": "A" or "B" or "tie",
 "confidence": "high" or "medium" or "low",
 "reason": "2-4 sentences naming the concrete differences that decided it"}}"""


def flat(text):
    return re.sub(r"[\r\n]+", " ", text)


def byte_cut(text, limit):
    data = text.encode("utf-8")[:limit]
    return data.decode("utf-8", "ignore")


def start(part):
    return part[1] * (2 ** part[0])


def end(part):
    return (part[1] + 1) * (2 ** part[0])


def load_profile(profile):
    main = {}
    tree = {}
    for path in sorted(glob.glob(os.path.join(profile, "main", "*.jsonl"))):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line:
                row = json.loads(line)
                main[row["i"]] = row
    for path in sorted(glob.glob(os.path.join(profile, "tree", "*.jsonl"))):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line:
                row = json.loads(line)
                tree[(row["l"], row["i"])] = row
    view = json.load(open(os.path.join(profile, "view.json"), encoding="utf-8"))
    parts = [tuple(p) for p in view["compaction"]["parts"]]
    return main, tree, parts


def call_of(main, index):
    if main[index]["kind"] != "echo":
        return None
    results = index
    while main.get(results - 1, {}).get("kind") == "echo":
        results -= 1
    calls = results
    while main.get(calls - 1, {}).get("kind") == "tool":
        calls -= 1
    call = calls + index - results
    if call < results and main[index]["text"].startswith(main[call]["text"].split(" ", 1)[0] + ":"):
        return call
    return None


def build_request(main, tree, parts, part, system):
    lines = []
    boundary = start(part) if part[0] == 0 else end(part)
    for p in parts:
        if end(p) > boundary:
            break
        node = tree.get(p)
        if node is None:
            continue
        lines.append("%d+%d|%s" % (start(p), 2 ** p[0], flat(node["text"])))
    context = "<chat>\n" + "\n".join(lines) + "\n</chat>"
    ruler = "-" * NODE
    if part[0] == 0:
        i = part[1]
        row = main[i]
        source = byte_cut("%s: %s" % (row["kind"], row["text"]), SOURCE_CAP)
        call = call_of(main, i)
        call_block = ""
        if call is not None:
            call_text = byte_cut("tool: " + main[call]["text"], CALL_CAP)
            call_block = (
                "<call> is the tool call that message %d answers (message %d, which has its own line): context, like <chat>.\n"
                "<call>\n%s\n</call>\n" % (i, call, call_text)
            )
        instruction = (
            "Compaction: compress message %d into one line of at most %d bytes\n"
            "(about 70 words), the length of this ruler:\n%s\n"
            "Summarize only what message %d itself says, does, proposes, or asks, as a record in the past tense (\"asked whether to\u2026\", \"offered to\u2026\"). Any reply or later outcome belongs to its own line.\n"
            "%s<input>\n%s\n</input>" % (i, NODE, ruler, i, call_block, source)
        )
        kind = row["kind"]
    else:
        left = (part[0] - 1, 2 * part[1])
        right = (part[0] - 1, 2 * part[1] + 1)
        source = byte_cut(flat(tree[left]["text"]) + "\n" + flat(tree[right]["text"]), SOURCE_CAP)
        label = lambda p: "%d+%d" % (start(p), 2 ** p[0])
        instruction = (
            "Compaction: merge lines %s and %s, adjacent, into one line of at most\n"
            "%d bytes (about 70 words), the length of this ruler:\n%s\n"
            "<chat> may hold their messages, %d to %d, in more detail: take details\n"
            "of them from there too.\n"
            "<input>\n%s\n</input>" % (label(left), label(right), NODE, ruler, start(part), start(part) + 2 ** part[0] - 1, source)
        )
        kind = "merge"
    return {
        "type": "leaf" if part[0] == 0 else "merge",
        "kind": kind,
        "part": {"l": part[0], "i": part[1]},
        "system": system,
        "task": context + "\n\n" + instruction,
        "source": source,
    }


def cmd_build_cases(args):
    main, tree, parts = load_profile(Path(args.profile))
    system = json.load(open(LIVE_CAPTURE, encoding="utf-8"))["messages"][0]["content"]
    selections = [
        ("leaf-user-3454", (0, 3454)),
        ("leaf-talk-3707", (0, 3707)),
        ("leaf-tool-3709", (0, 3709)),
        ("leaf-echo-3710", (0, 3710)),
        ("leaf-work-1942", (0, 1942)),
        ("leaf-big-487", (0, 487)),
        ("merge-l1-88", (1, 88)),
        ("merge-l2-989", (2, 989)),
        ("merge-l3-487", (3, 487)),
    ]
    cases = []
    for name, part in selections:
        if part[0] == 0:
            if part[1] not in main:
                raise SystemExit("missing message %s" % (part,))
        else:
            for child in ((part[0] - 1, 2 * part[1]), (part[0] - 1, 2 * part[1] + 1)):
                if child not in tree:
                    raise SystemExit("missing child node %s for %s" % (child, part))
        case = build_request(main, tree, parts, part, system)
        case["name"] = name
        cases.append(case)
    live = json.load(open(LIVE_CAPTURE, encoding="utf-8"))
    live_user = live["messages"][1]["content"]
    if not isinstance(live_user, str):
        live_user = "".join(p.get("text", "") for p in live_user if isinstance(p, dict))
    cases.append({
        "name": "live-capture",
        "type": "live-merge",
        "kind": "merge",
        "part": None,
        "system": live["messages"][0]["content"],
        "task": live_user,
        "source": "",
    })
    doc = {
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "profile": str(args.profile),
        "system_default": system,
        "cases": cases,
    }
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    json.dump(doc, open(args.out, "w", encoding="utf-8"), indent=2)
    for case in cases:
        print("%-18s %-10s sys=%-5d task=%-7d source=%d" % (
            case["name"], case["kind"], len(case["system"]), len(case["task"]), len(case["source"])))


def http_json(host, port, method, path, payload=None, timeout=900):
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    body = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"}
    conn.request(method, path, body=body, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    return resp.status, json.loads(raw.decode("utf-8", "replace"))


def wait_health(host, port, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, _ = http_json(host, port, "GET", "/health", timeout=3)
            if status == 200:
                return True
        except Exception:
            pass
        time.sleep(0.3)
    return False


def shim_log_tail(log_path, offset):
    if not log_path.exists():
        return []
    data = log_path.read_bytes()[offset:]
    return [line.strip() for line in data.decode("utf-8", "replace").splitlines() if line.strip()]


def kill_pid(pid):
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)


def cmd_run(args):
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    shutil.copy(args.shim_src, work / "shim.py")
    cfg = json.load(open(args.config, encoding="utf-8"))
    cfg_path = work / "config.json"
    json.dump(cfg, open(cfg_path, "w", encoding="utf-8"), indent=2)
    host = cfg["listen"]["host"]
    port = int(cfg["listen"]["port"])
    log_path = work / "logs" / "shim.log"
    log_start = log_path.stat().st_size if log_path.exists() else 0
    env = os.environ.copy()
    env["LLM_ENDPOINT_CONFIG"] = str(cfg_path)
    proc = subprocess.Popen([sys.executable, str(work / "shim.py")], cwd=str(work), env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cases = json.load(open(args.cases, encoding="utf-8"))["cases"]
    results = {}
    try:
        if not wait_health(host, port):
            raise SystemExit("shim did not become healthy on %s:%s" % (host, port))
        for case in cases:
            payload = {
                "model": cfg["backend"]["alias"],
                "messages": [
                    {"role": "system", "content": case["system"]},
                    {"role": "user", "content": case["task"]},
                ],
                "stream": False,
                "temperature": 0.0,
                "max_tokens": int((cfg.get("normalize") or {}).get("max_output_tokens") or 256),
            }
            before = log_path.stat().st_size if log_path.exists() else 0
            started = time.time()
            try:
                status, reply = http_json(host, port, "POST", "/v1/chat/completions", payload, timeout=900)
            except Exception as exc:
                results[case["name"]] = {"error": repr(exc), "ms": round((time.time() - started) * 1000)}
                continue
            elapsed = time.time() - started
            content = ""
            usage = None
            if status == 200:
                choice = (reply.get("choices") or [{}])[0]
                content = ((choice.get("message") or {}).get("content")) or ""
                usage = reply.get("usage")
            else:
                content = json.dumps(reply)[:500]
            results[case["name"]] = {
                "status": status,
                "text": content,
                "bytes": len(content.encode("utf-8")),
                "ms": round(elapsed * 1000),
                "usage": usage,
                "log": shim_log_tail(log_path, before),
            }
            print("%-18s %s %5dms %4dB %s" % (case["name"], status, results[case["name"]]["ms"],
                                               results[case["name"]]["bytes"], content[:90]))
    finally:
        try:
            http_json(host, port, "POST", "/unload", {}, timeout=15)
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            kill_pid(proc.pid)
        for line in shim_log_tail(log_path, log_start):
            match = re.search(r"backend ready .*\(pid (\d+)\)", line)
            if match:
                kill_pid(int(match.group(1)))
    out = {
        "label": args.label,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "model": cfg["backend"]["alias"],
        "normalize": cfg.get("normalize"),
        "backend": {"context": cfg["backend"].get("context"), "parallel": cfg["backend"].get("parallel")},
        "cases": results,
    }
    json.dump(out, open(args.out, "w", encoding="utf-8"), indent=2)
    errors = [name for name, row in results.items() if row.get("status") != 200]
    print("wrote %s; errors=%s" % (args.out, errors or "none"))


def strip_chat(task):
    return CHAT_BLOCK.sub(VIEW_NOTE, task)


def load_api_key():
    models = json.load(open(MODELS_JSON, encoding="utf-8"))
    return models["providers"]["openkodo"]["apiKey"]


def call_judge(api_key, model, effort, user_text, max_tokens=16000, timeout=600):
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": JUDGE_SYSTEM},
            {"role": "user", "content": user_text},
        ],
        "max_tokens": max_tokens,
        "reasoning_effort": effort,
        "stream": False,
    }
    body = json.dumps(payload).encode()
    conn = http.client.HTTPSConnection(JUDGE_HOST, timeout=timeout)
    started = time.time()
    conn.request("POST", "/v1/chat/completions", body=body, headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer " + api_key,
    })
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8", "replace")
    conn.close()
    elapsed = time.time() - started
    if resp.status != 200:
        raise RuntimeError("judge HTTP %s: %s" % (resp.status, raw[:500]))
    data = json.loads(raw)
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    return {
        "content": message.get("content") or "",
        "reasoning": message.get("reasoning_content") or "",
        "finish_reason": choice.get("finish_reason"),
        "usage": data.get("usage"),
        "elapsed_s": round(elapsed, 2),
    }


def parse_verdict(text):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        pass
    match = re.search(r"\{.*\}", text, re.S)
    if match:
        try:
            return json.loads(match.group(0))
        except Exception:
            pass
    return None


def cmd_judge(args):
    cases = json.load(open(args.cases, encoding="utf-8"))
    case_map = {case["name"]: case for case in cases["cases"]}
    run_a = json.load(open(args.run_a, encoding="utf-8"))
    run_b = json.load(open(args.run_b, encoding="utf-8"))
    label_a = args.label_a or run_a.get("label", "A")
    label_b = args.label_b or run_b.get("label", "B")
    api_key = load_api_key()
    spec = cases["system_default"]
    calls = []
    names = list(case_map)
    if args.only:
        names = [n for n in names if n in set(args.only.split(","))]
    for name in names:
        case = case_map[name]
        text_a = run_a["cases"][name]["text"]
        text_b = run_b["cases"][name]["text"]
        orders = [("AB", text_a, text_b), ("BA", text_b, text_a)]
        if args.orders == 1:
            orders = orders[:1]
        for order, first, second in orders:
            user_text = JUDGE_USER.format(spec=spec, request=strip_chat(case["task"]), a=first, b=second)
            try:
                reply = call_judge(api_key, args.model, args.effort, user_text)
            except Exception as exc:
                calls.append({"case": name, "order": order, "error": repr(exc)})
                print("%-18s %s ERROR %r" % (name, order, exc))
                continue
            parsed = parse_verdict(reply["content"])
            row = {
                "case": name,
                "order": order,
                "first_label": label_a if order == "AB" else label_b,
                "second_label": label_b if order == "AB" else label_a,
                "content": reply["content"],
                "parsed": parsed,
                "finish_reason": reply["finish_reason"],
                "usage": reply["usage"],
                "elapsed_s": reply["elapsed_s"],
            }
            calls.append(row)
            if parsed:
                print("%-18s %s winner=%s conf=%s reason=%s" % (
                    name, order, parsed.get("winner"), parsed.get("confidence"), (parsed.get("reason") or "")[:120]))
            else:
                print("%-18s %s unparsed: %s" % (name, order, reply["content"][:200]))
    out = {
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "judge_model": args.model,
        "reasoning_effort": args.effort,
        "labels": {"run_a": label_a, "run_b": label_b},
        "calls": calls,
    }
    json.dump(out, open(args.out, "w", encoding="utf-8"), indent=2)
    print("wrote %s" % args.out)


def normalize_call_scores(call):
    parsed = call.get("parsed")
    if not parsed:
        return None
    first = call["first_label"]
    second = call["second_label"]
    out = {}
    for key, label in (("A", first), ("B", second)):
        scores = parsed.get(key) or {}
        out[label] = {c: int(scores.get(c, 0)) for c in CRITERIA}
    winner = parsed.get("winner")
    if winner == "A":
        out["winner"] = first
    elif winner == "B":
        out["winner"] = second
    else:
        out["winner"] = "tie"
    out["confidence"] = parsed.get("confidence")
    out["reason"] = parsed.get("reason")
    return out


def summarize(judge_doc):
    labels = [judge_doc["labels"]["run_a"], judge_doc["labels"]["run_b"]]
    per_label = {label: {c: [] for c in CRITERIA} for label in labels}
    wins = {label: 0 for label in labels}
    ties = 0
    per_case = {}
    for call in judge_doc["calls"]:
        norm = normalize_call_scores(call)
        if not norm:
            continue
        name = call["case"]
        row = per_case.setdefault(name, {"winners": {}, "scores": {label: {c: [] for c in CRITERIA} for label in labels}})
        row["winners"][call["order"]] = norm["winner"]
        for label in labels:
            for c in CRITERIA:
                per_label[label][c].append(norm[label][c])
                row["scores"][label][c].append(norm[label][c])
        if norm["winner"] == "tie":
            ties += 1
        else:
            wins[norm["winner"]] += 1
    means = {label: {c: round(sum(v) / len(v), 2) if v else None for c, v in scores.items()} for label, scores in per_label.items()}
    overall = {label: round(sum(sum(v) for v in scores.values()) / sum(len(v) for v in scores.values()), 2) for label, scores in per_label.items()}
    return {"labels": labels, "wins": wins, "ties": ties, "means": means, "overall": overall, "per_case": per_case}


def cmd_report(args):
    judge_doc = json.load(open(args.judge, encoding="utf-8"))
    summary = summarize(judge_doc)
    labels = summary["labels"]
    print("%-10s %s  overall" % ("label", " ".join("%-11s" % c for c in CRITERIA)))
    for label in labels:
        row = summary["means"][label]
        print("%-10s %s  %s" % (label, " ".join("%-11s" % row[c] for c in CRITERIA), summary["overall"][label]))
    print("wins", summary["wins"], "ties", summary["ties"])
    for name, row in summary["per_case"].items():
        parts = []
        for label in labels:
            avg = sum(sum(v) for v in row["scores"][label].values()) / sum(len(v) for v in row["scores"][label].values())
            parts.append("%s=%.2f" % (label, avg))
        print("%-18s %-28s %s" % (name, " ".join(parts), row["winners"]))
    if args.out:
        json.dump(summary, open(args.out, "w", encoding="utf-8"), indent=2)


def format_flags(text):
    data = text.encode("utf-8")
    tag = bool(re.match(r"^(user|talk|tool|echo|work|note):", text))
    return {
        "bytes": len(data),
        "under_512": len(data) <= NODE,
        "one_line": "\n" not in text and "\r" not in text,
        "tagged": tag,
    }


def cmd_check(args):
    cases = json.load(open(args.cases, encoding="utf-8"))["cases"]
    baseline = json.load(open(args.baseline, encoding="utf-8"))
    candidate = json.load(open(args.candidate, encoding="utf-8"))
    bad = 0
    for case in cases:
        name = case["name"]
        base = baseline["cases"][name]["text"]
        cand = candidate["cases"][name]["text"]
        flags = format_flags(cand)
        same = base == cand
        ok = flags["under_512"] and flags["one_line"] and flags["tagged"]
        if not ok:
            bad += 1
        print("%-18s %s %4dB one_line=%s tagged=%s same_as_baseline=%s" % (
            name, "OK  " if ok else "WARN", flags["bytes"], flags["one_line"], flags["tagged"], same))
    print("format warnings:", bad)


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("build-cases")
    p.add_argument("--profile", default=str(PROFILE))
    p.add_argument("--out", default=str(REPO / "bench" / "quality" / "cases.json"))
    p.set_defaults(func=cmd_build_cases)

    p = sub.add_parser("run")
    p.add_argument("--cases", default=str(REPO / "bench" / "quality" / "cases.json"))
    p.add_argument("--config", required=True)
    p.add_argument("--shim-src", default=str(REPO / "shim.py"))
    p.add_argument("--work", required=True)
    p.add_argument("--label", required=True)
    p.add_argument("--out", required=True)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("judge")
    p.add_argument("--cases", default=str(REPO / "bench" / "quality" / "cases.json"))
    p.add_argument("--run-a", required=True)
    p.add_argument("--run-b", required=True)
    p.add_argument("--label-a", default=None)
    p.add_argument("--label-b", default=None)
    p.add_argument("--out", required=True)
    p.add_argument("--model", default=JUDGE_MODEL)
    p.add_argument("--effort", default="max")
    p.add_argument("--orders", type=int, default=2)
    p.add_argument("--only", default=None)
    p.set_defaults(func=cmd_judge)

    p = sub.add_parser("report")
    p.add_argument("--judge", required=True)
    p.add_argument("--out", default=None)
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("check")
    p.add_argument("--cases", default=str(REPO / "bench" / "quality" / "cases.json"))
    p.add_argument("--baseline", required=True)
    p.add_argument("--candidate", required=True)
    p.set_defaults(func=cmd_check)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
