"""Checks the copy guard and the view reshape on the captured live request, without a model call."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import shim

BAD = "user: read shim.py 584-646; echo: do_POST handles /unload, normalizes via fastpath, logs, dumps Compaction: prompts, proxies with acquire/release, backend_json connects remote. 985+1|pwsh: ps_77d8302f completed; graphs reused 1085; slot release task 1033 (3313 tokens, truncated 0); slot get_avail task -1 (LRU, t_last 10563542); slot launch task 1097 (is_child 0); error: request (34927 tokens) exceeds context (32768 t"
GOOD = ("user read shim.py 584-646; pwsh verified merge.json/merge-s.json keys, edited shim.py to fix "
        "normalization cap, logs show 4244 lines, server restarted twice, backend Qwen3.5-4B running with "
        "fallback passes for 10 GGUF files.")


def main():
    payload = json.loads((ROOT / "prompts" / "live-capture.json").read_text(encoding="utf-8"))
    cfg = shim.CONFIG["normalize"]
    before = sum(len(shim.text_of(m)) for m in payload["messages"])
    dropped = shim.reshape_view(payload, cfg)
    after = sum(len(shim.text_of(m)) for m in payload["messages"])
    whole = shim.prompt_text(payload)
    source = shim.input_source(whole)
    print("reshape: dropped %d chars (%d -> %d), note=%s" % (dropped, before, after, shim.COMPACT_NOTE in payload["messages"][0]["content"]))
    print("source block: %d bytes; prompt now %d chars" % (len(source.encode("utf-8")), len(whole)))
    for name, reply in (("verbatim", BAD), ("paraphrase", GOOD)):
        line, why = shim.normalize(reply, whole, cfg, source)
        print("%-11s bytes=%-4d run=%-4d share=%.2f -> %s" % (
            name, len(reply.encode("utf-8")), shim.longest_run(reply, source) if source else 0,
            shim.copied_share(reply, source or whole), why or ("accepted: " + line[:80])))


if __name__ == "__main__":
    main()
