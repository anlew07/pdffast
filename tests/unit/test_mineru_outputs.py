"""MinerU output discovery keeps selection semantics with one tree scan."""

from __future__ import annotations

import os
import runpy
import sys
import types
from contextlib import contextmanager
from pathlib import Path

import pytest


WORKER_PROGRAM = Path(__file__).parents[2] / "pdffast/providers/adapters/_worker_programs/mineru.py"
WORKER = runpy.run_path(str(WORKER_PROGRAM))


def _write(path: Path, content: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _count_walks(monkeypatch):
    original_walk = os.walk
    walks = []

    def counted_walk(root):
        walks.append(root)
        return original_walk(root)

    monkeypatch.setattr(os, "walk", counted_walk)
    return walks


def test_single_scan_selects_exact_markdown_and_first_sorted_refs(tmp_path, monkeypatch):
    root = tmp_path / "mineru_output"
    exact_small = _write(root / "nested" / "paper.md", "small")
    exact_large = _write(root / "z" / "paper.md", "larger exact")
    _write(root / "a" / "other.md", "much larger non-exact markdown")
    _write(root / "z" / "paper_content_list_v2.json")
    v2_first = _write(root / "a" / "paper_content_list_v2.json")
    _write(root / "z" / "paper_content_list.json")
    content_first = _write(root / "a" / "paper_content_list.json")
    _write(root / "z" / "paper_middle.json")
    middle_first = _write(root / "a" / "paper_middle.json")
    unrelated = _write(root / "images" / "page-1.png", "image")

    walks = _count_walks(monkeypatch)
    inspected = []
    original_is_file = Path.is_file

    def counted_is_file(path):
        inspected.append(path)
        return original_is_file(path)

    monkeypatch.setattr(Path, "is_file", counted_is_file)
    markdown, refs, _files = WORKER["scan_outputs"](root, "paper")
    assert markdown == exact_large
    assert markdown != exact_small
    assert refs == [str(exact_large), str(v2_first), str(content_first), str(middle_first)]
    assert walks == [root]
    assert unrelated not in inspected


def test_single_scan_uses_largest_markdown_when_no_exact_name(tmp_path, monkeypatch):
    root = tmp_path / "mineru_output"
    smaller = _write(root / "a.md", "a")
    larger = _write(root / "nested" / "b.md", "larger")
    walks = _count_walks(monkeypatch)
    markdown, refs, _files = WORKER["scan_outputs"](root, "paper")
    assert markdown == larger
    assert markdown != smaller
    assert refs == [str(larger)]
    assert walks == [root]


@pytest.mark.parametrize("stem", ["paper", "no-exact-match"])
def test_equal_size_markdown_selection_is_stable(tmp_path, monkeypatch, stem):
    first = _write(tmp_path / "a" / "paper.md", "first")
    last = _write(tmp_path / "z" / "paper.md", "other")
    for order in ((last, first), (first, last)):
        monkeypatch.setattr(os, "walk", lambda _: [(p.parent, [], [p.name]) for p in order])
        markdown, refs, _ = WORKER["scan_outputs"](tmp_path, stem)
        assert markdown == first
        assert refs == [str(first)]


def test_single_scan_reports_files_for_missing_markdown_diagnostic(tmp_path, monkeypatch):
    root = tmp_path / "mineru_output"
    ref = _write(root / "nested" / "paper_middle.json", "{}")
    for index in range(100):
        _write(root / "other" / f"artifact-{index:03}.bin")
    walks = _count_walks(monkeypatch)
    markdown, refs, files = WORKER["scan_outputs"](root, "paper")
    assert markdown is None
    assert refs == [str(ref)]
    assert len(files) == 80
    assert walks == [root]


def test_missing_markdown_still_raises_with_output_file_diagnostic(tmp_path, monkeypatch):
    root = tmp_path / "mineru_output"
    input_pdf = tmp_path / "paper.pdf"
    input_pdf.write_bytes(b"pdf")
    previous = _write(root / "paper.md", "previous result")
    _write(root / "paper_middle.json", "{}")

    def do_parse(**kwargs):
        _write(Path(kwargs["output_dir"]) / "paper_middle.json", "{}")

    mineru = types.ModuleType("mineru")
    cli = types.ModuleType("mineru.cli")
    common = types.ModuleType("mineru.cli.common")
    common.do_parse = do_parse
    common.read_fn = lambda _path: b"pdf"
    monkeypatch.setitem(sys.modules, "mineru", mineru)
    monkeypatch.setitem(sys.modules, "mineru.cli", cli)
    monkeypatch.setitem(sys.modules, "mineru.cli.common", common)

    @contextmanager
    def capture_supplemental(*_args):
        yield {}

    with pytest.raises(FileNotFoundError, match="MinerU 未生成 Markdown") as error:
        WORKER["parse_request"](
            {"input": str(input_pdf), "output_dir": str(tmp_path)},
            capture_supplemental,
        )
    assert "paper_middle.json" in str(error.value)
    assert previous.read_text() == "previous result"
