"""squeeze: compress agent tool output before an expensive model sees it.

Pipeline: free deterministic prefilters -> optional local-LLM summarization ->
deterministic fidelity guard. Stdlib only.
"""
import argparse
import hashlib
import json
import re
import sys
import urllib.request

__version__ = "0.1.0"

# ---------------------------------------------------------------------------
# Config

NOISE_SUBSTRINGS = ["node_modules/", ".git/", "__pycache__/", "dist/", ".venv/"]
LLM_MIN_CHARS = 4000          # below this, not worth a model call -- skip the LLM stage entirely
LLM_MAX_CHARS = 20000         # above this, a single-shot summary can't preserve enough -- skip, prefilter-only is honest
TRUNCATE_HEAD_LINES = 150
TRUNCATE_TAIL_LINES = 50
TRUNCATE_MIN_LINES = TRUNCATE_HEAD_LINES + TRUNCATE_TAIL_LINES + 20
REPEAT_THRESHOLD = 3           # a run of >= this many identical lines gets collapsed
OLLAMA_URL = "http://localhost:11434/api/generate"
DEFAULT_MODEL = "gemma4:e2b-mlx"
# num_predict scales with input size instead of a fixed budget: a fixed budget crushed large
# inputs disproportionately (measured: a ~5,400-token input at a fixed 400-token budget dropped
# to 13% fidelity). Ratio and bounds below are reasonable defaults, not tuned per-content-type.
OLLAMA_NUM_PREDICT_RATIO = 0.3
OLLAMA_NUM_PREDICT_MIN = 120
OLLAMA_NUM_PREDICT_MAX = 1200
OLLAMA_KEEP_ALIVE = "30m"
LLM_MIN_OUTPUT_CHARS = 10      # shorter (or empty) than this = treat as a FAILED compression, not a saving
FIDELITY_FLOOR = 0.90          # an LLM result below this is discarded; falls back to prefilter-only

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\].*?\x07|\x1b[@-Z\\-_]")
PATH_RE = re.compile(r"(?:\.{1,2}/)?(?:[\w][\w.\-]*/)+[\w.\-]+")
NUM_RE = re.compile(r"(?<![\w.])-?\d{2,}(?:\.\d+)?(?![\w])")
QUOTED_RE = re.compile(r'"([^"\n]{2,80})"|\'([^\'\n]{2,80})\'|`([^`\n]{2,80})`')
ERROR_RE = re.compile(r"^.*(?:Error|Exception|Traceback|ERROR|error:|panic:).*$", re.MULTILINE)


# ---------------------------------------------------------------------------
# Prefilters (each one is independent and testable on its own)

def strip_ansi(text):
    return ANSI_RE.sub("", text)


def collapse_whitespace(text):
    """Strip trailing spaces per line and collapse runs of blank lines to one."""
    out = []
    blank_run = 0
    for line in text.split("\n"):
        line = line.rstrip()
        if line == "":
            blank_run += 1
            if blank_run <= 1:
                out.append(line)
        else:
            blank_run = 0
            out.append(line)
    return "\n".join(out)


def drop_noise_paths(text):
    """Drop listing lines that mention known-noise directories.

    # ponytail: substring match, not a real path parser -- a line that merely
    # mentions "dist/" in prose gets dropped too. Upgrade to a path-aware
    # tokenizer if that ever bites in practice.
    """
    kept = []
    dropped = 0
    for line in text.split("\n"):
        if any(p in line for p in NOISE_SUBSTRINGS):
            dropped += 1
        else:
            kept.append(line)
    return "\n".join(kept), dropped


def collapse_repeated_lines(text, threshold=REPEAT_THRESHOLD):
    """Collapse runs of identical consecutive lines, keeping the first copy."""
    lines = text.split("\n")
    out = []
    collapsed_total = 0
    i, n = 0, len(lines)
    while i < n:
        j = i + 1
        while j < n and lines[j] == lines[i]:
            j += 1
        run_len = j - i
        out.append(lines[i])
        if run_len >= threshold:
            omitted = run_len - 1
            out.append(f"... {omitted} identical lines omitted")
            collapsed_total += omitted
        else:
            out.extend(lines[i + 1:j])
        i = j
    return "\n".join(out), collapsed_total


def middle_truncate(text, head=TRUNCATE_HEAD_LINES, tail=TRUNCATE_TAIL_LINES):
    """Keep head N lines + tail M lines of huge blobs, note what was cut."""
    lines = text.split("\n")
    n = len(lines)
    if n <= max(head + tail + 20, TRUNCATE_MIN_LINES):
        return text, 0
    cut = n - head - tail
    out = lines[:head] + [f"... {cut} lines omitted ..."] + lines[n - tail:]
    return "\n".join(out), cut


def hash_content(text):
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def prefilter(text, seen_hashes, tool_use_id=None, truncate=False):
    """Run the deterministic pipeline. `seen_hashes` is a session-scoped
    {content_hash: tool_use_id} memo used to dedupe repeated file content.

    `truncate` is OFF by default and must be opted into. Measured on a real
    219-call session: ANSI-strip, whitespace-collapse, noise-drop, and
    repeat-collapse are all 100.000% fidelity -- genuinely free. Adding
    middle_truncate drops that to 93.0% on just 5 of 219 calls (the ones
    big enough to hit it); the other four steps carry zero fidelity risk.
    Default prefilter() output is therefore near-lossless; --truncate is a
    separate, clearly-lossy tradeoff for pathologically huge blobs.
    """
    stats = {"dup_of": None, "noise_dropped": 0, "lines_collapsed": 0, "truncated_cut": 0}
    text = strip_ansi(text)
    h = hash_content(text)
    if h in seen_hashes:
        note = f"[identical to output of tool_use {seen_hashes[h]}]"
        # ponytail: skip the swap when the content was already tiny -- the
        # back-reference itself is ~50 chars, so "deduping" a short string
        # would make it bigger, not smaller.
        if len(note) < len(text):
            stats["dup_of"] = seen_hashes[h]
            return note, stats
    elif tool_use_id:
        seen_hashes[h] = tool_use_id
    text = collapse_whitespace(text)
    text, stats["noise_dropped"] = drop_noise_paths(text)
    text, stats["lines_collapsed"] = collapse_repeated_lines(text)
    if truncate:
        text, stats["truncated_cut"] = middle_truncate(text)
    return text, stats


# ---------------------------------------------------------------------------
# Optional local-LLM pass

def call_ollama(model, prompt, num_predict, timeout=60):
    """POST to Ollama's generate endpoint. Returns None on any failure so
    callers can degrade gracefully instead of crashing when Ollama is down.

    think=False is load-bearing, not cosmetic: on a thinking model, leaving
    it unset burns the entire num_predict budget on hidden reasoning and
    returns an EMPTY string -- which would look like a ~100% compression win
    while actually destroying the content. See llm_summarize's output-floor
    check below for the second line of defense against that.
    """
    body = json.dumps({
        "model": model,
        "prompt": prompt,
        "stream": False,
        "think": False,
        "keep_alive": OLLAMA_KEEP_ALIVE,
        "options": {"temperature": 0, "num_predict": num_predict},
    }).encode()
    req = urllib.request.Request(
        OLLAMA_URL, data=body, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read()).get("response", "").strip()
    except Exception:
        return None


def compute_num_predict(input_chars):
    """Output token budget proportional to input size, not fixed. A fixed
    budget crushed large inputs disproportionately (measured: ~5,400 input
    tokens at a fixed 400-token budget -> 13% fidelity)."""
    input_tokens = approx_tokens(input_chars)
    target = int(input_tokens * OLLAMA_NUM_PREDICT_RATIO)
    return max(OLLAMA_NUM_PREDICT_MIN, min(OLLAMA_NUM_PREDICT_MAX, target))


def llm_summarize(text, model):
    """Returns (result_text, ok). ok=False means the LLM stage did not
    produce a usable result (Ollama unreachable, or the response was empty
    or suspiciously short) and result_text falls back to the unchanged
    prefiltered text -- callers must never count a failed call as a saving.

    This only guards against an empty/near-empty response. It does NOT check
    whether the response is a *faithful* compression -- that's the fidelity
    guard's job, applied by the caller (which has the original text to
    compare against; this function only sees the already-prefiltered input).
    """
    prompt = (
        "Compress the following tool output so another AI agent keeps only what "
        "it needs. Preserve every file path, number, and error string verbatim. "
        "Drop narrative filler and repeated boilerplate. Be as short as possible.\n\n"
        f"---\n{text}\n---\nCompressed:"
    )
    out = call_ollama(model, prompt, num_predict=compute_num_predict(len(text)))
    if out is None or len(out) < LLM_MIN_OUTPUT_CHARS:
        return text, False
    return out, True


# ---------------------------------------------------------------------------
# Fidelity guard (deterministic, not an LLM judgment)

def is_noise_path(token):
    return any(p in token for p in NOISE_SUBSTRINGS)


def extract_hard_tokens(text):
    """Paths, numbers, quoted identifiers, and error lines an agent likely
    needs verbatim. Deliberately-dropped noise paths are excluded: losing
    those is the prefilter working as intended, not a fidelity failure."""
    tokens = set()
    tokens.update(m for m in PATH_RE.findall(text) if not is_noise_path(m))
    tokens.update(NUM_RE.findall(text))
    for m in QUOTED_RE.finditer(text):
        val = next((g for g in m.groups() if g), None)
        if val:
            tokens.add(val)
    for m in ERROR_RE.finditer(text):
        tokens.add(m.group(0).strip()[:120])
    return tokens


def fidelity(original, compressed):
    """Fraction of original's hard tokens still present verbatim in compressed.

    Tokens that live on a deliberately-dropped noise-path line (see
    drop_noise_paths) are excluded from "original" first: losing them is the
    prefilter working as intended, not a fidelity failure.
    """
    relevant, _ = drop_noise_paths(original)
    tokens = extract_hard_tokens(relevant)
    if not tokens:
        return 1.0, 0, 0
    matched = sum(1 for t in tokens if t in compressed)
    return matched / len(tokens), len(tokens), matched


# ---------------------------------------------------------------------------
# Transcript parsing

def _tool_result_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        return "\n".join(parts)
    return ""


def parse_transcript(path, limit=None):
    """Yield (tool_name, tool_use_id, result_text) in the order tool results
    appear in a Claude Code .jsonl transcript. Malformed lines are skipped."""
    tool_names = {}
    yielded = 0
    with open(path, "r", errors="replace") as f:
        for line in f:
            if limit and yielded >= limit:
                return
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            msg = obj.get("message")
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            role = msg.get("role")
            if role == "assistant":
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        tid = block.get("id")
                        if tid:
                            tool_names[tid] = block.get("name", "unknown")
            elif role == "user":
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        tid = block.get("tool_use_id")
                        text = _tool_result_text(block.get("content"))
                        if text:
                            yield tool_names.get(tid, "unknown"), tid, text
                            yielded += 1
                            if limit and yielded >= limit:
                                return


def approx_tokens(n_chars):
    """chars/4 heuristic -- no tokenizer dependency, stdlib only."""
    return max(1, n_chars // 4) if n_chars else 0


# ---------------------------------------------------------------------------
# eval subcommand

def _new_tool_row():
    return dict(
        n=0, orig=0, pre=0, pre_fid_n=0, pre_fid_d=0,
        llm_try=0, skip_small=0, skip_large=0, empty_fail=0, floor_fail=0, accepted=0,
        acc_orig=0, acc_llm=0, acc_fid_n=0, acc_fid_d=0,
        final=0, final_fid_n=0, final_fid_d=0,
    )


def _apply_llm_stage(text, compressed, model, floor):
    """Attempt the LLM stage on already-prefiltered `compressed` text, with
    the size band and fidelity floor enforced. Returns (final_text, status,
    extra) where status is one of skip_small/skip_large/empty_fail/
    floor_fail/accepted, and extra holds accepted-only stats (or None)."""
    pre_chars = len(compressed)
    if pre_chars <= LLM_MIN_CHARS:
        return compressed, "skip_small", None
    if pre_chars > LLM_MAX_CHARS:
        return compressed, "skip_large", None
    out, ok = llm_summarize(compressed, model)
    if not ok:
        return compressed, "empty_fail", None
    rate, den, num = fidelity(text, out)
    if den and rate < floor:
        return compressed, "floor_fail", None  # discard: below floor, fall back to prefilter-only
    return out, "accepted", (len(text), len(out), num, den)


def run_eval(path, limit, use_llm, model, as_json, truncate=False, floor=FIDELITY_FLOOR):
    seen_hashes = {}
    per_tool = {}
    count = 0
    for name, tool_id, text in parse_transcript(path, limit=limit):
        count += 1
        orig_chars = len(text)
        compressed, _ = prefilter(text, seen_hashes, tool_id, truncate=truncate)
        pre_rate, pre_den, pre_num = fidelity(text, compressed)

        final, status, extra = compressed, None, None
        if use_llm:
            final, status, extra = _apply_llm_stage(text, compressed, model, floor)
        final_rate, final_den, final_num = fidelity(text, final)

        d = per_tool.setdefault(name, _new_tool_row())
        d["n"] += 1
        d["orig"] += orig_chars
        d["pre"] += len(compressed)
        d["pre_fid_n"] += pre_num
        d["pre_fid_d"] += pre_den
        d["final"] += len(final)
        d["final_fid_n"] += final_num
        d["final_fid_d"] += final_den
        if status == "skip_small":
            d["skip_small"] += 1
        elif status == "skip_large":
            d["skip_large"] += 1
        elif status == "empty_fail":
            d["llm_try"] += 1
            d["empty_fail"] += 1
        elif status == "floor_fail":
            d["llm_try"] += 1
            d["floor_fail"] += 1
        elif status == "accepted":
            d["llm_try"] += 1
            d["accepted"] += 1
            acc_orig, acc_llm, acc_num, acc_den = extra
            d["acc_orig"] += acc_orig
            d["acc_llm"] += acc_llm
            d["acc_fid_n"] += acc_num
            d["acc_fid_d"] += acc_den

    total = _new_tool_row()
    for d in per_tool.values():
        for k in total:
            total[k] += d[k]

    if as_json:
        out = {
            "tools": {name: _row(d, use_llm) for name, d in sorted(per_tool.items())},
            "total": _row(total, use_llm),
            "calls_processed": count,
            "fidelity_floor": floor if use_llm else None,
        }
        print(json.dumps(out, indent=2))
    else:
        _print_table(per_tool, total, use_llm, count, floor)


def _row(d, use_llm):
    pre_fid = (d["pre_fid_n"] / d["pre_fid_d"]) if d["pre_fid_d"] else 1.0
    row = {
        "n": d["n"],
        "orig_tokens": approx_tokens(d["orig"]),
        "prefilter_tokens": approx_tokens(d["pre"]),
        "pct_saved_prefilter": round(_pct(d["orig"] - d["pre"], d["orig"]), 1),
        "prefilter_fidelity": round(pre_fid, 3),
    }
    if use_llm:
        acc_fid = (d["acc_fid_n"] / d["acc_fid_d"]) if d["acc_fid_d"] else None
        final_fid = (d["final_fid_n"] / d["final_fid_d"]) if d["final_fid_d"] else 1.0
        row.update({
            "llm_tried": d["llm_try"],
            "llm_skipped_small": d["skip_small"],
            "llm_skipped_large": d["skip_large"],
            "llm_empty_fail": d["empty_fail"],
            "llm_floor_fail": d["floor_fail"],
            "llm_accepted": d["accepted"],
            "llm_accepted_pct_saved": round(_pct(d["acc_orig"] - d["acc_llm"], d["acc_orig"]), 1) if d["acc_orig"] else None,
            "llm_accepted_fidelity": round(acc_fid, 3) if acc_fid is not None else None,
            "final_tokens": approx_tokens(d["final"]),
            "pct_saved_final": round(_pct(d["orig"] - d["final"], d["orig"]), 1),
            "final_fidelity_floor_enforced": round(final_fid, 3),
        })
    return row


def _pct(saved, total):
    return (saved / total * 100.0) if total else 0.0


def _print_table(per_tool, total, use_llm, count, floor):
    if use_llm:
        headers = ["tool", "n", "orig_tok", "pre_tok", "%pre", "pre_fid", "try", "skip", "fail", "acc", "%final", "final_fid"]
        widths = [26, 5, 9, 9, 6, 7, 4, 5, 5, 4, 7, 9]
    else:
        headers = ["tool", "n", "orig_tok", "prefilt_tok", "%pre", "fidelity"]
        widths = [28, 5, 11, 12, 7, 8]

    def fmt_row(name, d):
        pre_fid = (d["pre_fid_n"] / d["pre_fid_d"]) if d["pre_fid_d"] else 1.0
        cells = [name, d["n"], approx_tokens(d["orig"]), approx_tokens(d["pre"]),
                 f"{_pct(d['orig']-d['pre'], d['orig']):.1f}%", f"{pre_fid*100:.1f}%"]
        if use_llm:
            final_fid = (d["final_fid_n"] / d["final_fid_d"]) if d["final_fid_d"] else 1.0
            skip = d["skip_small"] + d["skip_large"]
            fail = d["empty_fail"] + d["floor_fail"]
            cells += [d["llm_try"], skip, fail, d["accepted"],
                      f"{_pct(d['orig']-d['final'], d['orig']):.1f}%", f"{final_fid*100:.1f}%"]
        return cells

    def line(cells):
        return "  ".join(str(c).ljust(w) for c, w in zip(cells, widths))

    print(f"squeeze eval -- {count} tool_result blocks processed")
    if use_llm:
        print(f"(fidelity floor {floor}: any LLM result below it is discarded, falls back to prefilter-only)")
    print()
    print(line(headers))
    print(line(["-" * w for w in widths]))
    for name, d in sorted(per_tool.items(), key=lambda kv: -kv[1]["orig"]):
        print(line(fmt_row(name, d)))
    print(line(["-" * w for w in widths]))
    print(line(fmt_row("TOTAL", total)))
    if use_llm:
        skip = total["skip_small"] + total["skip_large"]
        fail = total["empty_fail"] + total["floor_fail"]
        print(f"\ntry=attempted a model call  skip={skip} (skip_small={total['skip_small']} under "
              f"{LLM_MIN_CHARS} chars not worth it, skip_large={total['skip_large']} over {LLM_MAX_CHARS} "
              f"chars too big for one shot)  fail={fail} (empty_fail={total['empty_fail']} empty/short "
              f"response, floor_fail={total['floor_fail']} below the {floor} fidelity floor)  "
              f"acc={total['accepted']} (LLM result actually used)")


# ---------------------------------------------------------------------------
# filter subcommand (the production path)

def run_filter(model, truncate=False, floor=FIDELITY_FLOOR):
    text = sys.stdin.read()
    seen_hashes = {}  # single-shot invocation: no cross-call session memo here
    compressed, _ = prefilter(text, seen_hashes, truncate=truncate)
    final = compressed
    if model:
        final, _status, _extra = _apply_llm_stage(text, compressed, model, floor)
    sys.stdout.write(final)


# ---------------------------------------------------------------------------
# CLI

def main(argv=None):
    parser = argparse.ArgumentParser(prog="squeeze", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_eval = sub.add_parser("eval", help="replay a transcript through the pipeline and report savings")
    p_eval.add_argument("transcript")
    p_eval.add_argument("--no-llm", action="store_true", help="skip the local-LLM stage entirely")
    p_eval.add_argument("--model", default=DEFAULT_MODEL)
    p_eval.add_argument("--limit", type=int, default=None, help="only process the first N tool results")
    p_eval.add_argument("--json", action="store_true")
    p_eval.add_argument("--truncate", action="store_true",
                         help="allow middle-truncation of huge blobs (lossy, opt-in; off by default)")
    p_eval.add_argument("--floor", type=float, default=FIDELITY_FLOOR,
                         help=f"discard LLM results below this fidelity, fall back to prefilter-only (default {FIDELITY_FLOOR})")

    p_filter = sub.add_parser("filter", help="read a tool result on stdin, write the compressed version to stdout")
    p_filter.add_argument("--model", default=None, help=f"local Ollama model to summarize with (e.g. {DEFAULT_MODEL})")
    p_filter.add_argument("--truncate", action="store_true",
                          help="allow middle-truncation of huge blobs (lossy, opt-in; off by default)")
    p_filter.add_argument("--floor", type=float, default=FIDELITY_FLOOR,
                          help=f"discard LLM results below this fidelity, fall back to prefilter-only (default {FIDELITY_FLOOR})")

    args = parser.parse_args(argv)
    if args.cmd == "eval":
        run_eval(args.transcript, args.limit, not args.no_llm, args.model, args.json,
                  truncate=args.truncate, floor=args.floor)
    elif args.cmd == "filter":
        run_filter(args.model, truncate=args.truncate, floor=args.floor)


if __name__ == "__main__":
    main()
