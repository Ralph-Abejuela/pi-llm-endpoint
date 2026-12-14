"""Checks the deterministic fallback line against every recorded compaction prompt."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import shim  # noqa: E402

MAX = int((shim.CONFIG.get("normalize") or {}).get("max_bytes", 640))


def main():
    failures = 0
    for path in sorted((ROOT / "prompts").glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload.get("task"), str):
            text = payload["system"] + "\n" + payload["task"]
        else:
            text = " ".join(shim.text_of(m) for m in payload.get("messages") or [])
        block = list(shim.INPUT_BLOCK.finditer(text))
        if not block:
            print("%-28s no <input> block, skipped" % path.name)
            continue
        source_bytes = len(block[-1].group(1).encode("utf-8"))
        line, how = shim.fallback_line(text, shim.CONFIG.get("normalize") or {})
        if line is None:
            print("%-28s FAIL none (%s)" % (path.name, how))
            failures += 1
            continue
        line_bytes = len(line.encode("utf-8"))
        problems = []
        if line_bytes > MAX:
            problems.append("over %d bytes" % MAX)
        if line_bytes >= source_bytes:
            problems.append("not smaller than the source")
        if "\n" in line:
            problems.append("multiline")
        if shim.ID_PREFIX.match(line):
            problems.append("keeps its id head")
        print("%-28s src %6d -> %3d bytes  %-8s %s %s" % (
            path.name, source_bytes, line_bytes, how,
            "pass" if not problems else "FAIL " + ", ".join(problems), line[:70]))
        failures += 1 if problems else 0
    print("failures:", failures)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
