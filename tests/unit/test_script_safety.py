"""核对安装切换、冻结校验和验收时限。"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import _install_indra_models as installer
from scripts import freeze_production_assets as freeze
from scripts._acceptance_child import run_acceptance_child


@pytest.mark.parametrize("complete", [False, True])
def test_indra_download_uses_new_directory_and_only_publishes_complete_version(tmp_path, monkeypatch, complete):
    runtime = tmp_path / "runtime"
    active = runtime / "models" / "indra-ocr"
    active.mkdir(parents=True)
    for name in (*installer.REQUIRED_MODEL_FILES, "obsolete.onnx"):
        (active / name).write_bytes(b"old")
    (runtime / "install_manifest.json").write_text("{}")
    (runtime / "requirements.lock").write_text("old requirements")

    def download(revision, target):
        assert revision == "a" * 40 and target != active
        assert not tuple(target.iterdir())
        for name in installer.REQUIRED_MODEL_FILES if complete else ("det.onnx",):
            (target / name).write_bytes(b"new")

    monkeypatch.setattr(installer, "_download", download)
    monkeypatch.setattr(installer, "_requirements_lock", lambda: "new requirements")
    monkeypatch.setattr(installer, "version", lambda name: "1.1.2")
    if not complete:
        with pytest.raises(ValueError, match="模型文件缺失"):
            installer.install_model(runtime, "a" * 40)
        assert (active / "obsolete.onnx").is_file()
        assert (active / "det.onnx").read_bytes() == b"old"
        assert (runtime / "install_manifest.json").read_text() == "{}"
        assert (runtime / "requirements.lock").read_text() == "old requirements"
        return

    record = installer.install_model(runtime, "a" * 40)
    assert set(path.name for path in active.iterdir()) == set(installer.REQUIRED_MODEL_FILES)
    assert set(record["file_sha256"]) == set(installer.REQUIRED_MODEL_FILES)
    assert json.loads((runtime / "install_manifest.json").read_text()) == record


def test_model_install_rejects_a_moving_revision(tmp_path, monkeypatch):
    monkeypatch.setattr(installer, "_download", lambda *_: pytest.fail("不应下载浮动版本"))
    with pytest.raises(ValueError, match="40 位"):
        installer.install_model(tmp_path / "runtime", "main")


def test_freeze_validates_both_providers_before_writing(tmp_path, monkeypatch):
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs/providers.json").write_text("{}")
    output = tmp_path / "indra.json"
    output.write_text("old")
    monkeypatch.setattr(sys, "argv", ["freeze", "--root", str(tmp_path)])
    monkeypatch.setattr(freeze, "prepare_indra", lambda *args: (output, {"revision": "new"}))

    def missing(*args):
        raise FileNotFoundError("fixture MinerU asset")

    monkeypatch.setattr(freeze, "prepare_mineru", missing)
    with pytest.raises(FileNotFoundError):
        freeze.main()
    assert output.read_text() == "old"


def test_acceptance_timeout_reaps_subprocess_and_keeps_log(tmp_path):
    log = tmp_path / "child.log"
    command = [
        sys.executable, "-B", "-c",
        "import os,time; print(os.getpid(), flush=True); time.sleep(10)",
    ]
    with log.open("w") as stream, pytest.raises(subprocess.TimeoutExpired):
        run_acceptance_child(command, timeout=0.5, cwd=tmp_path, stdout=stream, stderr=subprocess.STDOUT)
    pid = int(log.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_governance_timeout_keeps_raw_logs_but_only_prints_status(tmp_path, monkeypatch, capsys):
    from scripts import verify_production_governance as governance

    monkeypatch.setattr(
        governance, "preflight_production_profile",
        lambda **kwargs: {"status": "PASS", "allowed_providers": ["fake"], "effective_config_fingerprint": "fixture"},
    )

    def timeout(command, *, timeout, cwd, stdout, stderr):
        stderr.write("fixture diagnostic\n")
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(governance, "run_acceptance_child", timeout)
    monkeypatch.setattr(sys, "argv", [
        "governance", "--project-root", str(tmp_path), "--provider-profile", "profile.json",
        "--output-root", str(tmp_path), "--provider", "fake", "--run-id", "fixture", "--timeout-seconds", "1",
    ])
    assert governance.main() == 1
    result = json.loads(capsys.readouterr().out)
    assert result["acceptance"] == "FAIL"
    assert result["timed_out"] is True and result["returncode"] == 124
    assert "fixture diagnostic" in (tmp_path / result["logs"]["stderr"]).read_text()


def test_failed_second_publish_restores_both_old_manifests(tmp_path, monkeypatch):
    first, second = tmp_path / "indra.json", tmp_path / "mineru.json"
    first.write_bytes(b"original indra")
    second.write_bytes(b"original mineru")
    replace = os.replace

    def fail_mineru(source, target):
        if Path(target) == second and Path(source).name == "next.json":
            raise PermissionError("fixture MinerU output")
        replace(source, target)

    monkeypatch.setattr(freeze.os, "replace", fail_mineru)
    with pytest.raises(PermissionError):
        freeze.publish_manifests(((first, {"revision": "new-a"}), (second, {"revision": "new-b"})))
    assert first.read_bytes() == b"original indra"
    assert second.read_bytes() == b"original mineru"
