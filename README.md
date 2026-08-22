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
git clone https://github.com/Ps23102004/squeeze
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

### 1. The addressable surface is smaller than anyone assumes — and unstable to measure a single way

Before measuring any compressor, squeeze measured the problem space itself:
every real Claude Code transcript on this machine (`survey.py`, not part of
the shipped tool — a reproducibility script for this finding, with
`--sample N --seed S` to reproduce a random subsample), streamed
line-by-line, no model calls.

Byte-weighted — % of all tool-output bytes in the whole corpus:

```
stat pass: 2,059 files, 1.40 GB on disk under ~/.claude/projects
1,837 sessions with tool_result content, 62,775 tool_result blocks, 331,852,612 bytes total

band                      bytes  % of total
below                39,613,586       11.9%
compressible          64,784,290       19.5%
above                 29,785,368        9.0%
non_text             197,669,368       59.6%
TOTAL                331,852,612      100.0%
```

That 19.5% moves a lot under resampling, and the instability is a finding in
its own right, not a footnote. A small number of sessions hold most of the
corpus's bytes:

```
top 10 of 1,837 sessions hold 34.6% of the corpus's bytes
top 20 of 1,837 sessions hold 49.3%
top 50 of 1,837 sessions hold 62.3%
```

50 sessions — 2.7% of the 1,837 that have any tool output — hold nearly
two-thirds of every byte. Whichever handful your sample happens to catch (or
miss) swings the byte-weighted percentage hard. An independent check
confirmed this directly: a random 120-session sample (seed 7, run
separately, outside this repo) measured **10.7% compressible / 75.7%
non-text**, against **19.5% / 59.6% for the full corpus** — a 9-point swing
on the headline number from resampling alone. Running squeeze's own
`--sample 120` at a few seeds reproduces the same instability:

```
seed    compressible   non_text
1            13.2%        72.8%
2            14.1%        71.3%
3            13.3%        71.6%
7            19.5%        59.4%
42           22.1%        56.0%
full         19.5%        59.6%   (all 1,837 sessions)
```

So alongside the byte-weighted number, report one that isn't dominated by a
handful of giants: each session's OWN band percentages, then the median
across sessions.

```
session-weighted -- each session's own band %, then median/IQR across 1,837 sessions:
band             median%    p25%    p75%
below              28.8%   12.8%   62.5%
compressible       45.3%    7.7%   68.9%
above                0.0%    0.0%   22.6%
non_text             0.0%    0.0%    0.0%
```

This tells a genuinely different story: **the median session has zero
non-text bytes**, and nearly half its tool-output bytes (45.3%) sit in the
directly compressible band. Non-text-heavy sessions (mostly
`mcp__claude-in-chrome__computer` screenshot loops) are real, but they're a
minority of sessions that happen to be enormous, not the typical case.

Both numbers are correct answers to different questions, and neither should
be quoted alone. **"What fraction of all bytes across every session does
text compression address" is roughly 13–22% depending on which sessions you
sample (19.5% for the full corpus as it stands). "What fraction of a
typical single session is compressible" is closer to 45%, with plenty of
sessions carrying zero image data at all.** What holds under both views: a
handful of sessions get large enough, and non-text-heavy enough, that no
text compressor — squeeze or anything else — should claim it addresses
"most" tool-output bytes in aggregate across a corpus; but for any *given*
ordinary session, the compressible band is often close to half, not a
rounding error. `Read` and `Bash` dominate that band across the corpus
(36.0M and 25.5M bytes) — the two tools whose output size varies most call
to call. Full per-tool breakdown in `survey.py`'s output. (The source
directory is live — it includes this very session's own transcript, growing
as this README gets written — so any rerun's absolute counts will differ
slightly from what's pasted here.)

This is the more generalizable finding here: a fact about the shape of real
agent tool output, and about how unstable a single point estimate of it is,
true regardless of which compressor anyone builds next — not a property of
squeeze or of one session. The two findings below are about what happens
inside whichever slice of that data you're looking at (plus what's free
everywhere else, regardless of band).

### 2. Four of five deterministic prefilters are provably lossless — the shipped default

The prefilters apply to *every* tool result, not just the compressible band
above, and cost nothing. Measured on a real Claude Code coding session
(`9c197e4c-c2a6-4465-900b-f9cde6c0b5a1.jsonl`, 219 tool_result blocks, 657KB
of tool text, **zero image blocks** — top tools Bash 108 / Edit 29 / Agent
21 / Write 11 / Read 10, ordinary shell-and-file work):

Free prefilters only, **default configuration** — no `--truncate`, instant,
zero model calls, full session:

```
squeeze eval -- 219 tool_result blocks processed

tool                          n      orig_tok     prefilt_tok   %pre     fidelity
----------------------------  -----  -----------  ------------  -------  --------
Bash                          108    61895        61481         0.7%     100.0%
mcp__gbrain__query             9     48861        48861         0.0%     100.0%
Read                           10     19402        19362         0.2%     100.0%
ExitPlanMode                   3     13679        13679         0.0%     100.0%
Agent                          21     13396        13153         1.8%     100.0%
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
TOTAL                          219   164479       162291        1.3%     98.2%
```

**Free prefilters alone: 1.3% off, 98.2% fidelity, in ~0.2 seconds with zero
model calls, over the FULL 219-call session.** Small on purpose: an earlier
draft of this README defaulted middle-truncation on and headlined 9.8% off —
that number quietly relied on the one prefilter step that deletes real
content. Broken out by individual step (all measured on this same session):
ANSI-strip, whitespace-collapse, noise-path-drop, and repeat-line-collapse
are **100.000% fidelity, every single call**. Middle-truncation alone drops
that to 93.0%, on just 5 of 219 calls. So it's now `--truncate`-gated, off by
default (see "How it works" and the tradeoffs below) — the number above is
what's left with zero deletion risk. What fidelity loss remains here
(`Edit` 21.9%, `SendMessage` 50.3%) is the content-hash dedup guard being
pessimistic about a legitimate compression, not real content loss (see
Limitations).

### 3. LLM summarization doesn't clear a hard-token fidelity bar — the honest negative result

Stated plainly: **on this session, at a defensible 0.90 hard-token fidelity
floor, the LLM stage tried 33 times and accepted zero.** That is the actual
finding, not a footnote to a smaller savings number. One caveat that's fair
to the method, not an excuse for it: a 0.90 *hard-token* floor asks a lossy
summarization step to be near-lossless on every path, number, and quoted
identifier it touches, and the fidelity metric weighs every one of those
tokens equally — a stray line number carries the same weight as the one file
path an agent actually needs next. Some real compressions this floor
rejected may have preserved everything that mattered and simply dropped an
incidental number. The floor can't tell the difference, and that's exactly
why it's conservative by design: it says nothing survives unless *nearly all*
literal tokens do, which is a defensible bar for something an agent will act
on unsupervised. Full run, floor enforced (default: `--floor 0.90`,
`gemma4:e2b-mlx`, `think:false`, `temperature=0`, `num_predict` proportional
to input size — see "How it works"), all 219 calls, ~2m13s wall-clock:

```
squeeze eval -- 219 tool_result blocks processed
(fidelity floor 0.9: any LLM result below it is discarded, falls back to prefilter-only)

tool                        n      orig_tok   pre_tok    %pre    pre_fid  try   skip   fail   acc   %final   final_fid
--------------------------  -----  ---------  ---------  ------  -------  ----  -----  -----  ----  -------  ---------
Bash                        108    61895      61481      0.7%    100.0%   23    85     23     0     0.7%     100.0%
mcp__gbrain__query          9      48861      48861      0.0%    100.0%   2     7      2      0     0.0%     100.0%
Read                        10     19402      19362      0.2%    100.0%   5     5      5      0     0.2%     100.0%
ExitPlanMode                3      13679      13679      0.0%    100.0%   0     3      0      0     0.0%     100.0%
Agent                       21     13396      13153      1.8%    100.0%   3     18     3      0     1.8%     100.0%
Workflow                    6      2001       2001       0.0%    100.0%   0     6      0      0     0.0%     100.0%
Edit                        29     1501       682        54.6%   21.9%    0     29     0      0     54.6%    21.9%
AskUserQuestion              5     1470       1470       0.1%    100.0%   0     5      0      0     0.1%     100.0%
SendMessage                 11     1080       627        41.9%   50.3%    0     11     0      0     41.9%    50.3%
Write                       11     566        566        0.0%    100.0%   0     11     0      0     0.0%     100.0%
WebFetch                     1     257        257        0.0%    100.0%   0     1      0      0     0.0%     100.0%
Skill                        1     234        16         93.2%   100.0%   0     1      0      0     93.2%    100.0%
ScheduleWakeup                3    124        124        0.0%    100.0%   0     3      0      0     0.0%     100.0%
mcp__gbrain__recall           1    7          7          0.0%    100.0%   0     1      0      0     0.0%     100.0%
--------------------------  -----  ---------  ---------  ------  -------  ----  -----  -----  ----  -------  ---------
TOTAL                        219   164479     162291     1.3%    98.2%    33    186    33     0     1.3%     98.2%

try=attempted a model call  skip=186 (skip_small=177 under 4,000 chars not worth it, skip_large=9
over 20,000 chars too big for one shot)  fail=33 (empty_fail=0 empty/short response, floor_fail=33
below the 0.9 fidelity floor)  acc=0 (LLM result actually used)
```

**The real headline: at the safe default, the LLM stage tried 33 times and
accepted zero.** Final output equals the prefilter-only output — 1.3% off,
98.2% fidelity — because every attempted summary fell below 90% fidelity and
was discarded before it ever reached `final`. This is the floor working
exactly as designed: it turns "the LLM stage might silently gut your
content" into "the LLM stage either clears a guaranteed quality bar or it
does nothing, and `eval` tells you which, per call." On this session, with
this model, it did nothing — that's a legitimate, disclosed result, not a
bug, and it's why 1.3%/98.2% — not a bigger blended number — is the figure
to trust as the default.

**The tradeoff curve** (opt-in, explicitly lossy, NOT the default). Two
switches trade the safety above for more savings. Both measured for real, on
the same 219 calls, neither recommended as a default:

- **`--truncate`** (allow middle-truncation of huge blobs): **9.8% off,
  91.2% fidelity, no LLM.** All 8.5 extra points of savings over the safe
  1.3% come from letting 5 of 219 calls have their middles cut — real
  content deleted, not summarized or deduped. `ExitPlanMode` and `Skill`'s
  large savings numbers live here.
- **`--floor 0.0`** (accept every LLM result, no quality bar): same 33
  attempted calls as above, all 33 accepted this time: **32.1% off, 73.2%
  blended fidelity.** This is what the LLM stage produces with no safety
  net — genuinely better than the fixed-400-token-budget version this
  project shipped first (see "How it works"), but still well short of a bar
  worth handing an agent unchecked. Shown so the tradeoff space is visible,
  not as a recommendation.

### 4. Where context actually goes in a browser-automation session

A different real session (`31b6ec59-3405-458c-8181-b213fc881610.jsonl`,
1,191 tool_result blocks, heavy `mcp__claude-in-chrome__*` use) makes a
different point. Its tool_result payload is 13.6M characters total, but
**12.3M of that (92%) is base64 screenshot data** from
`mcp__claude-in-chrome__computer` calls (128 images) — squeeze intentionally
never touches image/document blocks (see Limitations), so text compression
there only ever has **1,182,560 characters (8% of the session)** to work
with in the first place:

```
squeeze eval -- 1191 tool_result blocks processed (--no-llm, full session, default config)
TOTAL                         1191   295792       282695        4.4%     95.7%
```

Free prefilters: 4.4% off, 95.7% fidelity — smaller than the coding session,
but that's not squeeze underperforming; it's a finding about **where the
context budget actually went**. On a browser-automation session, squeeze's
honest ceiling is bounded by the 8% of the session that's text at all — the
other 92% is a screenshot-compression problem, not a text one, and out of
scope here.

## How it works

1. **Prefilters** (`squeeze.prefilter`, applied in order):
   - strip ANSI escape codes
   - content-hash dedup: if this exact text (post-ANSI-strip) already came
     out of an earlier tool call this session, replace it with
     `[identical to output of tool_use <id>]` instead of repeating it
   - collapse whitespace runs and trailing spaces
   - drop listing lines that mention `node_modules/`, `.git/`,
     `__pycache__/`, `dist/`, `.venv/`
   - collapse runs of 3+ identical consecutive lines to
     `first copy + "... N identical lines omitted"`
   - **middle-truncate, OFF by default, `--truncate` to enable**: keep the
     first 150 lines + last 50, note how many were cut. Measured separately
     on a real 219-call session: the four steps above are **100.000%
     fidelity, every call**; middle_truncate alone drops that to 93.0% on
     just 5 of 219 calls. It's the only prefilter step that deletes real
     content rather than redundant/noise content, which is why it's the only
     one gated behind a flag instead of a default.
2. **Optional local-LLM pass** (`--model gemma4:e2b-mlx` by default, via
   Ollama's `/api/generate`): only attempted on results between
   `LLM_MIN_CHARS` (4,000) and `LLM_MAX_CHARS` (20,000) characters after the
   prefilters — smaller isn't worth a model call; bigger can't be preserved
   in one shot, so squeeze skips the call and reports prefilter-only rather
   than pretend a single-shot summary of a 20K+-character blob is reliable.
   Prompted to preserve every path, number, and error string verbatim and
   drop narrative filler. Called with `"think": false`, `"temperature": 0`,
   `"keep_alive": "30m"`, and `num_predict` **proportional to input size**
   (`compute_num_predict`: `input_tokens * 0.3`, clamped to 120–1200) instead
   of a fixed budget. A fixed 400-token budget, which this project shipped
   first, crushed large inputs disproportionately — a ~5,400-token input
   measured at 13% fidelity under it. The proportional version measures
   meaningfully better (see "What it found") but still doesn't reliably
   clear a 90% bar on its own, which is exactly what the fidelity floor
   (next point) is for. Two things learned the hard way while building this:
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
     content. `llm_summarize` guards against exactly this (an empty or
     under-`LLM_MIN_OUTPUT_CHARS`-character response is treated as a failed
     call, not a saving, and falls back to the prefiltered text), and if
     Ollama is unreachable entirely the call also degrades to a no-op —
     either way the pipeline never crashes and never silently loses data.
3. **Fidelity floor: a real safety feature, not just a diagnostic**
   (`--floor`, default 0.90). Even after the empty-response guard above, an
   LLM response can be real, non-empty, and still a bad compression — so
   `_apply_llm_stage` checks the accepted response's fidelity (next point)
   against the floor and **discards anything below it**, falling back to the
   prefilter-only output for that specific call. `eval`'s `try/skip/fail/acc`
   columns report exactly what happened to every call, per tool. Measured on
   the coding session above: the floor rejected all 33 attempts (0 accepted)
   — the pipeline's final output was safely identical to prefilter-only,
   not a blended number hiding 13%-fidelity results inside a headline
   savings percentage. `--floor 0.0` disables this entirely if you want to
   see the raw, unchecked LLM output (see the labeled tradeoffs above) — that
   is an explicit opt-in, never the default.
4. **Fidelity guard** (`squeeze.fidelity`): a regex extracts "hard tokens"
   from the original text — file paths, numbers, quoted identifiers, and
   error/exception lines — and checks each one still appears verbatim in the
   compressed output. This is a deterministic string check, not an LLM
   judgment call, which is exactly why it's cheap enough to run on every
   single tool result and to gate the floor above on every LLM call, not
   just report after the fact. Tokens that lived on a deliberately-dropped
   `node_modules/`-style line don't count against the score, since losing
   those is the prefilter working as intended.
5. Token counts everywhere are `chars // 4` — a heuristic, not a real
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
sys.path.insert(0, "/path/to/squeeze")  # wherever you cloned this repo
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

- **Middle-truncation genuinely deletes content, which is exactly why it's
  opt-in.** `--truncate` throws away the actual middle of huge blobs — if
  the thing the agent needed was in there, it's gone, no summary, no
  reference, just cut. It's the only prefilter step with this property; the
  other four measured 100.000% fidelity on every call of a real 219-call
  session, which is why they're the default and `--truncate` isn't.
  Content-hash dedup also has a real, disclosed cost, though a milder one:
  it replaces a whole repeated result with a bare tool-use-id reference, and
  an agent that can't resolve that reference back to the original content
  just sees a dead end.
- **The fidelity guard is a heuristic, not a guarantee.** It's a regex over
  paths/numbers/quotes/error-lines, checked as separate strings — it can't
  tell you the *meaning* survived, only that certain literal substrings did.
  It can also be pessimistic about a legitimate compression: on the coding
  session above, 23 of `Edit`'s 29 calls and 6 of `SendMessage`'s 11 are
  content-hash dedup hits (Claude Code repeats near-identical confirmation
  text after every edit/message), which is why those tools show 21.9% and
  50.3% fidelity even though nothing meaningful was lost — the content lived
  in a message the agent already saw once, but the guard only checks the
  immediate compressed string, so it scores every dedup'd call as if that
  content vanished. Same story for `tabs_context_mcp` in the
  browser-automation session (identical tab-state dumps, deduped).
- **The fidelity floor (`--floor`, default 0.90) is a real safety mechanism,
  but "0 accepted" is a possible and legitimate outcome, not a malfunction.**
  On the coding session above it rejected all 33 attempts — every one of
  them, at the current model/ratio, landed below 90%. That's the floor
  doing its job (nothing under the bar reached `final`), but it also means
  the LLM stage contributed literally nothing to that session's numbers.
  Don't read a nonzero `try` count in `eval`'s output as "LLM savings
  happened" — check `acc`. If you need the LLM stage to actually contribute
  savings, that requires either a floor low enough to accept lossier results
  (see `--floor 0.0` above — explicitly not recommended) or a better
  model/prompt/ratio than what ships here.
- **The LLM pass depends on Ollama being up**, and even when it's up, and
  even with the floor enforced, it's a coin flip whether it helps at all on
  any given input — see the point above. It degrades to a no-op (unchanged
  prefiltered text) if `localhost:11434` isn't reachable, so an outage looks
  identical to "the floor rejected everything": in both cases `final` equals
  the prefilter-only output. Check `eval`'s `acc` column to know which one
  actually happened.
- **The empty-response guard (`LLM_MIN_OUTPUT_CHARS`) and the fidelity floor
  are two different backstops for two different failures.** The first
  catches a response that's empty or near-empty outright (the exact
  "thinking model burns its `num_predict` budget on hidden reasoning and
  returns nothing" trap this project hit during development). The second
  catches a response that's real, non-empty, and still an unfaithful
  compression. Both fall back to prefilter-only on failure; neither one can
  tell you the *meaning* was preserved, only that enough literal
  paths/numbers/identifiers survived — see the fidelity-guard point above
  for what that heuristic can and can't see.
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
