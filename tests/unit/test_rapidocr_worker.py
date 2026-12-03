"""验证 RapidOCR 默认使用隔离的常驻 Worker。"""

from pathlib import Path
import os
import sys
import time

import pytest

from pdffast.providers.base import ProviderTask
from pdffast.providers.rapidocr import RapidOCRProvider
from pdffast.providers.workers import WorkerShutdownError


@pytest.fixture(params=[False, True], ids=["direct", "grouped"])
def rapidocr_worker(tmp_path, monkeypatch, request):
    from pdffast.providers import rapidocr

    program = rapidocr.WORKER_PROGRAM
    fixture = tmp_path / "fake_rapidocr.py"
    fixture.write_text(
        f"""
import os, runpy, sys, time
from pathlib import Path
from types import SimpleNamespace

class RapidOCR:
    def __init__(self, *, config_path, params):
        assert sys.flags.isolated and sys.flags.dont_write_bytecode
        assert config_path is None
        assert params['Rec.lang_type'] == 'ch'
        assert params['Det.engine_type'] == 'onnx'
        assert params['Rec.engine_type'] == 'onnx'
        assert params['Cls.engine_type'] == 'onnx'

    def __call__(self, image, **options):
        assert options == {{'use_det': True}}
        Path(image + '.pid').write_text(str(os.getpid()))
        if Path(image).stem == 'crash':
            os._exit(86)
        if Path(image).stem == 'slow':
            time.sleep(30)
        os.write(1, b'fake native diagnostic' + b'x' * 400_000 + b'\\n')
        os.write(2, b'fake stderr tail\\n')
        return SimpleNamespace(
            txts=[' alpha ', ' ', 'beta'], scores=[0.9, 0.1, 0.8],
            boxes=[[[0, 0], [2, 0], [2, 1], [0, 1]], [], [[3, 1]]],
            elapse=0.5, elapse_list=[0.2, 0.1, 0.2],
        )

sys.modules['rapidocr'] = SimpleNamespace(
    RapidOCR=RapidOCR, EngineType=SimpleNamespace(ONNXRUNTIME='onnx'),
)
runpy.run_path({str(program)!r}, run_name='__main__')
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(RapidOCRProvider, "worker_program", fixture)
    return RapidOCRProvider(
        "rapidocr_fixture",
        {"locked_onnx": True, "locked_runtime": True, "params": {"Rec.lang_type": "ch"},
         "python_executable": "/must-use-core-python", "predict_options": {"use_det": True, "unknown": 12},
         "force_child_process_group": request.param},
        dependency_probe=lambda: (True, "fixture"),
    )


def _task(tmp_path: Path, name: str) -> ProviderTask:
    return ProviderTask(name, "REGION_MULTIMODAL_PARSE", tmp_path / f"{name}.png")


def test_rapidocr_default_worker_reuses_child_and_preserves_geometry(
    rapidocr_worker, tmp_path, caplog,
):
    import logging

    with caplog.at_level(logging.INFO):
        try:
            first = rapidocr_worker.execute(_task(tmp_path, "first"))
            second = rapidocr_worker.execute(_task(tmp_path, "second"))
        finally:
            rapidocr_worker.close()
    first_pid = int((tmp_path / "first.png.pid").read_text())
    assert first_pid != os.getpid()
    assert int((tmp_path / "second.png.pid").read_text()) == first_pid
    assert rapidocr_worker._worker.python_executable == Path(sys.executable).absolute()
    assert first.elapsed_seconds == 0.5
    assert first.payload == second.payload
    assert first.payload["text"] == "alpha\nbeta"
    assert first.payload["raw"]["txts"] == [" alpha ", " ", "beta"]
    items = first.payload["structure"]["spatial_text_items"]
    assert items == [
        {"item_id": "ocr_001", "text": "alpha", "confidence": 0.9,
         "polygon": [[0, 0], [2, 0], [2, 1], [0, 1]], "provider_order": 0},
        {"item_id": "ocr_002", "text": "beta", "confidence": 0.8,
         "polygon": [[3, 1]], "provider_order": 2},
    ]
    assert any("rapidocr_fixture" in record.message and "fake stderr tail" in record.message
               for record in caplog.records)
    with pytest.raises(ProcessLookupError):
        os.kill(first_pid, 0)


def test_rapidocr_worker_native_exit_leaves_core_alive(rapidocr_worker, tmp_path):
    with pytest.raises(WorkerShutdownError, match="returncode=86, provider=rapidocr_fixture"):
        rapidocr_worker.execute(_task(tmp_path, "crash"))
    pid = int((tmp_path / "crash.png.pid").read_text())
    rapidocr_worker.close()
    assert pid != os.getpid()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_rapidocr_expired_deadline_does_not_start_child(rapidocr_worker, tmp_path):
    task = ProviderTask(
        "expired", "REGION_MULTIMODAL_PARSE", tmp_path / "expired.png",
        deadline=time.monotonic() - 1,
    )
    with pytest.raises(TimeoutError, match="deadline expired"):
        rapidocr_worker.execute(task)
    assert rapidocr_worker._worker is None


def test_rapidocr_provider_deadline_reaps_inflight_worker(rapidocr_worker, tmp_path):
    rapidocr_worker.initialize()
    started = time.monotonic()
    rapidocr_worker.set_deadline(started + 0.6)
    try:
        with pytest.raises(TimeoutError, match="worker response timeout"):
            rapidocr_worker.execute(_task(tmp_path, "slow"))
        pid = int((tmp_path / "slow.png.pid").read_text())
        assert time.monotonic() - started < 4
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        rapidocr_worker.close()
