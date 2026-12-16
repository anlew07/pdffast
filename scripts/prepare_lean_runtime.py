"""Prepare container-local manifests from read-only, already approved model assets."""

import hashlib
import json
import os
import sys
from pathlib import Path

from pdffast.application.production_preflight import preflight_production_profile
from scripts import freeze_production_assets as freeze


def prepare(root: Path, assets: Path) -> None:
    config = json.loads((root / "configs/providers.json").read_bytes())
    indra = config["providers"]["indra_local"]
    mineru = config["providers"]["mineru_local"]
    install = json.loads((assets / "indra_install.json").read_bytes())
    frozen = json.loads((assets / "mineru_assets.json").read_bytes())
    raw_tools = (assets / "mineru.json").read_bytes()
    if frozen["provider"] != "mineru_local" or hashlib.sha256(raw_tools).hexdigest() != frozen["tools_config_sha256"]:
        raise ValueError("MinerU configuration differs from the approved manifest")

    # Rebase only machine-specific absolute paths. Never trust a new revision on startup.
    tools = json.loads(raw_tools)
    previous = Path(tools["models-dir"]["pipeline"])
    (snapshot,) = mineru["required_artifact_trees"]
    model_root = freeze.resolve(root, snapshot)
    if previous.parent.name != "snapshots" or previous.name != frozen["revision"] or previous.name != model_root.name:
        raise ValueError("MinerU revision mismatch")
    tools["models-dir"]["pipeline"] = str(model_root)
    model_dir = freeze.resolve(root, indra["model_dir"])
    install["model_dir"] = str(model_dir)
    freeze.write_manifest(model_dir.parents[1] / "install_manifest.json", install)
    freeze.write_manifest(freeze.resolve(root, mineru["env"]["MINERU_TOOLS_CONFIG_JSON"]), tools)

    indra_assets = freeze.prepare_indra(root, config)
    mineru_assets = freeze.prepare_mineru(root, config)
    actual = mineru_assets[1]["files"]
    expected = frozen["files"]
    if actual.keys() != expected.keys() or any(
        value["sha256"] != expected[name]["sha256"] for name, value in actual.items()
    ):
        raise ValueError("MinerU model bytes differ from the approved manifest")
    freeze.publish_manifests((indra_assets, mineru_assets))


def main() -> None:
    root = Path("/app")
    profile = root / "configs/profiles/production.indra-triple.json"
    if (
        Path(os.environ["PDFFAST_PROVIDER_PROFILE"]) != profile or Path.home() != Path("/root")
        or Path(os.environ["PDFFAST_PROJECT_ROOT"]) != root
    ):
        raise SystemExit("Unexpected lean container configuration")
    prepare(root, Path("/opt/pdffast-assets"))
    report = preflight_production_profile(project_root=root, provider_profile=profile, probe=True)
    if report["status"] != "PASS":
        failed = {
            name: data["status"] for name, data in report.get("provider_runtime", {}).items()
            if data.get("status") != "READY"
        }
        raise SystemExit(f"Lean runtime preflight failed: {report['status']} {failed}")
    os.execv(sys.executable, [sys.executable, "-m", "pdffast.service"])


if __name__ == "__main__":
    main()
