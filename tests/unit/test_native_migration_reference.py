"""The historical reference must stay independent of the parser under test."""

import json

import pytest

from tools.migration.baseline import REFERENCE_FILES
from tools.migration.native_reference import load_native_reference


def test_stored_native_run_wins_even_without_legacy_python(tmp_path):
    root = tmp_path / "v2"
    run = root / "outputs/pipeline_runs/sample_final_bench_v1"
    flow = run / "06_stage6/normalized_text_flow.json"
    evidence = run / "07_stage7/evidence_manifest.json"
    flow.parent.mkdir(parents=True)
    evidence.parent.mkdir()
    flow.write_text('{"records":[{"text":"reference"}]}')
    evidence.write_text('{"summary":{"accounted_word_count":1}}')

    def load():
        return load_native_reference(root, root / "sample.pdf", tmp_path)

    source, actual_flow, actual_evidence = load()
    assert source == "stored"
    assert actual_flow == json.loads(flow.read_bytes())
    assert actual_evidence == json.loads(evidence.read_bytes())
    (root / "rebuild_manifest.json").write_text('{"rebuild":true}')
    assert load()[0] == "stored-rebuild"
    evidence.write_text("invalid")
    with pytest.raises(json.JSONDecodeError):
        load()
    evidence.unlink()
    with pytest.raises(FileNotFoundError, match="evidence_manifest.json"):
        load()
    assert not evidence.exists()


def test_unverified_v2_sources_cannot_supply_a_missing_reference(tmp_path):
    root = tmp_path / "v2"
    for name in REFERENCE_FILES:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("changed")
    with pytest.raises(ValueError, match="source manifest"):
        load_native_reference(root, root / "sample.pdf", tmp_path)
    assert not (root / "outputs").exists()


@pytest.mark.parametrize("fails", [False, True])
def test_replay_files_are_temporary_even_when_a_stage_fails(tmp_path, monkeypatch, fails):
    root = tmp_path / "v2"
    work = tmp_path / "work"
    work.mkdir()

    def replay(reference, pdf, run):
        assert reference == root and pdf == root / "sample.pdf"
        assert run.is_relative_to(work)
        (run / "06_stage6").mkdir(parents=True)
        (run / "06_stage6/normalized_text_flow.json").write_text('{"records":[]}')
        if fails:
            raise RuntimeError("stage 7 failed")
        (run / "07_stage7").mkdir()
        (run / "07_stage7/evidence_manifest.json").write_text('{"summary":{}}')

    monkeypatch.setattr("tools.migration.native_reference._replay_v2", replay)
    if fails:
        with pytest.raises(RuntimeError, match="stage 7 failed"):
            load_native_reference(root, root / "sample.pdf", work)
    else:
        assert load_native_reference(root, root / "sample.pdf", work) == (
            "v2-replay", {"records": []}, {"summary": {}},
        )
    assert not list(work.iterdir())
    assert not root.exists()
