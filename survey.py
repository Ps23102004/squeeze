"""One-off measurement, not part of the squeeze package: across every real
Claude Code transcript on this machine, how much of tool_result content is
even a CANDIDATE for text compression?

Answers: what fraction of tool-output bytes are below LLM_MIN_CHARS (too
small to bother), in the compressible band (LLM_MIN_CHARS..LLM_MAX_CHARS),
above it (too big for one shot), or non-text (images/documents, out of
scope entirely) -- broken down by tool name. No model calls, no network.

Run: python3 survey.py [~/.claude/projects]
"""
import glob
import json
import os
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


def main():
    root = os.path.expanduser(sys.argv[1] if len(sys.argv) > 1 else "~/.claude/projects")
    files = sorted(glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True))

    # stat-first: know the scale before parsing a single byte
    disk_bytes = sum(os.path.getsize(p) for p in files)
    print(f"stat pass: {len(files)} files, {disk_bytes/1e9:.2f} GB on disk under {root}", file=sys.stderr)

    totals = {"below": 0, "compressible": 0, "above": 0, "non_text": 0}
    per_tool = {}
    n_calls = 0
    n_err = 0

    for i, path in enumerate(files):
        try:
            for name, text_len, image_bytes in tool_result_blocks(path):
                n_calls += 1
                d = per_tool.setdefault(name, dict(below=0, compressible=0, above=0, non_text=0, n=0))
                d["n"] += 1
                b = band(text_len)
                if b:
                    d[b] += text_len
                    totals[b] += text_len
                if image_bytes:
                    d["non_text"] += image_bytes
                    totals["non_text"] += image_bytes
        except Exception:
            n_err += 1
        if (i + 1) % 400 == 0:
            print(f"  {i+1}/{len(files)} files scanned...", file=sys.stderr)

    grand = sum(totals.values())
    print(f"\n{len(files) - n_err}/{len(files)} files parsed OK, {n_calls} tool_result blocks, "
          f"{grand:,} bytes of tool_result content total\n")
    print(f"{'band':14s} {'bytes':>16s} {'% of total':>11s}")
    for k in ("below", "compressible", "above", "non_text"):
        pct = 100 * totals[k] / grand if grand else 0
        print(f"{k:14s} {totals[k]:16,d} {pct:10.1f}%")
    print(f"{'TOTAL':14s} {grand:16,d} {100.0:10.1f}%")

    print("\nby tool (top 20 by total bytes):")
    print(f"{'tool':32s} {'n':>7s} {'below':>13s} {'compressible':>13s} {'above':>13s} {'non_text':>13s}")
    ranked = sorted(
        per_tool.items(),
        key=lambda kv: -(kv[1]["below"] + kv[1]["compressible"] + kv[1]["above"] + kv[1]["non_text"]),
    )
    for name, d in ranked[:20]:
        print(f"{name:32s} {d['n']:7,d} {d['below']:13,d} {d['compressible']:13,d} {d['above']:13,d} {d['non_text']:13,d}")


if __name__ == "__main__":
    main()
