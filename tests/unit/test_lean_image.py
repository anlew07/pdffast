"""Offline image preparation must keep the approved models and inputs intact."""

import hashlib
import json
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]


def test_separate_lean_build_keeps_full_default():
    docker = (ROOT / "Dockerfile").read_text()
    base, rest = docker.split("FROM base AS lean\n")
    lean, full = rest.split("FROM base AS full\n")
    assert "runtimes/mineru" in base and "pdffast.service" in base
    for name in ("runtime-main", "runtimes/marker", "runtimes/docling"):
        assert name not in base + lean and name in full
    assert "runtime-rapidocr" in lean and "indra-ocr==1.1.2" in lean
    assert "production.indra-triple.json" in lean
    assert "prepare_lean_runtime" in lean
    assert "runtimes/indra/" in (ROOT / ".dockerignore").read_text()
    assert "target: lean" in (ROOT / "compose.lean.yaml").read_text()


@pytest.mark.parametrize("corrupt", ["", "tools", "mineru", "indra", "revision"])
def test_prepare_lean_rebases_paths_and_verifies_inputs(tmp_path, monkeypatch, corrupt):
    from scripts.prepare_lean_runtime import prepare

    root = tmp_path / "app"
    home = tmp_path / "home"
    assets = tmp_path / "assets"
    monkeypatch.setenv("HOME", str(home))
    (root / "configs").mkdir(parents=True)
    assets.mkdir()
    config = json.loads((ROOT / "configs/providers.json").read_bytes())
    mineru = config["providers"]["mineru_local"]
    template = next(iter(mineru["required_artifact_trees"]))
    mineru["required_artifact_trees"] = {template: ["sample.bin"]}
    (root / "configs/providers.json").write_text(json.dumps(config))
    snapshot = Path(template.replace("${HOME}", str(home)))
    snapshot.mkdir(parents=True)
    (snapshot / "sample.bin").write_bytes(b"wrong" if corrupt == "mineru" else b"ok")
    digest = hashlib.sha256(b"ok").hexdigest()
    tools = json.dumps({"models-dir": {"pipeline": "/host/snapshots/" + snapshot.name}}).encode()
    (assets / "mineru.json").write_bytes(tools + (b" " if corrupt == "tools" else b""))
    (assets / "mineru_assets.json").write_text(json.dumps({
        "provider": "mineru_local", "revision": "0" * 40 if corrupt == "revision" else snapshot.name,
        "tools_config_sha256": hashlib.sha256(tools).hexdigest(),
        "files": {"sample.bin": {"sha256": digest}},
    }))
    model = root / config["providers"]["indra_local"]["model_dir"]
    model.mkdir(parents=True)
    (model / "det.onnx").write_bytes(b"wrong" if corrupt == "indra" else b"ok")
    (assets / "indra_install.json").write_text(json.dumps({
        "model_dir": "/host/indra", "model_revision_sha": "a" * 40,
        "file_sha256": {"det.onnx": digest}, "package_version": "1.1.2",
    }))
    before = {file: file.read_bytes() for file in assets.iterdir()}
    frozen = root / mineru["model_asset_manifest"]
    if corrupt:
        with pytest.raises(ValueError):
            prepare(root, assets)
        assert not frozen.exists()
    else:
        prepare(root, assets)
        prepare(root, assets)
        assert json.loads((home / "mineru.json").read_bytes())["models-dir"]["pipeline"] == str(snapshot)
        record = json.loads((model.parents[1] / "install_manifest.json").read_bytes())
        assert Path(record["model_dir"]) == model
        expected = json.loads(frozen.read_bytes())["files"]["sample.bin"]
        assert expected["sha256"] == digest and expected["stat"]["size"] == 2
    assert all(path.read_bytes() == value for path, value in before.items())


@pytest.mark.parametrize("ready", [True, False])
def test_lean_serves_only_after_successful_probe(monkeypatch, ready):
    from scripts import prepare_lean_runtime as lean

    calls = []
    root = Path("/app")
    profile = root / "configs/profiles/production.indra-triple.json"
    monkeypatch.setenv("HOME", "/root")
    monkeypatch.setenv("PDFFAST_PROJECT_ROOT", str(root))
    monkeypatch.setenv("PDFFAST_PROVIDER_PROFILE", str(profile))
    monkeypatch.setattr(lean, "prepare", lambda *args: calls.append("assets"))

    def check(*, project_root, provider_profile, probe):
        assert project_root == root and provider_profile == profile and probe is True
        calls.append("probe")
        return {"status": "PASS" if ready else "PREFLIGHT_FAILED"}

    monkeypatch.setattr(lean, "preflight_production_profile", check)
    monkeypatch.setattr(lean.os, "execv", lambda path, argv: calls.append(argv[1:]))
    if ready:
        lean.main()
        assert calls == ["assets", "probe", ["-m", "pdffast.service"]]
    else:
        with pytest.raises(SystemExit, match="PREFLIGHT_FAILED"):
            lean.main()
        assert calls == ["assets", "probe"]
