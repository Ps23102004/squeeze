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
LLM_MIN_CHARS = 4000          # only summarize prefiltered results bigger than this
TRUNCATE_HEAD_LINES = 150
TRUNCATE_TAIL_LINES = 50
TRUNCATE_MIN_LINES = TRUNCATE_HEAD_LINES + TRUNCATE_TAIL_LINES + 20
REPEAT_THRESHOLD = 3           # a run of >= this many identical lines gets collapsed
OLLAMA_URL = "http://localhost:11434/api/generate"
DEFAULT_MODEL = "gemma4:e2b-mlx"   # gemma4:e4b-mlx measured ~21s/call warm on this box; e2b is ~80x faster
OLLAMA_NUM_PREDICT = 400      # token budget for a real summary, not the empty-response trap at num_predict=8
OLLAMA_KEEP_ALIVE = "30m"
LLM_MIN_OUTPUT_CHARS = 10     # shorter (or empty) than this = treat as a FAILED compression, not a saving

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


def prefilter(text, seen_hashes, tool_use_id=None):
    """Run the full deterministic pipeline. `seen_hashes` is a session-scoped
    {content_hash: tool_use_id} memo used to dedupe repeated file content."""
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
    text, stats["truncated_cut"] = middle_truncate(text)
    return text, stats


# ---------------------------------------------------------------------------
# Optional local-LLM pass

def call_ollama(model, prompt, timeout=60):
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
        "options": {"temperature": 0, "num_predict": OLLAMA_NUM_PREDICT},
    }).encode()
    req = urllib.request.Request(
        OLLAMA_URL, data=body, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read()).get("response", "").strip()
    except Exception:
        return None


def llm_summarize(text, model):
    """Returns (result_text, ok). ok=False means the LLM stage did not
    produce a usable result (Ollama unreachable, or the response was empty
    or suspiciously short) and result_text falls back to the unchanged
    prefiltered text -- callers must never count a failed call as a saving."""
    prompt = (
        "Compress the following tool output so another AI agent keeps only what "
        "it needs. Preserve every file path, number, and error string verbatim. "
        "Drop narrative filler and repeated boilerplate. Be as short as possible.\n\n"
        f"---\n{text}\n---\nCompressed:"
    )
    out = call_ollama(model, prompt)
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

def run_eval(path, limit, use_llm, model, as_json):
    seen_hashes = {}
    per_tool = {}
    count = 0
    for name, tool_id, text in parse_transcript(path, limit=limit):
        count += 1
        orig_chars = len(text)
        compressed, _ = prefilter(text, seen_hashes, tool_id)
        pre_chars = len(compressed)
        final = compressed
        llm_tried = llm_failed = 0
        if use_llm and pre_chars > LLM_MIN_CHARS:
            llm_tried = 1
            final, ok = llm_summarize(compressed, model)
            if not ok:
                llm_failed = 1
        llm_chars = len(final)
        rate, den, num = fidelity(text, final)
        d = per_tool.setdefault(name, dict(n=0, orig=0, pre=0, llm=0, fid_num=0, fid_den=0, llm_tried=0, llm_failed=0))
        d["n"] += 1
        d["orig"] += orig_chars
        d["pre"] += pre_chars
        d["llm"] += llm_chars
        d["fid_num"] += num
        d["fid_den"] += den
        d["llm_tried"] += llm_tried
        d["llm_failed"] += llm_failed

    total = dict(n=0, orig=0, pre=0, llm=0, fid_num=0, fid_den=0, llm_tried=0, llm_failed=0)
    for d in per_tool.values():
        for k in total:
            total[k] += d[k]

    if as_json:
        out = {
            "tools": {
                name: _row(d, use_llm) for name, d in sorted(per_tool.items())
            },
            "total": _row(total, use_llm),
            "calls_processed": count,
        }
        print(json.dumps(out, indent=2))
    else:
        _print_table(per_tool, total, use_llm, count)


def _row(d, use_llm):
    pct_pre = _pct(d["orig"] - d["pre"], d["orig"])
    pct_llm = _pct(d["orig"] - d["llm"], d["orig"]) if use_llm else None
    fid = (d["fid_num"] / d["fid_den"]) if d["fid_den"] else 1.0
    row = {
        "n": d["n"],
        "orig_tokens": approx_tokens(d["orig"]),
        "prefilter_tokens": approx_tokens(d["pre"]),
        "pct_saved_prefilter": round(pct_pre, 1),
        "fidelity": round(fid, 3),
    }
    if use_llm:
        row["llm_tokens"] = approx_tokens(d["llm"])
        row["pct_saved_llm"] = round(pct_llm, 1)
        row["llm_tried"] = d["llm_tried"]
        row["llm_failed"] = d["llm_failed"]
    return row


def _pct(saved, total):
    return (saved / total * 100.0) if total else 0.0


def _print_table(per_tool, total, use_llm, count):
    if use_llm:
        headers = ["tool", "n", "orig_tok", "prefilt_tok", "llm_tok", "%pre", "%llm", "fidelity", "llm_fail"]
        widths = [28, 5, 11, 12, 9, 7, 7, 8, 8]
    else:
        headers = ["tool", "n", "orig_tok", "prefilt_tok", "%pre", "fidelity"]
        widths = [28, 5, 11, 12, 7, 8]

    def fmt_row(name, d):
        fid = (d["fid_num"] / d["fid_den"]) if d["fid_den"] else 1.0
        cells = [name, d["n"], approx_tokens(d["orig"]), approx_tokens(d["pre"])]
        if use_llm:
            cells += [approx_tokens(d["llm"]), f"{_pct(d['orig']-d['pre'], d['orig']):.1f}%",
                      f"{_pct(d['orig']-d['llm'], d['orig']):.1f}%"]
        else:
            cells += [f"{_pct(d['orig']-d['pre'], d['orig']):.1f}%"]
        cells.append(f"{fid*100:.1f}%")
        if use_llm:
            cells.append(f"{d['llm_failed']}/{d['llm_tried']}")
        return cells

    def line(cells):
        return "  ".join(str(c).ljust(w) for c, w in zip(cells, widths))

    print(f"squeeze eval -- {count} tool_result blocks processed\n")
    print(line(headers))
    print(line(["-" * w for w in widths]))
    for name, d in sorted(per_tool.items(), key=lambda kv: -kv[1]["orig"]):
        print(line(fmt_row(name, d)))
    print(line(["-" * w for w in widths]))
    print(line(fmt_row("TOTAL", total)))


# ---------------------------------------------------------------------------
# filter subcommand (the production path)

def run_filter(model):
    text = sys.stdin.read()
    seen_hashes = {}  # single-shot invocation: no cross-call session memo here
    compressed, _ = prefilter(text, seen_hashes)
    final = compressed
    if model and len(compressed) > LLM_MIN_CHARS:
        final, _ok = llm_summarize(compressed, model)  # _ok=False already falls back to compressed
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

    p_filter = sub.add_parser("filter", help="read a tool result on stdin, write the compressed version to stdout")
    p_filter.add_argument("--model", default=None, help=f"local Ollama model to summarize with (e.g. {DEFAULT_MODEL})")

    args = parser.parse_args(argv)
    if args.cmd == "eval":
        run_eval(args.transcript, args.limit, not args.no_llm, args.model, args.json)
    elif args.cmd == "filter":
        run_filter(args.model)


if __name__ == "__main__":
    main()
