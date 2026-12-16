"""Archived diagnostic copies must remain independent of the public documents."""

import json
import os
import shutil
import time
from pathlib import Path

import pytest

from pdffast.pipeline.artifacts import ArtifactPaths


def fixture_run(root: Path, number=1):
    run = root / f"api_{number:032x}"
    a = ArtifactPaths.for_run(run)
    r = a.result
    outputs = {"document": r.document_json, "markdown": r.document_md, "audit": r.audit_json}
    passed = {"status": "PASS", "validation": {"pass": True}}
    for file, value in (
        (r.manifest_json, {"run_id": run.name, "case_id": "legacy", "output_mode": "minimal", "input": {"status": "COMPLETE"},
                           "result": {key: str(path) for key, path in outputs.items()}}),
        (a.production_manifest, {"status": "COMPLETED",
                                  "summary": {"pipeline_failure_count": 0, "terminal_preserve_count": 0}}),
        (a.render_manifest, passed), (r.audit_json, passed), (r.document_json, {"pages": [1, 2]}),
    ):
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(value))
    r.document_md.write_text("正文和图注")
    for source, copy in ((r.document_json, r.canonical_snapshot), (r.document_md, r.rendered_snapshot),
                         (r.audit_json, a.structure_audit)):
        copy.parent.mkdir(exist_ok=True)
        shutil.copyfile(source, copy)
    return a


def age(run, days=40):
    then = time.time() - days * 86400
    for path in [*run.rglob("*"), run]:
        if not path.is_symlink():
            os.utime(path, (then, then))


def scan(root, **options):
    from scripts.compact_service_artifacts import compact
    return compact(root, days=30, keep_latest=options.pop("keep_latest", 0), **options)


def test_default_dry_run_does_not_modify_any_file(tmp_path):
    r = fixture_run(tmp_path).result
    run = r.dir.parent
    age(run)
    before = {p: (p.stat().st_ino, p.stat().st_mtime_ns) for p in run.rglob("*")}
    report = scan(tmp_path)
    assert report["candidates"] == 3 and report["replaced"] == 0
    assert report["candidate_bytes"] == sum(p.stat().st_size for p in (r.document_json, r.document_md, r.audit_json))
    assert before == {p: (p.stat().st_ino, p.stat().st_mtime_ns) for p in run.rglob("*")}


@pytest.mark.parametrize("condition", [
    "young", "pinned", "full", "partial", "failed", "cancelled", "audit", "render", "external",
    "bad-manifest", "unpublished", "symlink-dir", "symlink-run", "contract", "active",
])
def test_reject_unsafe_or_unverified_runs(tmp_path, condition):
    a = fixture_run(tmp_path)
    r = a.result
    run = r.dir.parent
    manifest = json.loads(r.manifest_json.read_bytes())
    if condition == "full":
        manifest["output_mode"] = "full"
    if condition == "external":
        manifest["result"]["document"] = "../outside.json"
    if condition == "contract":
        manifest["execution_contract"] = {"status": "PARTIAL_SUCCESS"}
    if condition == "cancelled":
        manifest["status"] = "CANCELLED"
    r.manifest_json.write_text(json.dumps(manifest))
    if condition == "pinned":
        (run / ".keep").touch()
    if condition == "active":
        (run / ".lock").touch()
    if condition == "unpublished":
        r.manifest_json.unlink()
    if condition == "bad-manifest":
        r.manifest_json.write_text("[]")
    if condition in {"failed", "partial"}:
        data = json.loads(a.production_manifest.read_bytes())
        data["summary"]["pipeline_failure_count" if condition == "failed" else "terminal_preserve_count"] = 1
        a.production_manifest.write_text(json.dumps(data))
    if condition in {"audit", "render"}:
        (r.audit_json if condition == "audit" else a.render_manifest).write_text('{"status":"FAIL"}')
    if condition.startswith("symlink"):
        target = run if condition == "symlink-run" else r.dir
        target.rename(tmp_path / "outside")
        target.symlink_to(tmp_path / "outside", target_is_directory=True)
    if condition != "young":
        age(run)
    assert scan(tmp_path, apply=True)["candidates"] == 0


def test_changed_and_linked_files_are_never_replaced(tmp_path):
    a = fixture_run(tmp_path)
    r = a.result
    r.canonical_snapshot.write_text("x" * r.document_json.stat().st_size)
    r.rendered_snapshot.unlink()
    r.rendered_snapshot.symlink_to(r.document_md)
    a.structure_audit.unlink()
    os.link(r.audit_json, a.structure_audit)
    age(r.dir.parent)
    assert scan(tmp_path, apply=True)["candidates"] == 0


def test_keep_latest_and_atomic_private_copies(tmp_path, monkeypatch):
    from scripts import compact_service_artifacts as tool

    first = fixture_run(tmp_path).result
    second = fixture_run(tmp_path, 2).result
    age(first.dir.parent, 60)
    age(second.dir.parent, 45)
    original = second.canonical_snapshot.stat().st_ino
    monkeypatch.setattr(tool, "_clone", shutil.copyfile)
    report = scan(tmp_path, apply=True, keep_latest=1)
    assert report["replaced"] == report["candidates"] == 3
    assert second.canonical_snapshot.stat().st_ino == original
    before = first.document_json.read_bytes()
    assert before == first.canonical_snapshot.read_bytes()
    first.canonical_snapshot.write_text("changed")
    assert first.document_json.read_bytes() == before


def test_clone_failure_cannot_remove_evidence(tmp_path, monkeypatch):
    from scripts import compact_service_artifacts as tool

    r = fixture_run(tmp_path).result
    age(r.dir.parent)

    def broken(source, target):
        target.write_bytes(b"truncated")
        raise OSError("unsupported filesystem")

    monkeypatch.setattr(tool, "_clone", broken)
    original = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    report = scan(tmp_path, apply=True)
    assert report["errors"] > 0 and report["replaced"] == 0
    assert original == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


def test_new_pin_during_clone_aborts_publication(tmp_path, monkeypatch):
    from scripts import compact_service_artifacts as tool

    r = fixture_run(tmp_path).result
    age(r.dir.parent)
    before = r.canonical_snapshot.stat()

    def hold(source, target):
        shutil.copyfile(source, target)
        (r.dir.parent / ".keep").touch()

    monkeypatch.setattr(tool, "_clone", hold)
    report = scan(tmp_path, apply=True)
    assert report["errors"] == 1 and report["replaced"] == 0
    assert r.canonical_snapshot.stat().st_ino == before.st_ino
