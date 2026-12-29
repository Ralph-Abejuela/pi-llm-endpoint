# pi-llm-endpoint

An OpenAI-compatible endpoint that keeps your GPU free until something needs it.

A ~23 MB Python shim listens on `127.0.0.1:8080`, starts `llama-server` on the first
request, proxies the call, repairs the answer, and unloads the model after three idle
minutes. No service runs between calls. Nothing is loaded at login.

Built for [pi-optchat](https://github.com/Ralph-Abejuela/pi-optchat)'s compactor, but any
OpenAI client can use it. Points 1 to 6 below are the requirements it was built against,
measured on an RX 6800.

## Requirements

- Python 3.9 or newer. Standard library only, no packages to install.
- A `llama-server` binary from [llama.cpp](https://github.com/ggml-org/llama.cpp), any build
  with `-kvu` support (2025 or later). On Windows, LM Studio's bundled backends work and
  are the easiest way to get a ROCm or CUDA build.
- A GGUF model that follows instructions and can stop on its own. See
  [Recommended models by VRAM](#recommended-models-by-vram).
- Windows or POSIX. The endpoint code runs on both; the test scripts are PowerShell 7 and
  Windows-specific (`Get-CimInstance`, GPU counters). The POSIX kill path compiles here but
  was not exercised, since this machine is Windows.
- Node 20+ or bun only to regenerate the benchmark prompts.

## Quick start

```powershell
git clone https://github.com/Ralph-Abejuela/pi-llm-endpoint
cd pi-llm-endpoint
Copy-Item config.example.json config.json
notepad config.json          # set backend.exe and backend.model_path
python shim.py               # use pythonw instead to hide the console
```

`config.json` is git-ignored, so your paths stay local. Paths may use `~` and environment
variables (`%USERPROFILE%` on Windows, `$HOME` elsewhere); the shim expands them.

On POSIX, `backend.path_prepend` appends to `PATH` with the right separator automatically.
Set it when the ROCm or CUDA runtime DLLs are not on your path.

First request through the shim:

```powershell
Invoke-RestMethod http://127.0.0.1:8080/v1/chat/completions -Method Post `
  -ContentType 'application/json' `
  -Body '{"model":"qwen3.5-4b","messages":[{"role":"user","content":"hi"}],"max_tokens":16}'
```

The first call loads the model (5 to 10 s depending on the model), every later call is
served from it, and three idle minutes drop it.

## Recommended models by VRAM

The plugin's largest prompt is 35,296 tokens, so a full plugin workload needs a context of
at least 40K. Anything smaller works for chat and for small compactions, and fails on the
big ones.

Sizes are the actual Q4_K_M files on Hugging Face, checked 2026-12-15. "Tested" means it ran
this endpoint's real compaction prompts on the RX 6800 below.

| VRAM | Model | File | Context | Parallel | Tested here |
| --- | --- | --- | --- | --- | --- |
| 4 GB | `Qwen3.5-2B-Q4_K_M` | 1.19 GB | 8192 | 2 | no, fits by arithmetic |
| 8 GB | **`Qwen3.5-4B-Q4_K_M`** | 2.55 GB | 32768 | 2 | yes, **3/3 clean** |
| 16 GB | `Qwen3.5-9B-Q4_K_M` | 5.29 GB | 65536 | 4 | no, fits by arithmetic |
| 16 GB | `Qwen3.5-4B-Q4_K_M` | 2.55 GB | 65536 | 4 | yes, the config in this repo |

Why the same family at every tier: the chat template, the thinking switch
(`enable_thinking`) and the instruction-following behaviour carry over, so a config proven
at one size transfers. Qwen3.5-4B produced one acceptable line on all three compaction
cases; the other six models tried did not (table under [measured](#model-sweep)).

The arithmetic behind the table, measured on this endpoint with Qwen3.5-4B, f16 KV, ROCm:

- weights plus compute buffers: **about 3.4 GB** (2.55 GB file plus ~0.8 GB of buffers)
- KV cache: **about 33 MB per 1K tokens** at f16 (measured 3395 MB at 16K, 3925 MB at 32K)

So at 32K the 4B needs about 4.5 GB, at 64K about 5.6 GB, which matches the 6.9 to 7.1 GB
of total GPU memory once the desktop's own 1.3 GB is included. A 9B roughly doubles the KV
term, which is why 16 GB buys 64K for a 9B and not 128K.

Levers, in the order they save memory:

1. `backend.context`: the single biggest item. 32768 instead of 65536 halves the KV.
2. `backend.parallel`: with `kv_unified: true` the cache is shared, so extra slots are
   nearly free. Without it, KV multiplies by the slot count.
3. `backend.kv_cache_type: "q8_0"` halves KV again, and requires flash attention. On Vulkan
   this was 5x slower in prefill, so keep `f16` unless you are out of memory.
4. A smaller model file.

If your card is an AMD RX 6000 series on Windows, the backend build matters more than the
model choice: see [traps](#traps-that-cost-me-a-day).

## Configuration

`config.json` keys the shim reads:

| Key | Meaning |
| --- | --- |
| `listen.host`, `listen.port` | where the endpoint answers, default `127.0.0.1:8080` |
| `backend.exe` | `llama-server` binary, absolute path or a name on `PATH` |
| `backend.model_path`, `backend.alias` | GGUF file and the model id clients pass |
| `backend.port` | preferred llama-server port, not exposed. If another process already listens there, the shim picks the next free port and logs the fallback |
| `backend.context` | total context, `-c`. With `kv_unified` one request may use all of it |
| `backend.parallel` | slots, `-np`. Concurrent prompt tokens must stay under `context` |
| `backend.kv_unified` | one shared KV cache across slots, `-kvu` |
| `backend.flash_attn` | `on`/`off`/`auto`, `-fa`. Required for quantized KV |
| `backend.kv_cache_type` | `f16` or `q8_0`, `-ctk`/`-ctv` |
| `backend.ubatch` | `-ub`. 2048 measured fastest on the RX 6800; 512 on the 8 GB laptop commits ~1.7 GB less host memory at 2.8K tok/s prefill; 4096 was 5x slower |
| `backend.cache_ram_mb` | host prompt-cache cap in MiB, `--cache-ram`. `0` stops idle slot states being saved to RAM. llama-server defaults to 8192, which grew its commit from 6.7 to 13.2 GB here; the example sets 0 |
| `backend.path_prepend` | directories put in front of the child's `PATH` |
| `backend.env` | extra environment variables for the child process |
| `backend.chat_template_kwargs` | merged into every request, e.g. `enable_thinking: false` |
| `backend.extra_args` | any further llama-server flags |
| `idle_timeout_s` | unload after this many idle seconds |
| `startup_timeout_s` | give up on a backend that never becomes healthy |
| `max_tokens_cap` | per-request `max_tokens` ceiling |
| `memory_guard.*` | see [memory guard](#memory-guard). Defaults: `enabled` true, `min_free_mb` 2560, `min_commit_mb` 8192, `unload_below_free_mb` 512, `unload_below_commit_mb` 1536, `cooldown_s` 60 |
| `normalize.*` | see [output normalizer](#output-normalizer) |
| `warmup` | one 1-token call after load, so the first real call is not the cold one |
| `dump_request` | write compacting requests to `logs/last-request.json` for debugging |

## Memory guard

llama-server's own memory is not bounded by the model size. On this Windows/CUDA
machine a 4B Q4 model at 32K context committed 6.7 GB of private memory fresh, and the
default 8 GB host prompt cache (`--cache-ram`, filled with idle slot states) grew that
to 13.2 GB after heavy compaction traffic, while Task Manager showed under 1 GB working
set. Two changes keep the endpoint from taking the machine down:

- `backend.cache_ram_mb: 0` passes `--cache-ram 0`, so idle slots are not saved to host
  RAM. Measured: private commit stayed at ~5.1 GB across four varied compaction requests
  instead of climbing ~300 MB each. `backend.ubatch: 512` takes another ~1.7 GB off, since
  the per-token output buffer scales with ubatch.
- `memory_guard` reads available RAM and commit charge (`GlobalMemoryStatusEx` on
  Windows, `/proc/meminfo` on Linux) before every backend start and every two seconds
  while the backend is loaded.

Before loading, the guard refuses with `MemoryGuardError` when available RAM is under
`min_free_mb` (2560, the 512 MB floor plus the ~1.8 GB a load takes here) or available commit
is under `min_commit_mb` (8192). While loaded, it
unloads the backend when free RAM drops below `unload_below_free_mb` (512) or free commit
drops below `unload_below_commit_mb` (1536), then blocks reloads for `cooldown_s` (60).
A compaction request that hits the guard gets the same marked fallback line as an unusable
model answer (`(not summarized: zoom it) ...`), so the caller's tree build continues and
no model is started. Other requests get a 503 with the guard message. `/status` reports
`memory` and `memory_guard` (thresholds and remaining cooldown). Set
`memory_guard.enabled` to false to turn it off.

## Recommended client setup

For pi-optchat, add the endpoint to `~/.pi/agent/models.json` and point the profile's
compactor at it. Pi reads the registry at startup, so restart it after editing.

```json
{
  "providers": {
    "local": {
      "type": "openai",
      "baseUrl": "http://127.0.0.1:8080/v1",
      "apiKey": "none",
      "models": [{ "id": "qwen3.5-4b", "contextWindow": 65536, "maxTokens": 1024 }]
    }
  }
}
```

```json
{ "compactor": { "provider": "local", "model": "qwen3.5-4b", "thinking": "low" } }
```

Keep `normalize.max_bytes` equal to the profile's `summaryAcceptBytes` (640 by default) and
`backend.context` above the largest prompt the plugin sends.

## Output normalizer

The endpoint rewrites completions before the client sees them, so line rules are met
without touching the client. It only runs on requests whose text contains `compaction`
(`normalize.match`), so plain chat traffic passes through untouched.

Before any model call:

- **unwrap** `content` when it arrives as an array of text parts, so the backend reads
  plain text instead of a JSON list
- **drop the view**: every `<chat>` block becomes a one-line placeholder, and the system
  message gains one instruction (write it in your own words, never continue the input, stop
  before 400 characters). The task's `<input>` holds the material. On a captured live merge
  request this was **29,421 → 5,176 chars**, 9,219 → ~1,300 prompt tokens.
- **fast path, no backend call**: when the task's `<input>` is one or two lines that already
  fit `normalize.max_bytes`, it is returned as the answer. Identity for a short message is
  lossless and the GPU is never touched. A test run with a deliberately missing model file
  served 3 of 3 identity summaries with 0 backend starts.

Repairs, form only:

- strip code fences and empty or label-only lines (`Summary:`, `Result:`)
- strip an `id+n|` or `id|` prefix copied out of the view
- join multiline output into one line
- trim to `normalize.max_bytes` at the last sentence or word boundary, marked with `…`

Rejected, replaced by a fallback line instead of an error:

- empty, or under 12 bytes
- meta or instruction echo (`I cannot…`, `Compaction:`, `<chat>`, `Here is…`)
- **copied from the input**: a verbatim run of 200+ characters (`copy_run`), or a reply at
  least 70% of the source's length with 60% of its four-word sequences present
  (`copy_share`). Both are measured against the `<input>` block, not the whole prompt. The
  earlier rule compared against the prompt and refused real merges: a 224-byte paraphrase
  scored 0.84 there while a 710-byte paste scored 0.95.
- more than twice the byte budget
- a fragment under 60 bytes for a prompt over 4000 characters

A 502 aborts the caller's whole tree build, so when both attempts fail the shim answers
with `(not summarized: zoom it) ` plus the start of the input, cut at a sentence boundary and
sized to three quarters of the source. The caller stores it, and the view stays readable.

Mechanics:

- one retry at `normalize.retry_temperature` (0.3). Temperature 0 is deterministic, so a
  refusal would otherwise repeat identically.
- refusals are memoized for 15 minutes per prompt hash, so a client that retries five times
  costs no GPU time and a rejected node never wakes the model.
- the shim forces `temperature 0`, `stop: ["\n"]`, `max_tokens 256`, then reports
  `finish_reason: stop` with the backend's `usage`, so client token accounting still works.

## Measured

RX 6800 16 GB, Ryzen 7 5700X3D, 32 GB RAM, Windows. Scripts under `tools/`, raw output under
`logs/` (git-ignored).

| # | Requirement | Result |
| --- | --- | --- |
| 1 | Idle frees VRAM and RAM | `/unload` → 0 backend processes, GPU 7.1 GB → 1.3 GB. The idle timer does the same after 180 s. |
| 2 | Idle footprint under 50 MB | Shim 23.3 MB working set, 14.3 MB private, no backend process |
| 3 | A call starts the server from nothing | Scheduled task started the shim in 0.64 s, first call answered in 5.4 to 6.0 s including the model load |
| 4 | Parallel requests | 4 simultaneous calls, 4/4 ok, slowest 0.31 s |
| 5 | Summarization under 60 s | `leaf-small` (2072 tok), `merge` (3326 tok), `leaf-toolcall` (3550 tok) in 4.0 to 5.7 s; worst case `leaf-big` (35,296 tok) in 31.1 s, prefill 1484 tok/s. Live: 6.8 s average, 17.0 s max |
| 6 | Client unchanged, endpoint only | pi-optchat untouched; only `models.json` and the profile's compactor entry changed |

### Model sweep

Seven models were tried against the plugin's own compaction prompts; the six that completed a
scored run (`tools/compare.ps1`, scored by `tools/score.py`) are below. A pass means one
line, under 512 bytes, no prompt echo.

| Model | Size | Verdict |
| --- | --- | --- |
| **Qwen3.5-4B Q4_K_M** | 2.55 GB | 3/3 clean single lines, 4.0 to 5.7 s |
| Ornith-1.5-9B Q4_K_M | 5.38 GB | multiline, `12+13\|` preface, 559 B over cap |
| MiniCPM5-2B Q4_K_M | 1.45 GB | restates the task instead of summarizing |
| Spark-X2.6-4B Q4_K_M | 3.30 GB | 1127 to 3970 B, truncates at the token cap |
| Nanbeige4.3-3B Q4_K_M | 2.60 GB | 40 to 51 s per call, echoes `<input>` |
| qwen2.5-0.5B Q4_K_M | 0.46 GB | parrots the prompt, 27 B replies |
| MiniCPM5-15B-A2.5B Q4_K_M | 8.49 GB | downloaded, no completed run |

### Backend sweep

Same 8225-token prompt and the same 35,296-token prompt, Qwen3.5-4B:

| Backend | 8225 tok prefill | 35296 tok prefill |
| --- | --- | --- |
| llama.cpp 11459, Vulkan, `-fa on`, q8_0 KV | 306 tok/s (26.8 s) | 282 s |
| llama.cpp 11459, Vulkan, `-fa off`, f16 KV, ub 2048 | 1744 tok/s (4.7 s) | collapses past 16K |
| LM Studio 2.21.0, **ROCm**, `-fa on`, f16 KV, ub 2048 | 2155 tok/s (3.8 s) | **1484 tok/s, 23.8 s** |

## Traps that cost me a day

- **Vulkan has a prefill cliff around 16K tokens on this GPU.** `Failed to allocate pinned
  memory (ErrorOutOfDeviceMemory)` at load, then prefill falls from 1433 to 557 tok/s and
  keeps dropping. The 35K prompt took 282 s. The same prompt on ROCm took 23.8 s.
- **On Vulkan, `-fa on` with quantized KV is about 5x slower than `-fa off` with f16 KV.**
  Quantized KV requires flash attention, so `-fa off` forces `f16`.
- **`-ub 4096` is 5x slower than `-ub 2048` here.**
- **ROCm 7 (LM Studio `vendor v6`) does not detect gfx1030** (`no ROCm-capable device`).
  ROCm 6 (`vendor v5`) does. Newer is not better on RDNA2.
- **Models that think by default spend the whole token budget on reasoning** and return an
  empty answer. `chat_template_kwargs: {"enable_thinking": false}` fixes it, and the shim
  applies it to every request. A sampling temperature of 0.2 also degraded this model's
  compaction output to 21 bytes on long prompts, hence the forced `temperature 0`.
- **Eight slots do not help.** Eight concurrent 7 to 8 K-token prompts exhaust a 65536-token
  unified cache (`failed to find free space in the KV cache`, then `Context size has been
  exceeded` for the whole batch). Four is the safe maximum for this prompt size.
- **`--cache-reuse` scans for prefixes instead of reusing them** (one slot logged 135 tokens
  at 34.76 tok/s). Per-slot prompt caching works without it: `cached_tokens 1963/1967`.
- **A 502 from the endpoint aborts the caller's tree build.** That is why unusable answers
  become a marked fallback line rather than an HTTP error.
- **Windows can reserve the port before you do.** Hyper-V, WinNAT or Docker reserve blocks of
  ports; binding `127.0.0.1:8080` then fails with `WinError 10013`, and the client only sees
  `Connection refused`. Check `netsh interface ipv4 show excludedportrange protocol=tcp` and
  move `listen.port` and `backend.port` outside the listed ranges (this machine uses `18080`
  and `18081`). The shim logs `cannot listen on host:port: ...` when the listen port itself
  is excluded.
- **llama-server's host commit is the crash risk, not its working set.** With the default
  `--cache-ram 8192` and `-ub 2048` the 4B server held 13.2 GB of private commit after
  compaction traffic (6.7 GB fresh) while its working set stayed under 1 GB. The memory
  guard and `cache_ram_mb: 0` exist for that.
- **A stranger on the backend port is not your backend.** Another server (Strata, for
  example) on `backend.port` answers `/health` with 200, so a health check that only looks
  at the status marks the model ready in 0.0 s and every call returns 404 `model_not_found`.
  The shim checks `/v1/models` for the configured alias before declaring the backend ready,
  and falls back to the next free port when the configured one is taken.

## Autostart

Windows, per-user scheduled task at logon. This machine runs it, so after a reboot the
endpoint answers without anyone logging into anything else:

```powershell
pwsh -File tools/install-autostart.ps1            # registers task llm-endpoint
pwsh -File tools/install-autostart.ps1 -Remove    # removes it
```

The script looks for `pythonw.exe` next to any Python it can resolve (PATH, `py.exe`, the
registry, uv, scoop, conda, the usual install dirs), checks that the file is a GUI-subsystem
exe, and only then registers it, so no console window appears at logon even when `pythonw`
is not on PATH. If no `pythonw.exe` exists at all it writes `shim-hidden.vbs` and runs it
through `wscript.exe`, which starts `python.exe` with the window hidden. `-Pythonw <path>`
pins the interpreter directory.

Linux, systemd user unit. Not tested here, copy the paths you use:

```ini
# ~/.config/systemd/user/llm-endpoint.service
[Unit]
Description=llm-endpoint
[Service]
ExecStart=%h/pi-llm-endpoint/.venv/bin/python %h/pi-llm-endpoint/shim.py
Restart=on-failure
[Install]
WantedBy=default.target
```

## Files

- `shim.py` the endpoint: lazy backend start, `max_tokens` cap, `chat_template_kwargs`,
  normalizer, SSE relay, idle unload, memory guard, log rotation
- `config.example.json` copy to `config.json` and edit
- `tools/test-memory-guard.py` gates a low-memory start, the cooldown, and the fallback-line response without a model
- `tools/make-prompts.ts` builds the four compaction cases from a pi-optchat checkout
- `tools/bench.py` SSE load tester (`--case`, `--repeat`, `--concurrency`, `--json`)
- `tools/score.py` flags bad compactor output (multiline, over 512 B, meta, empty)
- `tools/selftest.ps1` the six requirements above, measured
- `tools/measure-big.ps1` worst-case compaction through the shim, with GPU memory
- `tools/verify-boot.ps1` kills everything, starts the task, times the first call
- `tools/install-autostart.ps1` the logon task
- `tools/get-gguf.ps1`, `tools/download-gguf.ps1` resumable Hugging Face downloads
- `tools/compare.ps1`, `tools/prefill-probe.ps1`, `tools/rocm-probe.ps1`, `tools/probe3.ps1`,
  `tools/abtemp.py` the sweeps behind the tables above. These carry one machine's paths at
  the top; edit before use.

## Commands

```powershell
# state, and unload now
Invoke-RestMethod http://127.0.0.1:8080/status
Invoke-RestMethod http://127.0.0.1:8080/unload -Method Post

# regenerate the benchmark prompts from your pi-optchat checkout
$env:PI_OPTCHAT = 'C:\path\to\pi-optchat'; bun run tools/make-prompts.ts
```

## License

MIT. See `LICENSE`.
