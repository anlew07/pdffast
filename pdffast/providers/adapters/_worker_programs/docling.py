"""Docling 的独立常驻 Worker 程序。"""

import json
import os
import sys
import time
import traceback
from pathlib import Path

protocol_out = sys.stdout

if "__file__" in globals():
    # 单独保留协议描述符，避免本地库写入 fd 1 时污染响应。
    _protocol_fd = os.dup(sys.stdout.fileno())
    protocol_out = os.fdopen(_protocol_fd, "w", buffering=1, encoding="utf-8")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    sys.stdout = sys.stderr


def emit(payload):
    print(json.dumps(payload), file=protocol_out, flush=True)


try:
    from docling.document_converter import DocumentConverter
    converter = DocumentConverter()
    emit({"status": "READY", "sys_executable": sys.executable})
except Exception as exc:
    emit({"status": "INIT_FAILED", "error": f"{type(exc).__name__}: {exc}"})
    raise
for line in sys.stdin:
    command = json.loads(line)
    if command.get("op") == "close":
        emit({"status": "BYE"})
        break
    started = time.perf_counter()
    try:
        output = Path(command["output_dir"])
        output.mkdir(parents=True, exist_ok=True)
        converted = converter.convert(command["input"])
        markdown = converted.document.export_to_markdown()
        path = output / "result.md"
        path.write_text(markdown or "", encoding="utf-8")
        emit({
            "status": "SUCCESS", "markdown_path": str(path), "raw_refs": [str(path)],
            "elapsed_seconds": time.perf_counter() - started,
        })
    except Exception as exc:
        emit({
            "status": "FAILED", "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(),
        })
