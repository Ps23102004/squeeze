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
local model and get results instantly (zero model calls), or `--limit N` to
sample the first N tool results.

The other subcommand is the actual production path — see "Wiring it up"
below:

```bash
some_noisy_command | python3 -m squeeze filter
```

## What it found

Real run against a 46 MB Claude Code session
(`31b6ec59-3405-458c-8181-b213fc881610.jsonl`, 1,191 tool_result blocks).
One clarification up front: that session's tool_result payload is 13.6M
characters total, but 12.3M of that is base64 screenshot data from
`mcp__claude-in-chrome__computer` calls (128 images). squeeze operates on
text — compressing base64 image blobs as if they were prose is a different
problem — so the numbers below are measured over the **1,182,560 characters
of actual text** across those 1,191 calls.

Free prefilters only (`--no-llm`, instant, zero model calls):

```
squeeze eval -- 1191 tool_result blocks processed

tool                          n      orig_tok     prefilt_tok   %pre     fidelity
----------------------------  -----  -----------  ------------  -------  --------
Bash                          462    118846       111465        6.2%     99.2%
mcp__claude-in-chrome__computer  284    46204        41999         9.1%     90.8%
Read                          37     30269        28282         6.6%     92.5%
mcp__web-reader__webReader    9      23016        23016         0.0%     100.0%
mcp__claude-in-chrome__get_page_text  24     19728        13591         31.1%    85.4%
mcp__web-search-prime__web_search_prime  25     17316        17316         0.0%     100.0%
ExitPlanMode                  2      4866         4866          0.0%     100.0%
Agent                         18     4498         4498          0.0%     100.0%
mcp__plugin_context7_context7__query-docs  3      4134         3108          24.8%    88.0%
mcp__claude-in-chrome__navigate  24     4089         3967          3.0%     96.7%
mcp__claude-in-chrome__tabs_context_mcp  21     2961         1710          42.2%    64.6%
ScheduleWakeup                64     2617         2617          0.0%     100.0%
Edit                          59     2419         1357          43.9%    29.7%
mcp__claude-in-chrome__find   13     2171         2169          0.1%     100.0%
mcp__claude_ai_Google_Drive__read_file_content  2      1884         1884          0.0%     100.0%
mcp__gbrain__search           1      1557         1557          0.0%     100.0%
mcp__claude-in-chrome__browser_batch  7      1524         1523          0.1%     100.0%
AskUserQuestion               14     1247         1247          0.0%     100.0%
Write                         30     1156         1131          2.2%     97.9%
mcp__claude-in-chrome__read_page  2      1044         1043          0.0%     100.0%
Workflow                      3      983          983           0.0%     100.0%
TaskCreate                    25     798          798           0.0%     100.0%
mcp__claude-in-chrome__tabs_create_mcp  5      741          740           0.1%     100.0%
mcp__plugin_context7_context7__resolve-library-id  1      382          382           0.0%     100.0%
WebFetch                      2      291          291           0.0%     100.0%
mcp__claude-in-chrome__file_upload  1      247          246           0.1%     100.0%
ListAgents                    1      227          227           0.0%     100.0%
TaskUpdate                    38     215          215           0.0%     100.0%
mcp__claude-in-chrome__resize_window  1      80           80            0.0%     100.0%
SendUserFile                  2      75           75            0.0%     100.0%
mcp__claude-in-chrome__tabs_close_mcp  3      68           67            1.1%     100.0%
SendMessage                   1      44           44            0.0%     100.0%
Monitor                       1      36           36            0.0%     100.0%
mcp__web-search-prime         1      21           21            0.0%     100.0%
mcp__claude_ai_Gmail__list_labels  2      13           13            0.0%     100.0%
mcp__claude_ai_Gmail__search_threads  1      6            6             0.0%     100.0%
mcp__claude_ai_Gmail__send_message  1      6            6             0.0%     100.0%
mcp__claude_ai_Google_Drive__search_files  1      1            1             0.0%     100.0%
----------------------------  -----  -----------  ------------  -------  --------
TOTAL                         1191   295792       272589        7.8%     94.8%
```

**Free prefilters alone: 7.8% off, 94.8% fidelity, in 0.3 seconds with zero
model calls, over the FULL 1,191-call session.** That's 1,182,560 characters
of tool text down to ~1,090,356 — before a single token goes to an LLM.

Plus the local LLM pass (`gemma4:e4b-mlx` via Ollama), measured on a
**bounded 400-call sample** (`--limit 400`, ~4 minutes wall-clock — the full
session was not run through the LLM stage, and this is not extrapolated):

```
squeeze eval -- 400 tool_result blocks processed (--limit 400 --model gemma4:e4b-mlx)

tool                          n      orig_tok     prefilt_tok   llm_tok    %pre     %llm     fidelity
----------------------------  -----  -----------  ------------  ---------  -------  -------  --------
mcp__claude-in-chrome__computer  225    38477        34763         34763      9.7%     9.7%     90.6%
mcp__claude-in-chrome__get_page_text  23     19714        13577         11312      31.1%    42.6%    81.5%
Bash                           70     15608        14366         11434      8.0%     26.7%    88.7%
mcp__web-reader__webReader    2      4349         4349          1654       0.0%     62.0%    80.2%
mcp__web-search-prime__web_search_prime  5      3681         3681          3681       0.0%     0.0%     100.0%
mcp__claude-in-chrome__navigate  16     2931         2810          2810       4.1%     4.1%     96.0%
Read                           5      2242         2213          947        1.3%     57.7%    34.3%
mcp__gbrain__search            1      1557         1557          561        0.0%     63.9%    40.0%
mcp__claude-in-chrome__tabs_context_mcp  8      1546         963           963        37.7%    37.7%    59.5%
... (14 more tools, each 0-100% saved / 100% fidelity, mostly untouched by the LLM stage)
----------------------------  -----  -----------  ------------  ---------  -------  -------  --------
TOTAL                          400    94967        83139         72986      12.5%    23.1%    86.6%
```

Of these 400 calls, only **10** were over the 4,000-character LLM threshold
and actually got summarized. Isolating just those 10 (the only ones the LLM
stage touched) instead of diluting them into the 400-call total:

```
orig chars: 76,244  ->  prefilter: 69,547 (8.8% off)  ->  +LLM: 25,530 (66.5% off)
per-call fidelity after the LLM stage: 1.00, 0.76, 0.70, 0.63, 1.00, 0.96, 0.52, 0.18, 0.97, 0.68
```

That spread is the honest finding: local-model summarization saves a lot more
than the prefilters (66.5% vs 8.8% on the same 10 calls) but at a real,
uneven fidelity cost — from perfect on a couple of page-text dumps down to
0.18 on one `Read` diff, where the model's summary dropped most of the
literal line numbers and paths a diff needs. This is the local-summarization
stage; the free prefilter stage above stayed at 94.8% fidelity across the
entire session with zero of that risk.

That 7.8% is modest on purpose: most of these calls are small (a `git status`,
a one-line `Read` confirmation), so there isn't much to cut. Where the
prefilters do work, they work hard — `Edit`'s 43.9% comes almost entirely
from deduping the repeated "file updated successfully" confirmations Claude
Code appends after every edit, `get_page_text`'s 31.1% comes from
middle-truncating huge scraped pages, and `tabs_context_mcp`'s 42.2% comes
from deduping identical tab-state dumps.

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
2. **Optional local-LLM pass** (`--model gemma4:e4b-mlx`, via Ollama's
   `/api/generate`): only fires on results still over 4,000 characters after
   the prefilters. Prompted to preserve every path, number, and error string
   verbatim and drop narrative filler. If Ollama is unreachable the call
   degrades to a no-op (passes the prefiltered text through unchanged) —
   it never crashes the pipeline.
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
  It can also be pessimistic about a legitimate compression: in this run,
  every low-fidelity `Edit` and `tabs_context_mcp` result is a correct dedup
  (the file path lived in a message the agent already saw once), which the
  guard still scores as "lost" because it never appeared in *this*
  particular compressed string, and it always penalizes anything cut in a
  middle-truncation as a normal cost of that space savings, whether or not
  the agent actually needed the piece it cut.
- **The LLM pass depends on Ollama being up**, and even when it's up it's
  meaningfully lossier than the prefilters. It degrades to a no-op (unchanged
  prefiltered text) if `localhost:11434` isn't reachable, which keeps the
  pipeline from crashing but silently gives you less compression than
  requested — check the `eval` output's `%llm` column, don't assume it ran.
  And on the measured sample above, per-call fidelity after summarization
  ranged from 1.00 down to 0.18 (one `Read` diff where the model dropped
  most of the line numbers) — treat the LLM stage as a size/fidelity
  trade-off you opt into per result, not a free win like the prefilters.
- **Noise-path dropping is a substring match, not a real path parser** — a
  line that happens to mention `dist/` in prose gets dropped too, not just
  actual `dist/` listing lines.
- **Token counts are `chars // 4`**, not a real tokenizer — treat every
  number in this README as directionally correct, not exact.
- Only text tool-result content is touched. Image/document blocks (e.g. the
  computer-use screenshots that make up ~90% of this session's raw
  tool_result bytes) pass through untouched — compressing base64 image data
  as if it were prose is a different, unsolved problem here.

---

Part of a five-tool agent-ops suite: [ctxlens](https://github.com/Ps23102004/ctxlens) · [squeeze](https://github.com/Ps23102004/squeeze) · [agentvcr](https://github.com/Ps23102004/agentvcr) · [memgc](https://github.com/Ps23102004/memgc) · [membench](https://github.com/Ps23102004/membench)
