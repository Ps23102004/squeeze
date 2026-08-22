"""One-off measurement, not part of the squeeze package: across every real
Claude Code transcript on this machine, how much of tool_result content is
even a CANDIDATE for text compression?

Reports two different views, because they disagree under resampling -- a
heavy tail of a few huge sessions can dominate raw byte totals:
  - byte-weighted: % of ALL tool-output bytes in each band (what the corpus
    as a whole contains)
  - session-weighted: median (and IQR) of each session's OWN band %age
    (what a "typical" session looks like, robust to a few giants)

Bands: below LLM_MIN_CHARS (too small to bother), compressible
(LLM_MIN_CHARS..LLM_MAX_CHARS), above it (too big for one shot), non-text
(images/documents, out of scope entirely). No model calls, no network.

Run: python3 survey.py [~/.claude/projects] [--sample N] [--seed S]
--sample/--seed let a reader reproduce a random subsample instead of the
full corpus, to see how much the byte-weighted numbers move.
"""
import argparse
import glob
import json
import os
import random
import statistics
import sys

LLM_MIN_CHARS = 4000
LLM_MAX_CHARS = 20000


def tool_result_blocks(path):
    """Yield (tool_name, text_len, image_bytes) per tool_result block,
    streamed line-by-line -- mirrors squeeze.parse_transcript's field
    layout but also separates out non-text (image/document) bytes, which
    the shipped library intentionally doesn't touch."""
    tool_names = {}
    with open(path, "r", errors="replace") as f:
        for line in f:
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
                        name = tool_names.get(block.get("tool_use_id"), "unknown")
                        c = block.get("content")
                        if isinstance(c, str):
                            if c:
                                yield name, len(c), 0
                        elif isinstance(c, list):
                            text_len = image_bytes = 0
                            for b in c:
                                if not isinstance(b, dict):
                                    continue
                                t = b.get("type")
                                if t == "text":
                                    text_len += len(b.get("text", ""))
                                elif t == "image":
                                    src = b.get("source", {})
                                    image_bytes += len(src.get("data", "")) if isinstance(src, dict) else 0
                                elif t == "document":
                                    image_bytes += len(json.dumps(b))
                            if text_len or image_bytes:
                                yield name, text_len, image_bytes


def band(n):
    if n <= 0:
        return None
    if n < LLM_MIN_CHARS:
        return "below"
    if n <= LLM_MAX_CHARS:
        return "compressible"
    return "above"


def scan(path):
    """One session's band totals + per-tool breakdown. None if it had no
    tool_result content at all (excluded from session-weighted stats)."""
    totals = {"below": 0, "compressible": 0, "above": 0, "non_text": 0}
    per_tool = {}
    for name, text_len, image_bytes in tool_result_blocks(path):
        d = per_tool.setdefault(name, dict(below=0, compressible=0, above=0, non_text=0, n=0))
        d["n"] += 1
        b = band(text_len)
        if b:
            d[b] += text_len
            totals[b] += text_len
        if image_bytes:
            d["non_text"] += image_bytes
            totals["non_text"] += image_bytes
    total = sum(totals.values())
    if total == 0:
        return None
    return {"path": path, "total": total, "per_tool": per_tool, **totals}


def quantiles3(values):
    """[p25, median, p75], safe for tiny samples (stdlib statistics)."""
    if len(values) < 2:
        v = values[0] if values else 0.0
        return v, v, v
    return tuple(statistics.quantiles(values, n=4, method="inclusive"))


def report(sessions, label):
    grand_totals = {"below": 0, "compressible": 0, "above": 0, "non_text": 0}
    per_tool = {}
    n_calls = 0
    for s in sessions:
        for k in grand_totals:
            grand_totals[k] += s[k]
        for name, d in s["per_tool"].items():
            n_calls += d["n"]
            agg = per_tool.setdefault(name, dict(below=0, compressible=0, above=0, non_text=0, n=0))
            agg["n"] += d["n"]
            for k in ("below", "compressible", "above", "non_text"):
                agg[k] += d[k]

    grand = sum(grand_totals.values())
    print(f"\n=== {label}: {len(sessions)} sessions with tool_result content, "
          f"{n_calls:,} tool_result blocks, {grand:,} bytes total ===")

    print("\nBYTE-WEIGHTED (% of all bytes in this set -- dominated by the biggest sessions):")
    print(f"{'band':14s} {'bytes':>16s} {'% of total':>11s}")
    for k in ("below", "compressible", "above", "non_text"):
        pct = 100 * grand_totals[k] / grand if grand else 0
        print(f"{k:14s} {grand_totals[k]:16,d} {pct:10.1f}%")
    print(f"{'TOTAL':14s} {grand:16,d} {100.0:10.1f}%")

    print("\nSESSION-WEIGHTED (each session's OWN band %, then median/IQR across sessions):")
    print(f"{'band':14s} {'median%':>9s} {'p25%':>7s} {'p75%':>7s}")
    for k in ("below", "compressible", "above", "non_text"):
        fracs = [100 * s[k] / s["total"] for s in sessions]
        q1, med, q3 = quantiles3(fracs)
        print(f"{k:14s} {med:8.1f}% {q1:6.1f}% {q3:6.1f}%")

    ranked = sorted(sessions, key=lambda s: -s["total"])
    print(f"\nHEAVY TAIL (top 10 sessions by tool-output bytes, of {len(sessions)}):")
    print(f"{'session':46s} {'bytes':>14s} {'% of set':>9s}")
    for s in ranked[:10]:
        pct = 100 * s["total"] / grand if grand else 0
        print(f"{os.path.basename(s['path']):46s} {s['total']:14,d} {pct:8.1f}%")
    for n in (10, 20, 50):
        top_n = ranked[:n]
        if len(top_n) < n:
            continue
        share = 100 * sum(s["total"] for s in top_n) / grand if grand else 0
        print(f"top {n} of {len(sessions)} sessions hold {share:.1f}% of this set's bytes")

    print("\nby tool (top 15 by total bytes):")
    print(f"{'tool':32s} {'n':>7s} {'below':>13s} {'compressible':>13s} {'above':>13s} {'non_text':>13s}")
    tool_ranked = sorted(
        per_tool.items(),
        key=lambda kv: -(kv[1]["below"] + kv[1]["compressible"] + kv[1]["above"] + kv[1]["non_text"]),
    )
    for name, d in tool_ranked[:15]:
        print(f"{name:32s} {d['n']:7,d} {d['below']:13,d} {d['compressible']:13,d} {d['above']:13,d} {d['non_text']:13,d}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("root", nargs="?", default="~/.claude/projects")
    parser.add_argument("--sample", type=int, default=None,
                         help="randomly sample N transcript files instead of the full sweep")
    parser.add_argument("--seed", type=int, default=0, help="random seed for --sample (default 0)")
    args = parser.parse_args()

    root = os.path.expanduser(args.root)
    files = sorted(glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True))
    disk_bytes = sum(os.path.getsize(p) for p in files)
    print(f"stat pass: {len(files)} files, {disk_bytes/1e9:.2f} GB on disk under {root}", file=sys.stderr)

    label = "FULL SWEEP"
    if args.sample:
        n = min(args.sample, len(files))
        files = random.Random(args.seed).sample(files, n)
        label = f"RANDOM SAMPLE (n={n}, seed={args.seed})"
    print(f"scanning: {label}", file=sys.stderr)

    sessions = []
    n_err = 0
    for i, path in enumerate(files):
        try:
            s = scan(path)
            if s:
                sessions.append(s)
        except Exception:
            n_err += 1
        if (i + 1) % 400 == 0:
            print(f"  {i+1}/{len(files)} files scanned...", file=sys.stderr)

    if n_err:
        print(f"({n_err} files skipped: malformed/unreadable)", file=sys.stderr)
    report(sessions, label)


if __name__ == "__main__":
    main()
