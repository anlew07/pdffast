"""The profiler's page observations reach Section Discovery without a JSONL read."""

import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from pdffast.errors import ParseExecutionError
from pdffast.native import profiler, sections
from pdffast.pipeline import runner
from pdffast.pipeline.context import PipelineContext


def test_profiler_snapshot_passes_directly_to_section_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf = tmp_path / "input.pdf"
    pdf.touch()
    profile_path = tmp_path / "01/page_profile.json"
    snapshot_path = tmp_path / "01/page_snapshot.jsonl"
    object_path = tmp_path / "03/object.json"
    file_path = tmp_path / "03/file.json"
    raw_pages = [
        {"record_type": "page", "page_number": 1, "native_text": "一、基本信息\n正文", "words": [], "chars": []},
        {"record_type": "page", "page_number": 2, "native_text": "二、技术路线\n正文", "words": [], "chars": []},
    ]
    closed = []
    fake_pdf = SimpleNamespace(pages=[
        SimpleNamespace(page_number=number, close=lambda n=number: closed.append(n))
        for number in (1, 2)
    ])
    monkeypatch.setattr(profiler.pdfplumber, "open", lambda path: nullcontext(fake_pdf))

    def capture(*, page, table_mode):
        if page.page_number == 2:
            assert closed == [1], "the first page still retains its PDF layout and text cache"
        return raw_pages[page.page_number - 1]

    monkeypatch.setattr(profiler, "capture_page_evidence", capture)
    monkeypatch.setattr(
        profiler, "profile_page_evidence", lambda page: {"page_number": page["page_number"]}
    )
    snapshot_pages: dict[int, dict] = {}

    profile = profiler.run_profiler(
        pdf_path=pdf,
        profile_output=profile_path,
        snapshot_output=snapshot_path,
        snapshot_pages=snapshot_pages,
    )
    assert snapshot_pages[1] is raw_pages[0]
    assert snapshot_pages[2] is raw_pages[1]
    assert closed == [1, 2]
    assert profile_path.is_file() and snapshot_path.is_file()
    records = [json.loads(line) for line in snapshot_path.read_text(encoding="utf-8").splitlines()]
    assert records[0]["record_type"] == "meta"
    assert records[0]["page_count"] == 2
    assert records[1:] == raw_pages

    original_open = Path.open

    def forbid_snapshot_read(path: Path, mode: str = "r", *args: object, **kwargs: object):
        if path == snapshot_path and "r" in mode:
            raise AssertionError("Section Discovery reopened snapshot JSONL")
        return original_open(path, mode, *args, **kwargs)

    with patch.object(Path, "open", forbid_snapshot_read):
        object_result = sections.run_section_discovery(
            profile_path=profile_path,
            snapshot_path=snapshot_path,
            output_path=object_path,
            profile=profile,
            snapshot_pages=snapshot_pages,
        )

    file_result = sections.run_section_discovery(
        profile_path=profile_path, snapshot_path=snapshot_path, output_path=file_path
    )
    assert object_result == file_result
    assert object_path.read_bytes() == file_path.read_bytes()
    assert [(item["section_id"], item["title"]) for item in object_result["sections"]] == [
        ("observed_section_001", "一、基本信息"),
        ("observed_section_002", "二、技术路线"),
    ]


def test_runner_passes_profiler_snapshot_to_sections_without_file_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = PipelineContext.create(
        project_root=tmp_path,
        pdf=tmp_path / "input.pdf",
        output_root=tmp_path / "outputs",
        run_id="snapshot-handoff",
        case_id="input",
        page_dpi=150,
        region_dpi=150,
        rapidocr_workers=1,
        table_mode="auto",
        capture_output=False,
    )
    observed = {"record_type": "page", "page_number": 1, "native_text": "一、正文"}
    profile = {"source_file": "input.pdf", "page_count": 1}
    captured = {}

    def fake_profiler(**kwargs: object) -> dict:
        kwargs["snapshot_pages"][1] = observed
        kwargs["snapshot_output"].parent.mkdir(parents=True, exist_ok=True)
        kwargs["snapshot_output"].write_text(json.dumps(observed) + "\n", encoding="utf-8")
        return profile

    def fake_sections(**kwargs: object) -> dict:
        captured.update(kwargs)
        raise RuntimeError("stop after section handoff")

    monkeypatch.setattr(runner, "run_profiler", fake_profiler)
    monkeypatch.setattr(runner, "run_section_discovery", fake_sections)
    with pytest.raises(ParseExecutionError, match="stop after section handoff"):
        runner.run_core_pipeline(context)

    assert captured["profile"] is profile
    assert captured["snapshot_pages"][1] is observed
    assert context.artifacts.snapshot.is_file()


@pytest.mark.parametrize("mode", ["minimal", "diagnostic", "full"])
def test_snapshot_storage_keeps_the_same_native_pages(tmp_path, mode):
    from test_native_only_provider_plan import native_pdf, NoProviders
    from pdffast import PDFFastParser

    source = tmp_path / "native.pdf"
    source.write_bytes(native_pdf())
    result = PDFFastParser(
        output_root=tmp_path, output_mode=mode, provider_configs={}, registry=NoProviders(),
    ).parse(source, run_id="native")
    assert result.audit["validation"]["pass"]
    assert [page["page_number"] for page in result.canonical["pages"]] == [1, 2]
    assert "Experiment 1-0" in result.markdown and "Experiment 2-11" in result.markdown
    directory = tmp_path / "native/01_stage1"
    snapshot = directory / "page_snapshot.jsonl"
    profile = json.loads((directory / "page_profile.json").read_bytes())
    evidence = directory.parent / "07_stage7/evidence_manifest.json"
    inputs = json.loads(evidence.read_bytes())["inputs"]
    assert inputs["stage1_snapshot"] == profile["snapshot_file"]
    for path in [evidence, *(Path(inputs[key]) for key in (
        "stage6_noise", "stage6_reading_order", "stage6_paragraphs",
    ))]:
        raw = path.read_text().rstrip("\n")
        if mode == "minimal":
            assert raw == json.dumps(json.loads(raw), ensure_ascii=False, separators=(",", ":"))
        else:
            assert raw == json.dumps(json.loads(raw), ensure_ascii=False, indent=2)
    # 正式文档登记了标准化正文等输入文件的原始字节摘要。
    from hashlib import sha256
    for key in ("native_flow", "quality_gate", "provider_plan", "selected_prediction_index"):
        ref = result.canonical["inputs"][key]
        assert sha256(Path(ref["path"]).read_bytes()).hexdigest() == ref["sha256"]
    if mode == "minimal":
        assert not snapshot.exists()
        assert profile["snapshot_file"] is None
    else:
        assert Path(profile["snapshot_file"]) == snapshot
        meta, first, second = map(json.loads, snapshot.read_text().splitlines())
        assert meta["page_count"] == 2
        assert "Experiment 1-0" in first["native_text"]
        assert "Experiment 2-11" in second["native_text"]
