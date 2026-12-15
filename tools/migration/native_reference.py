"""Read native V2 artifacts for the opt-in migration checks."""

import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .baseline import capture_manifest


def _replay_v2(root: Path, pdf: Path, run: Path) -> None:
    """Execute the frozen native stages independently, without writing to V2."""
    manifest = Path(__file__).resolve().parents[2] / "tests/contracts/reference_source_manifest.json"
    if capture_manifest(root) != json.loads(manifest.read_bytes()):
        raise ValueError("V2 source manifest mismatch, refusing to generate a reference")

    def stage(script: str, *args: str | Path) -> None:
        subprocess.run(
            [root / ".venv/bin/python", "-I", "-B", root / "scripts" / script, *args],
            cwd=run, check=True, stdout=subprocess.DEVNULL,
        )

    templates = root / "configs/templates.json"
    profile, snapshot = run / "page_profile.json", run / "page_snapshot.jsonl"
    template, alignment = run / "template_analysis.json", run / "section_alignment.json"
    structure = run / "page_structure.json"
    tables, flow = run / "05_stage5", run / "06_stage6"
    stage("1_page_profiler.py", pdf, "--output", profile, "--snapshot-output", snapshot, "--table-mode", "auto")
    stage("2_template_analyzer.py", profile, "--templates", templates, "--output", template)
    stage("3_section_aligner.py", template, "--templates", templates, "--snapshot", snapshot, "--output", alignment)
    stage("4_page_structure_builder.py", snapshot, "--profile", profile, "--alignment", alignment, "--output", structure)
    stage("5_table_recovery.py", structure, snapshot, "--output", tables)
    stage("6_text_flow_normalizer.py", snapshot, structure, tables / "result.json", "--output", flow)
    stage(
        "7_native_evidence_manifest.py", "--profile", profile, "--snapshot", snapshot,
        "--template", template, "--alignment", alignment, "--structure", structure,
        "--stage5", tables / "result.json", "--stage6-dir", flow, "--output", run / "07_stage7",
    )


def load_native_reference(root: Path, pdf: Path, tmp_path: Path) -> tuple[str, dict, dict]:
    """Prefer stored evidence. Only an absent run permits an isolated V2 replay."""
    def read(directory: Path, source: str) -> tuple[str, dict, dict]:
        flow = json.loads((directory / "06_stage6/normalized_text_flow.json").read_bytes())
        evidence = json.loads((directory / "07_stage7/evidence_manifest.json").read_bytes())
        return source, flow, evidence

    run = root / "outputs/pipeline_runs" / f"{pdf.stem}_final_bench_v1"
    if run.exists() or run.is_symlink():
        marker = root / "rebuild_manifest.json"
        rebuilt = marker.is_file() and json.loads(marker.read_bytes()).get("rebuild") is True
        return read(run, "stored-rebuild" if rebuilt else "stored")

    with TemporaryDirectory(prefix="reference-v2-", dir=tmp_path) as work:
        run = Path(work)
        _replay_v2(root, pdf, run)
        return read(run, "v2-replay")
