import argparse
import json
import pathlib
import re

ID_HEAD = re.compile(r"^\s*\d+\+\d+\|")
META = re.compile(r"(compaction:|<input>|</input>|output unseen|here is|sure,|certainly)", re.I)


def flags(record):
    text = record["text"]
    out = []
    if "\n" in text.strip():
        out.append("MULTILINE")
    if len(text.encode()) > 512:
        out.append("OVER512")
    if ID_HEAD.match(text):
        out.append("IDHEAD")
    if META.search(text[:160]):
        out.append("META")
    if not text.strip():
        out.append("EMPTY")
    if record["finish"] == "length":
        out.append("TRUNCATED")
    if record["error"]:
        out.append("ERROR")
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", default=str(pathlib.Path(__file__).resolve().parent.parent / "logs" / "compare.jsonl"))
    parser.add_argument("--show", type=int, default=600)
    parser.add_argument("--model", default=None)
    parser.add_argument("--case", default=None)
    args = parser.parse_args()

    path = pathlib.Path(args.json)
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if args.model:
        records = [r for r in records if r["model"] == args.model]
    if args.case:
        records = [r for r in records if r["case"] == args.case]

    print("%-18s %-13s %6s %6s %5s %-28s" % ("model", "case", "total", "bytes", "reas", "flags"))
    for record in records:
        print("%-18s %-13s %6.2f %6d %5d %-28s" % (
            record["model"], record["case"], record["total_s"], record["bytes"],
            record["reasoning_bytes"], ",".join(flags(record)) or "ok"))
    print()
    for record in records:
        print("--- %s / %s (%d bytes) ---" % (record["model"], record["case"], record["bytes"]))
        if record["error"]:
            print("   ERROR " + record["error"][:300])
            continue
        print("   " + record["text"][:args.show].replace("\n", "\\n"))


if __name__ == "__main__":
    main()
