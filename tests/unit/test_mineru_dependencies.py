"""MinerU must reject missing runtime imports before READY or page inference."""
import builtins
import io
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from pdffast.providers.mineru import MinerUProvider, WORKER_CODE, WORKER_PROGRAM


def test_spawn_child_can_run_work_without_starting_mineru_protocol():
    # spawn re-imports the file-backed Worker's main module before running a render job.
    script = """
import __main__, multiprocessing, sys
from concurrent.futures import ProcessPoolExecutor
__main__.__file__ = sys.argv[1]
with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
    pool.submit(print, "child ready", flush=True).result(timeout=10)
"""
    child = subprocess.run(
        [sys.executable, "-I", "-B", "-S", "-c", script, str(WORKER_PROGRAM)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
    )
    assert child.returncode == 0, child.stderr
    assert child.stdout == "child ready\n"


@pytest.mark.parametrize('boundary', ['preflight', 'worker'])
@pytest.mark.parametrize('missing', ['torch', 'torchvision', 'mineru.backend.pipeline.pipeline_analyze'])
def test_missing_runtime_dependency_is_rejected_before_inference(monkeypatch, capsys, boundary, missing):
    original = builtins.__import__
    def controlled_import(name, *args, **kwargs):
        if name == missing:
            raise ModuleNotFoundError(f"No module named '{missing}'")
        if name in ('torch', 'torchvision'):
            return SimpleNamespace()
        if name == 'mineru.backend.pipeline.pipeline_analyze':
            return SimpleNamespace(doc_analyze_streaming=lambda: pytest.fail('inference must not run'))
        if name == 'mineru.cli.common':
            return SimpleNamespace(do_parse=lambda: pytest.fail('inference must not run'), read_fn=lambda: None)
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', controlled_import)
    monkeypatch.setattr('sys.stdin', io.StringIO(''))
    code = MinerUProvider.dependency_probe_code if boundary == 'preflight' else WORKER_CODE
    with pytest.raises(ModuleNotFoundError, match=missing):
        exec(compile(code, '<mineru dependency check>', 'exec'), {})
    output = capsys.readouterr().out
    if boundary == 'worker':
        response = json.loads(output)
        assert response['status'] == 'INIT_FAILED'
        assert missing in response['error']
