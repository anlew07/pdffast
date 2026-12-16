"""Use the same frozen checks on the bundled PDF and opt-in real samples."""

from hashlib import sha256
import json
import os
from pathlib import Path

import pytest

from pdffast.native.profiler import run_profiler
from pdffast.native.sections import run_section_discovery, load_snapshot_pages
from pdffast.native.structure import run_page_structure
from pdffast.native.tables import run_table_recovery
from pdffast.native.text_flow import create_text_flow_result, write_text_flow_result
from pdffast.quality.evidence import create_evidence_report, write_evidence_report
from pdffast.quality.gate import evaluate_evidence_report, write_quality_report


def _digest(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(encoded.encode()).hexdigest()


@pytest.fixture(scope="module", params=[
    pytest.param("synthetic.pdf", marks=pytest.mark.migration),
    pytest.param("case_001.pdf", marks=pytest.mark.regression),
    pytest.param("case_002.pdf", marks=pytest.mark.regression),
])
def native_profile(request, tmp_path_factory, migration_baseline):
    name = request.param
    if name == "synthetic.pdf":
        pdf = Path(__file__).resolve().parents[1] / "fixtures/migration" / name
    else:
        root = os.environ.get("PDFFAST_TEST_DATA_ROOT")
        if not root:
            pytest.skip("PDFFAST_TEST_DATA_ROOT is required for real-PDF regression")
        pdf = Path(root).resolve() / "benchmark/samples/real" / name
    expected = migration_baseline["native"][name]
    assert sha256(pdf.read_bytes()).hexdigest() == expected["input_sha256"], f"Unexpected sample: {name}"
    directory = tmp_path_factory.mktemp(pdf.stem)
    profile = directory / "page_profile.json"
    snapshot = directory / "page_snapshot.jsonl"
    run_profiler(pdf_path=pdf, profile_output=profile, snapshot_output=snapshot, table_mode="auto")
    return pdf, profile, snapshot, expected


def test_profiler_artifacts_match_reference(native_profile) -> None:
    _, profile, snapshot, expected = native_profile
    data = json.loads(profile.read_bytes())
    assert data.pop("snapshot_file") == str(snapshot)
    assert _digest(data) == expected["profile_sha256"]
    assert sha256(snapshot.read_bytes()).hexdigest() == expected["snapshot_sha256"]


def test_generic_sections_and_accounting(tmp_path: Path, native_profile) -> None:
    pdf, profile, snapshot, expected = native_profile
    sections_path = tmp_path / "03/section_alignment.json"
    structure = tmp_path / "04/page_structure.json"
    tables_dir = tmp_path / "05"
    flow_dir = tmp_path / "06"
    evidence_dir = tmp_path / "07"
    quality_dir = tmp_path / "08"

    sections = run_section_discovery(profile_path=profile, snapshot_path=snapshot, output_path=sections_path)
    snapshots = load_snapshot_pages(snapshot)
    assert len(sections["pages"]) == sections["page_count"] == len(snapshots) == expected["page_count"]
    assert sections["sections"]
    assert all(
        section["title"] in snapshots[section["anchor_page"]]["native_text"]
        for section in sections["sections"]
    )
    assert not any(section.get("canonical_title") for section in sections["sections"])
    assert all(page["structure_type"] != "unassigned" for page in sections["pages"])

    run_page_structure(snapshot_path=snapshot, profile_path=profile, alignment_path=sections_path, output_path=structure)
    run_table_recovery(structure_path=structure, snapshot_path=snapshot, output_dir=tables_dir)
    flow = create_text_flow_result(snapshot_path=snapshot, structure_path=structure, table_result_path=tables_dir / "result.json")
    write_text_flow_result(flow, flow_dir)
    report = create_evidence_report(
        profile_path=profile, snapshot_path=snapshot, alignment_path=sections_path,
        structure_path=structure, stage5_path=tables_dir / "result.json",
        stage6_dir=flow_dir, text_flow=flow,
    )
    write_evidence_report(report, evidence_dir)
    assert len(report.data["pages"]) == sections["page_count"]
    assert report.data["summary"]["valid_raw_word_count"] > 0
    assert "stage2_template" not in report.data["inputs"]
    assert json.loads((evidence_dir / "evidence_manifest.json").read_text())["summary"] == report.data["summary"]
    quality = evaluate_evidence_report(
        report, manifest_path=evidence_dir / "evidence_manifest.json", pdf_path=pdf,
        output_dir=quality_dir, probe_dpi=150, save_probe_crops=False,
    )
    write_quality_report(quality, quality_dir)
    assert (quality_dir / "quality_gate.json").is_file()

    texts = [record.get("text") for record in flow.normalized_flow["records"]]
    assert len(texts) == expected["record_count"]
    assert _digest(texts) == expected["ordered_text_sha256"]
    for key, count in expected["word_counts"].items():
        assert report.data["summary"][key] == count, key
