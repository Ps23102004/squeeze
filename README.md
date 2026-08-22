# squeeze

Compress tool output before your expensive model ever sees it.

## The problem

Agent tool results — bash dumps, grep output, file reads, HTML — are the single
biggest consumer of context in a long agent session. Most of that text is
noise: ANSI color codes, repeated lines, `node_modules/` listings, and files
the agent already read once this session. squeeze strips that out
deterministically, for free, before any model call, and proves it didn't
delete something the agent needed with a fidelity check.

## Install

Stdlib only, no dependencies. Clone it and run it with `python3`:

```bash
git clone /Users/parthsingh/Developer/squeeze
cd squeeze
python3 -m squeeze --help
```

## Use

```bash
python3 -m squeeze eval /path/to/transcript.jsonl
```

Replays every tool result in a real Claude Code `.jsonl` transcript through
the pipeline and prints a savings/fidelity table. Add `--no-llm` to skip the
local model and get results instantly (zero model calls). `--limit N` still
exists for sampling the first N tool results, but with the model kept warm
(`keep_alive` is baked into every call, see "How it works") a full real
session's LLM pass finishes in a few minutes — you may not need `--limit`
at all, as long as nothing else is hitting Ollama concurrently (it
serializes requests, so concurrent jobs queue behind each other and
everything looks slow).

The other subcommand is the actual production path — see "Wiring it up"
below:

```bash
some_noisy_command | python3 -m squeeze filter
```

## What it found

### Headline: an ordinary coding session

The representative case squeeze is built for — a real Claude Code coding
session (`9c197e4c-c2a6-4465-900b-f9cde6c0b5a1.jsonl`, 219 tool_result
blocks, 657KB of tool text, **zero image blocks** — top tools Bash 108 /
Edit 29 / Agent 21 / Write 11 / Read 10, ordinary shell-and-file work).

Free prefilters only (`--no-llm`, instant, zero model calls, **full
session**):

```
squeeze eval -- 219 tool_result blocks processed

tool                          n      orig_tok     prefilt_tok   %pre     fidelity
----------------------------  -----  -----------  ------------  -------  --------
Bash                          108    61895        61481         0.7%     100.0%
mcp__gbrain__query             9     48861        47120         3.6%     97.0%
Read                           10     19402        16713         13.9%    83.2%
ExitPlanMode                   3     13679        6440          52.9%    58.5%
Agent                          21     13396        10923         18.5%    92.2%
Workflow                       6     2001         2001          0.0%     100.0%
Edit                          29     1501         682           54.6%    21.9%
AskUserQuestion                5     1470         1470          0.1%     100.0%
SendMessage                   11     1080         627           41.9%    50.3%
Write                         11     566          566           0.0%     100.0%
WebFetch                       1     257          257           0.0%     100.0%
Skill                          1     234          16            93.2%    100.0%
ScheduleWakeup                 3     124          124           0.0%     100.0%
mcp__gbrain__recall             1     7            7             0.0%     100.0%
----------------------------  -----  -----------  ------------  -------  --------
TOTAL                          219   164479       148432        9.8%     91.2%
```

**Free prefilters alone: 9.8% off, 91.2% fidelity, in 0.17 seconds with zero
model calls, over the FULL 219-call session.** `Edit`'s 54.6% comes almost
entirely from deduping the repeated "file updated successfully"
confirmations Claude Code appends after every edit; `ExitPlanMode`'s 52.9%
and `Skill`'s 93.2% come from middle-truncating long plan/skill dumps.

Plus the local LLM pass (`gemma4:e2b-mlx`, `think: false`, `num_predict=400`,
`temperature=0`, via Ollama) — **full session, all 219 calls**, no sampling,
~3m25s wall-clock now that the model is fixed (see "How it works" for why
that matters):

```
squeeze eval -- 219 tool_result blocks processed

tool                          n      orig_tok     prefilt_tok   llm_tok    %pre     %llm     fidelity  llm_fail
----------------------------  -----  -----------  ------------  ---------  -------  -------  --------  --------
Bash                          108    61895        61481         31667      0.7%     48.8%    68.4%     0/23
mcp__gbrain__query              9    48861        47120         2761       3.6%     94.3%    13.2%     0/8
Read                           10    19402        16713         4421       13.9%    77.2%    24.6%     0/6
ExitPlanMode                    3    13679        6440          1229       52.9%    91.0%    11.9%     0/2
Agent                          21    13396        10923         7070       18.5%    47.2%    57.1%     0/3
Workflow                        6    2001         2001          2001       0.0%     0.0%     100.0%    0/0
Edit                           29    1501         682           682        54.6%    54.6%    21.9%     0/0
AskUserQuestion                 5    1470         1470          1470       0.1%     0.1%     100.0%    0/0
SendMessage                    11    1080         627           627        41.9%    41.9%    50.3%     0/0
Write                          11    566          566           566        0.0%     0.0%     100.0%    0/0
WebFetch                        1    257          257           257        0.0%     0.0%     100.0%    0/0
Skill                           1    234          16            16         93.2%    93.2%    100.0%    0/0
ScheduleWakeup                  3    124          124           124        0.0%     0.0%     100.0%    0/0
mcp__gbrain__recall              1    7            7             7          0.0%     0.0%     100.0%    0/0
----------------------------  -----  -----------  ------------  ---------  -------  -------  --------  --------
TOTAL                          219   164479       148432        52902      9.8%     67.8%    42.3%     0/42
```

Real, measured, not extrapolated: **67.8% off with the LLM pass, 42.3%
blended fidelity, 0 compression failures out of 42 attempts** (the `llm_fail`
column — see "How it works" for exactly what that guards against). The
`0/42` is the empty-response guard reporting a clean run, not an assumption.

The fidelity drop from 91.2% (prefilters) to 42.3% (plus LLM) is the honest
finding, and it has a clear cause: `num_predict=400` is a **fixed** output
budget regardless of input size. `mcp__gbrain__query`'s 9 calls average over
5,400 input tokens each, get crushed to ~300 tokens each (94.3% off) — great
compression, but at that ratio most literal paths/numbers don't survive
(13.2% fidelity). `Edit` never even reaches the LLM stage (its prefiltered
output is under the 4,000-char threshold), so its fidelity there is identical
to the prefilter-only number. Read that as: **the free prefilter stage is a
safe default for everything; the LLM stage is a size/fidelity trade-off you
reach for deliberately on individual large results, not a blanket setting.**

### Second finding: where context actually goes in a browser-automation session

A different real session (`31b6ec59-3405-458c-8181-b213fc881610.jsonl`,
1,191 tool_result blocks, heavy `mcp__claude-in-chrome__*` use) makes a
different point. Its tool_result payload is 13.6M characters total, but
**12.3M of that (92%) is base64 screenshot data** from
`mcp__claude-in-chrome__computer` calls (128 images) — squeeze intentionally
never touches image/document blocks (see Limitations), so text compression
there only ever has **1,182,560 characters (8% of the session)** to work
with in the first place:

```
squeeze eval -- 1191 tool_result blocks processed (--no-llm, full session)
TOTAL                         1191   295792       272589        7.8%     94.8%
```

Free prefilters: 7.8% off, 94.8% fidelity — a smaller percentage than the
coding session, but that's not squeeze underperforming; it's a finding about
**where the context budget actually went**. On a browser-automation session,
squeeze's honest ceiling is bounded by the 8% of the session that's text at
all — the other 92% is a screenshot-compression problem, not a text one, and
out of scope here.

## How it works

1. **Prefilters** (`squeeze.prefilter`, all free, all deterministic), applied
   in order:
   - strip ANSI escape codes
   - content-hash dedup: if this exact text (post-ANSI-strip) already came
     out of an earlier tool call this session, replace it with
     `[identical to output of tool_use <id>]` instead of repeating it
   - collapse whitespace runs and trailing spaces
   - drop listing lines that mention `node_modules/`, `.git/`,
     `__pycache__/`, `dist/`, `.venv/`
   - collapse runs of 3+ identical consecutive lines to
     `first copy + "... N identical lines omitted"`
   - middle-truncate anything still over ~220 lines: keep the first 150 +
     last 50, note how many were cut
2. **Optional local-LLM pass** (`--model gemma4:e2b-mlx` by default, via
   Ollama's `/api/generate`): only fires on results still over 4,000
   characters after the prefilters. Prompted to preserve every path, number,
   and error string verbatim and drop narrative filler. Called with
   `"think": false`, `"temperature": 0`, `"num_predict": 400`, and
   `"keep_alive": "30m"`. Two things learned the hard way while building
   this:
   - **Ollama serializes requests, and per-call cost is dominated by model
     reload, not inference.** A cold/evicted model measured 2.95–4.70s per
     call, almost all of it `load_duration` (2.7–4.3s reloading into
     memory/VRAM) against an `eval_duration` of ~88ms of actual generation.
     Worse: Ollama runs one request at a time, so if anything else on the
     box is hitting it concurrently, your calls queue up behind whatever's
     already running — one measurement here went from 0.27s to 25s under
     concurrent load and back to 0.47s once the box was quiet again, with
     no change to the model or the request. The fix is `keep_alive` (set to
     `"30m"` here, so the model stays resident between calls) and not
     running other Ollama jobs at the same time as an `eval` pass. If you
     swap in a different local model and `eval` suddenly crawls, check for
     concurrent Ollama load and a cold model before assuming squeeze's code
     is the bottleneck.
   - **Without `"think": false`, a thinking model spends its entire
     `num_predict` budget on hidden reasoning and returns an empty string.**
     Reproduced directly: `num_predict=8` with thinking on returns `''`;
     `think=False` with the same budget returns real text. For a compression
     tool this is a specific, dangerous failure mode — an empty result looks
     like a spectacular ~100% saving while having silently destroyed the
     content. `llm_summarize` guards against it explicitly (next point), and
     if Ollama is unreachable entirely the call also degrades to a no-op —
     either way the pipeline never crashes and never silently loses data.
   - **Compression failure guard**: if the model's response is empty or
     shorter than 10 characters (`LLM_MIN_OUTPUT_CHARS`), `llm_summarize`
     treats it as a failed call, not a saving, and falls back to the
     prefiltered text. `eval`'s `llm_fail` column reports `<failed>/<tried>`
     per tool so a silent empty-response regression would show up as a
     nonzero count instead of an inflated savings number.
3. **Fidelity guard** (`squeeze.fidelity`): a regex extracts "hard tokens"
   from the original text — file paths, numbers, quoted identifiers, and
   error/exception lines — and checks each one still appears verbatim in the
   compressed output. This is a deterministic string check, not an LLM
   judgment call, which is exactly why it's cheap enough to run on every
   single tool result. Tokens that lived on a deliberately-dropped
   `node_modules/`-style line don't count against the score, since losing
   those is the prefilter working as intended.
4. Token counts everywhere are `chars // 4` — a heuristic, not a real
   tokenizer (stdlib-only means no `tiktoken`/Anthropic tokenizer dependency).

## Wiring it up

`squeeze filter` is the production path: pipe any noisy command's output
through it before it lands in an agent's context.

```bash
find . -type f | python3 -m squeeze filter
```

The natural next step is a Claude Code hook, and here's the honest version of
that story. Claude Code's `PostToolUse` hooks receive the tool's result on
stdin but **cannot rewrite or replace it** — per Anthropic's own docs, a
PostToolUse hook can only add a `systemMessage`/`additionalContext` or log a
side effect; the tool result is already committed to the transcript by the
time the hook runs. So a PostToolUse hook cannot make squeeze's compression
invisible and automatic the way a proxy or a different runtime could.

What it *can* do today is flag savings in real time, so you (or the agent)
know when it's worth manually piping a command through `squeeze filter`
next time. Add this to `~/.claude/settings.json` — **this is your call to
make, squeeze does not install it for you**:

```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "Bash|Read|Grep|Glob",
        "hooks": [
          {
            "type": "command",
            "command": "~/.claude/hooks/squeeze-report.sh",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

with `~/.claude/hooks/squeeze-report.sh` (make it executable) doing:

```bash
#!/bin/bash
# Reports potential savings via systemMessage; cannot rewrite the transcript.
input="$(cat)"
python3 - "$input" <<'PY'
import json, sys
sys.path.insert(0, "/Users/parthsingh/Developer/squeeze")
import squeeze

data = json.loads(sys.argv[1])
text = data.get("tool_result", "")
if isinstance(text, str) and len(text) > 1000:
    compressed, _ = squeeze.prefilter(text, {})
    saved = 100 * (1 - len(compressed) / len(text))
    if saved > 15:
        tool = data.get("tool_name", "tool")
        print(json.dumps({
            "systemMessage": f"squeeze: this {tool} output could shrink {saved:.0f}% -- "
                              f"pipe it through `python3 -m squeeze filter` next time."
        }))
PY
```

If you're wiring squeeze into a runtime that *does* let you rewrite tool
output before the model sees it (a custom agent loop, a proxy, a different
SDK's tool-call hook), that's exactly what `squeeze filter` is for — feed it
the raw result on stdin, get the compressed version on stdout, substitute it
directly.

## Limitations

- **Lossy compression can drop context the agent needed.** Middle-truncation
  throws away the actual middle of huge blobs — if the thing the agent
  needed was in there, it's gone. Content-hash dedup replaces a whole repeated
  result with a bare tool-use-id reference; an agent that can't resolve that
  reference back to the original content just sees a dead end.
- **The fidelity guard is a heuristic, not a guarantee.** It's a regex over
  paths/numbers/quotes/error-lines, checked as separate strings — it can't
  tell you the *meaning* survived, only that certain literal substrings did.
  It can also be pessimistic about a legitimate compression: on the coding
  session above, 23 of `Edit`'s 29 calls are content-hash dedup hits (the
  "file updated successfully" message repeats after every edit), which is
  why `Edit` shows 21.9% fidelity even though nothing meaningful was lost —
  the file path lived in a message the agent already saw once, but the guard
  only checks the immediate compressed string, so it scores every dedup'd
  call as if the path vanished. Same story for `tabs_context_mcp` in the
  browser-automation session (identical tab-state dumps, deduped). The guard
  also penalizes anything cut in a middle-truncation as a normal cost of
  that space savings, whether or not the agent actually needed the piece it
  cut.
- **The LLM pass depends on Ollama being up**, and even when it's up it's
  meaningfully lossier than the prefilters. It degrades to a no-op (unchanged
  prefiltered text) if `localhost:11434` isn't reachable, which keeps the
  pipeline from crashing but silently gives you less compression than
  requested — check the `eval` output's `%llm` column, don't assume it ran.
  On the full coding-session run above, per-tool fidelity after
  summarization ranged from 100% down to 11.9% (`ExitPlanMode`) and 13.2%
  (`mcp__gbrain__query`) — both large inputs crushed to a fixed 400-token
  output budget. Treat the LLM stage as a size/fidelity trade-off you opt
  into per result, not a free win like the prefilters, and expect it to get
  *more* lossy, not less, the bigger the input is relative to
  `OLLAMA_NUM_PREDICT`.
- **The empty-response guard is real but only as good as its floor.**
  `llm_summarize` treats anything under 10 characters as a failed call and
  falls back to the prefiltered text — that catches the exact "thinking
  model burns its budget and returns nothing" trap this project hit during
  development, and reports it per-tool in `eval`'s `llm_fail` column. It does
  *not* catch a model that returns a short-but-nonempty, wrong or garbled
  answer instead of failing outright; the fidelity guard is the backstop for
  that, and it's a heuristic (see above), not a guarantee.
- **Noise-path dropping is a substring match, not a real path parser** — a
  line that happens to mention `dist/` in prose gets dropped too, not just
  actual `dist/` listing lines.
- **Token counts are `chars // 4`**, not a real tokenizer — treat every
  number in this README as directionally correct, not exact.
- Only text tool-result content is touched. Image/document blocks (e.g. the
  computer-use screenshots that make up 92% of the browser-automation
  session's raw tool_result bytes, above) pass through untouched —
  compressing base64 image data as if it were prose is a different,
  unsolved problem here.

---

Part of a five-tool agent-ops suite: [ctxlens](https://github.com/Ps23102004/ctxlens) · [squeeze](https://github.com/Ps23102004/squeeze) · [agentvcr](https://github.com/Ps23102004/agentvcr) · [memgc](https://github.com/Ps23102004/memgc) · [membench](https://github.com/Ps23102004/membench)
