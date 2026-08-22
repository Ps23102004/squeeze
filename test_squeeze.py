"""Plain-assert tests. Run with: python3 test_squeeze.py
No network calls -- the Ollama call is stubbed."""
import json
import os
import tempfile

import squeeze


def test_strip_ansi():
    assert squeeze.strip_ansi("\x1b[31mred\x1b[0m plain") == "red plain"
    assert squeeze.strip_ansi("no escapes here") == "no escapes here"


def test_collapse_whitespace():
    text = "a  \nb\n\n\n\nc   "
    out = squeeze.collapse_whitespace(text)
    assert out == "a\nb\n\nc"


def test_drop_noise_paths():
    text = "src/main.py\nnode_modules/lib/index.js\n.git/HEAD\nREADME.md\ndist/bundle.js"
    out, dropped = squeeze.drop_noise_paths(text)
    assert dropped == 3
    assert "node_modules" not in out
    assert ".git/" not in out
    assert "dist/" not in out
    assert "src/main.py" in out
    assert "README.md" in out


def test_collapse_repeated_lines_collapses_long_runs():
    text = "\n".join(["same"] * 10 + ["different"])
    out, collapsed = squeeze.collapse_repeated_lines(text)
    assert collapsed == 9
    assert out.count("same") == 1  # first copy kept
    assert "9 identical lines omitted" in out
    assert "different" in out


def test_collapse_repeated_lines_leaves_short_runs_alone():
    text = "x\nx\ny"  # run of 2, below threshold of 3
    out, collapsed = squeeze.collapse_repeated_lines(text)
    assert collapsed == 0
    assert out == "x\nx\ny"


def test_middle_truncate_keeps_head_and_tail():
    lines = [f"line{i}" for i in range(500)]
    text = "\n".join(lines)
    out, cut = squeeze.middle_truncate(text, head=10, tail=5)
    assert cut == 500 - 10 - 5
    assert "line0" in out
    assert "line9" in out
    assert "line499" in out
    assert "lines omitted" in out
    assert "line250" not in out  # a middle line should be gone


def test_middle_truncate_noop_on_small_input():
    text = "\n".join(f"l{i}" for i in range(20))
    out, cut = squeeze.middle_truncate(text)
    assert cut == 0
    assert out == text


def test_prefilter_does_not_truncate_by_default():
    # Truncation is the only lossy prefilter step (measured: it's the sole
    # cause of the fidelity drop below 100% on a real session) -- it must be
    # opt-in, never applied unless explicitly requested.
    huge = "\n".join(f"line{i} /a/b/{i}.py" for i in range(500))
    seen = {}
    compressed, stats = squeeze.prefilter(huge, seen)
    assert stats["truncated_cut"] == 0
    assert "line250" in compressed  # nothing from the middle was dropped


def test_prefilter_truncates_when_opted_in():
    huge = "\n".join(f"line{i} /a/b/{i}.py" for i in range(500))
    seen = {}
    compressed, stats = squeeze.prefilter(huge, seen, truncate=True)
    assert stats["truncated_cut"] > 0
    assert "line250" not in compressed


def test_dedup_via_session_memo():
    seen = {}
    content = "the exact same file contents\nline two\n" * 50  # big enough that the note is a real saving
    compressed1, stats1 = squeeze.prefilter(content, seen, tool_use_id="toolu_1")
    assert stats1["dup_of"] is None
    assert compressed1.strip() != ""

    compressed2, stats2 = squeeze.prefilter(content, seen, tool_use_id="toolu_2")
    assert stats2["dup_of"] == "toolu_1"
    assert "identical to output of tool_use toolu_1" in compressed2
    assert len(compressed2) < len(compressed1)


def test_fidelity_full_when_unchanged():
    original = 'Error: file /home/user/report.csv not found (code 4042), see "detail-string"'
    rate, total, matched = squeeze.fidelity(original, original)
    assert total > 0
    assert matched == total
    assert rate == 1.0


def test_fidelity_fails_when_path_or_number_dropped():
    original = 'Error: file /home/user/report.csv not found (code 4042), see "detail-string"'
    # simulate a bad compression that drops the path and the number
    gutted = 'Error: file not found, see "detail-string"'
    rate, total, matched = squeeze.fidelity(original, gutted)
    assert rate < 1.0
    assert matched < total


def test_fidelity_ignores_deliberately_dropped_noise_paths():
    original = "keep: /src/app.py\nnode_modules/pkg/index.js line 12345"
    compressed, _ = squeeze.drop_noise_paths(original)
    # the node_modules path is gone on purpose -- that must not count as a
    # fidelity failure since dropping it is the intended behavior.
    rate, total, matched = squeeze.fidelity(original, compressed)
    assert rate == 1.0


def test_llm_summarize_degrades_gracefully_when_ollama_unreachable(monkeypatch):
    monkeypatch.setattr(squeeze, "call_ollama", lambda model, prompt, num_predict, timeout=60: None)
    text = "some tool output that would normally get summarized"
    out, ok = squeeze.llm_summarize(text, "gemma4:e2b-mlx")
    assert out == text  # falls back to the unmodified prefiltered text
    assert ok is False


def test_llm_summarize_treats_empty_response_as_failure_not_saving(monkeypatch):
    # The exact trap that motivated this guard: a thinking model with no
    # think=False burns its num_predict budget on hidden reasoning and
    # returns "". That must never be scored as a compression win.
    monkeypatch.setattr(squeeze, "call_ollama", lambda model, prompt, num_predict, timeout=60: "")
    text = "some tool output that would normally get summarized, at real length"
    out, ok = squeeze.llm_summarize(text, "gemma4:e2b-mlx")
    assert ok is False
    assert out == text  # falls back to the prefiltered text, not the empty string


def test_llm_summarize_accepts_a_real_short_response(monkeypatch):
    monkeypatch.setattr(squeeze, "call_ollama", lambda model, prompt, num_predict, timeout=60: "a real summary here")
    out, ok = squeeze.llm_summarize("original text" * 100, "gemma4:e2b-mlx")
    assert ok is True
    assert out == "a real summary here"


def test_compute_num_predict_scales_with_input_and_stays_in_bounds():
    small = squeeze.compute_num_predict(100)  # tiny input
    big = squeeze.compute_num_predict(100_000)  # huge input
    assert small == squeeze.OLLAMA_NUM_PREDICT_MIN  # floor applied
    assert big == squeeze.OLLAMA_NUM_PREDICT_MAX  # cap applied
    mid = squeeze.compute_num_predict(8000)  # 2000 tokens * 0.3 = 600, inside bounds
    assert squeeze.OLLAMA_NUM_PREDICT_MIN < mid < squeeze.OLLAMA_NUM_PREDICT_MAX


def test_apply_llm_stage_skips_small_input():
    # below LLM_MIN_CHARS -- not worth a model call at all
    final, status, extra = squeeze._apply_llm_stage("orig", "short", "model", 0.9)
    assert status == "skip_small"
    assert final == "short"
    assert extra is None


def test_apply_llm_stage_skips_large_input():
    # above LLM_MAX_CHARS -- a single-shot summary can't preserve enough, don't even try
    huge = "x" * (squeeze.LLM_MAX_CHARS + 1)
    final, status, extra = squeeze._apply_llm_stage(huge, huge, "model", 0.9)
    assert status == "skip_large"
    assert final == huge


def test_apply_llm_stage_discards_result_below_fidelity_floor(monkeypatch):
    # A real path/number-bearing input, LLM stage returns something real but
    # unfaithful -- the floor must reject it and fall back to prefilter-only,
    # never silently hand back a result that would make an agent hallucinate.
    original = "path /a/b/c.py value 12345\n" * 200  # ~5,400 chars: in the "worth trying" band
    monkeypatch.setattr(squeeze, "llm_summarize",
                         lambda text, model: ("a vague summary with no real content", True))
    final, status, extra = squeeze._apply_llm_stage(original, original, "model", floor=0.9)
    assert status == "floor_fail"
    assert final == original  # fell back to prefilter-only, not the bad LLM output
    assert extra is None


def test_apply_llm_stage_accepts_result_meeting_the_floor(monkeypatch):
    original = "path /a/b/c.py value 12345\n" * 200
    monkeypatch.setattr(squeeze, "llm_summarize", lambda text, model: (original, True))  # perfect fidelity
    final, status, extra = squeeze._apply_llm_stage(original, original, "model", floor=0.9)
    assert status == "accepted"
    assert final == original
    assert extra is not None


def test_parse_transcript_matches_tool_use_to_tool_result(tmp_path=None):
    lines = [
        {
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "toolu_A", "name": "Bash", "input": {}}
                ],
            }
        },
        "not even json {{{",  # malformed line, must be skipped
        {
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_A", "content": "hello output"}
                ],
            }
        },
    ]
    fd, path = tempfile.mkstemp(suffix=".jsonl")
    try:
        with os.fdopen(fd, "w") as f:
            for item in lines:
                f.write(item if isinstance(item, str) else json.dumps(item))
                f.write("\n")
        results = list(squeeze.parse_transcript(path))
        assert results == [("Bash", "toolu_A", "hello output")]
    finally:
        os.remove(path)


def test_parse_transcript_handles_list_content_blocks():
    lines = [
        {"message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "toolu_B", "name": "Read", "input": {}}
        ]}},
        {"message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_B", "content": [
                {"type": "text", "text": "line one"},
                {"type": "text", "text": "line two"},
            ]}
        ]}},
    ]
    fd, path = tempfile.mkstemp(suffix=".jsonl")
    try:
        with os.fdopen(fd, "w") as f:
            for item in lines:
                f.write(json.dumps(item))
                f.write("\n")
        results = list(squeeze.parse_transcript(path))
        assert results == [("Read", "toolu_B", "line one\nline two")]
    finally:
        os.remove(path)


class _FakeMonkeypatch:
    """Tiny stand-in for pytest's monkeypatch fixture (stdlib only, no pytest)."""

    def __init__(self):
        self._restore = []

    def setattr(self, obj, name, value):
        self._restore.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def undo(self):
        for obj, name, old in reversed(self._restore):
            setattr(obj, name, old)


def run_all():
    tests = [v for k, v in globals().items() if k.startswith("test_")]
    passed = 0
    for t in tests:
        mp = _FakeMonkeypatch()
        try:
            if "monkeypatch" in t.__code__.co_varnames[: t.__code__.co_argcount]:
                t(mp)
            else:
                t()
            print(f"PASS {t.__name__}")
            passed += 1
        finally:
            mp.undo()
    print(f"\n{passed}/{len(tests)} tests passed")
    if passed != len(tests):
        raise SystemExit(1)


if __name__ == "__main__":
    run_all()
