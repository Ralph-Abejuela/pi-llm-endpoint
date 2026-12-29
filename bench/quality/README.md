# Compaction quality baseline

Frozen 2026-12-29. Compare future compactor changes against this without redoing the baseline.

## What is frozen

- `cases.json`: 10 real compaction requests. Nine are reconstructed from the live `test` profile (`~/.optchat/profiles/test` main log, tree log and `view.json`) with pi-optchat's exact `compaction()` template and the 3115-character `COMPACT` system prompt: six leaves (user, talk, tool, echo with `<call>`, work, big) and three merges (level 1, 2, 3). The tenth is the captured live merge request from `prompts/live-capture.json`.
- `configs/default.json`: scratch shim config, no `normalize.system` (the shim appends its `COMPACT_NOTE` to `COMPACT`).
- `configs/short.json`: same plus `normalize.system` set to the 321-byte short prompt:
  `You are OptChat's compactor. Answer with exactly one line, at most 512 bytes. Start it with the speaker (user:, talk:, tool:, echo:, note:, work:) and nothing else, then summarize the material in <input> in your own words. Never repeat or continue the input's wording. No preamble, no quotes, no headings, no code fences.`
  Note: the short prompt lost this baseline (2.73 vs 3.48), so `normalize.system` was removed from the shim. This config and its run are kept as the record of the comparison; rerunning it now produces the default behavior.
- `runs/default.json` and `runs/short.json`: qwen3.5-4b Q4_K_M outputs through the shim (context 40960, parallel 1, temperature 0.0, max_tokens 256, normalize enabled with `max_bytes` 640, memory guard disabled), with per-case usage and shim log lines.
- `judge-prompt.txt`: the judge system and user prompt template (placeholders `{spec}`, `{request}`, `{a}`, `{b}`; JSON braces are doubled because it is a Python format string).
- `judge.json`: 20 calls (10 cases x 2 orders, blind A/B) to `openkodo/deepseek-v4.1-flash-1214` with `reasoning_effort: max`, raw content, usage and parsed verdicts.
- `summary.json`: aggregated scores and winners.

## Result

Overall mean of the six 0-5 criteria: **default 3.48, short 2.73**. Winner calls: default 17, short 3, ties 0. Default won both orders on 8 of 10 cases; short won both orders on `merge-l3-487` and split orders on `leaf-big-487` (higher mean score there).

| Criterion | default | short |
|---|---|---|
| recall | 3.40 | 2.55 |
| exactness | 3.70 | 3.20 |
| attribution | 2.95 | 2.05 |
| accuracy | 3.85 | 2.30 |
| usefulness | 3.55 | 2.55 |
| format | 3.40 | 3.75 |

The short prompt improves format compliance (it asks for the speaker tag) but the tag is often wrong: tool calls and echoes get `talk:` or are credited to "the user", and some lines invent a user question. It also drops names, ids and numbers more often. Default lines sometimes omit the kind tag too and one line was cut at 640 bytes.

Two exceptions worth keeping in mind: on `leaf-big-487` short kept the `user:` tag and the user's wording ("deeply", "leaving nothing behind"); on `merge-l3-487` short kept the 55% token-cut finding and "lost speaker tags" that default dropped. On `merge-l2-989` the short run hit the shim's copy check twice and served the fallback line starting with `(not summarized: zoom it)`, which is a hard failure.

## Reusing the baseline

Run the local model on the frozen cases with any config (free, local GPU):

```
python tools/quality-baseline.py run --config <config.json> --work <scratch dir> --label <name> --out <candidate.json>
```

Free format check against the frozen default run (no judge tokens):

```
python tools/quality-baseline.py check --baseline bench/quality/runs/default.json --candidate <candidate.json>
```

Judge a candidate against the frozen default run (spends judge tokens only for the new candidate; the baseline outputs and baseline verdicts stay frozen):

```
python tools/quality-baseline.py judge --run-a bench/quality/runs/default.json --run-b <candidate.json> --label-a default --label-b <name> --out <judge-new.json>
python tools/quality-baseline.py report --judge <judge-new.json>
```

Add `--only case1,case2` to limit cases, `--orders 1` for one order per case.

Rebuild the cases from the profile (only if the case set changes; this rewrites `cases.json`):

```
python tools/quality-baseline.py build-cases --profile "%USERPROFILE%\.optchat\profiles\test" --out bench/quality/cases.json
```
