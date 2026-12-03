"""Marker 的独立常驻 Worker 程序。"""

import contextlib
import importlib.metadata as md
import json
import os
import sys
import time
import traceback
from pathlib import Path

# 保留独立的协议描述符，避免 Marker、Surya 和 llama.cpp 日志混入 JSONL。
_protocol_fd = os.dup(sys.stdout.fileno())
protocol_out = os.fdopen(_protocol_fd, "w", buffering=1, encoding="utf-8", closefd=True)
try:
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
except Exception:
    pass
sys.stdout = sys.stderr

_models = None
_converter = None
_converter_signature = None


def emit(payload):
    protocol_out.write(json.dumps(payload, ensure_ascii=False) + "\n")
    protocol_out.flush()


def package_version(name):
    try:
        return md.version(name)
    except Exception as e:
        return f"unavailable:{type(e).__name__}:{e}"


def shutdown_marker_models():
    global _models, _converter, _converter_signature
    if _models is not None:
        try:
            with contextlib.redirect_stdout(sys.stderr):
                from marker.models import shutdown_models
                shutdown_models(_models)
        except Exception:
            traceback.print_exc(file=sys.stderr)
    _models = None
    _converter = None
    _converter_signature = None


def ensure_converter(config):
    global _models, _converter, _converter_signature
    signature = json.dumps(config, ensure_ascii=False, sort_keys=True)
    if _converter is not None and _converter_signature == signature:
        return _converter, False

    if _converter is not None or _models is not None:
        shutdown_marker_models()

    with contextlib.redirect_stdout(sys.stderr):
        from marker.converters.pdf import PdfConverter
        from marker.models import create_model_dict
        from marker.config.parser import ConfigParser

        config_parser = ConfigParser(config)
        models = create_model_dict()
        converter = PdfConverter(
            config=config_parser.generate_config_dict(),
            artifact_dict=models,
            processor_list=config_parser.get_processors(),
            renderer=config_parser.get_renderer(),
            llm_service=None,
        )

    _models = models
    _converter = converter
    _converter_signature = signature
    return _converter, True


try:
    emit({
        "status": "READY",
        "provider_kind": "marker_worker",
        "package": "marker-pdf",
        "package_version": package_version("marker-pdf"),
        "sys_executable": sys.executable,
        "sys_prefix": sys.prefix,
    })
except Exception as e:
    emit({
        "status": "INIT_FAILED",
        "error": f"{type(e).__name__}: {e}",
        "traceback": traceback.format_exc(),
    })
    raise

for raw_line in sys.stdin:
    raw_line = raw_line.strip()
    if not raw_line:
        continue
    try:
        cmd = json.loads(raw_line)
        op = str(cmd.get("op") or "")
        if op == "ping":
            emit({
                "status": "PONG",
                "nonce": cmd.get("nonce"),
                "sys_executable": sys.executable,
                "sys_prefix": sys.prefix,
            })
            continue
        if op == "close":
            shutdown_marker_models()
            emit({"status": "BYE"})
            break
        if op != "parse":
            emit({"status": "BAD_COMMAND", "op": op})
            continue

        started = time.perf_counter()
        input_path = Path(str(cmd["input"]))
        raw_output_dir = Path(str(cmd["output_dir"]))
        raw_output_dir.mkdir(parents=True, exist_ok=True)

        mode = str(cmd.get("mode") or "fast")
        output_format = str(cmd.get("output_format") or "markdown")
        force_ocr = bool(cmd.get("force_ocr", True))
        disable_image_extraction = bool(cmd.get("disable_image_extraction", False))
        paginate_output = bool(cmd.get("paginate_output", False))
        use_llm = bool(cmd.get("use_llm", False))
        if use_llm:
            raise ValueError("Marker benchmark worker 当前禁止 use_llm=true；先比较本地开源解析能力")

        config = {
            "mode": mode,
            "output_format": output_format,
            "force_ocr": force_ocr,
            "disable_image_extraction": disable_image_extraction,
            "paginate_output": paginate_output,
            "use_llm": False,
            "disable_tqdm": True,
            "pdftext_workers": 1,
        }

        init_started = time.perf_counter()
        converter, created_now = ensure_converter(config)
        converter_init_seconds = time.perf_counter() - init_started if created_now else 0.0

        with contextlib.redirect_stdout(sys.stderr):
            rendered = converter(str(input_path))

        if output_format == "markdown":
            text = str(getattr(rendered, "markdown", "") or "")
            result_path = raw_output_dir / "result.md"
            result_path.write_text(text, encoding="utf-8")
        else:
            dump = rendered.model_dump() if hasattr(rendered, "model_dump") else rendered
            result_path = raw_output_dir / "result.json"
            result_path.write_text(json.dumps(dump, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
            text = json.dumps(dump, ensure_ascii=False, default=str)

        metadata = getattr(rendered, "metadata", None)
        metadata_path = raw_output_dir / "metadata.json"
        metadata_path.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )

        emit({
            "status": "SUCCESS",
            "result_path": str(result_path),
            "raw_refs": [str(result_path), str(metadata_path)],
            "elapsed_seconds": time.perf_counter() - started,
            "converter_init_seconds": converter_init_seconds,
            "converter_created_now": created_now,
            "mode": mode,
            "output_format": output_format,
            "force_ocr": force_ocr,
            "disable_image_extraction": disable_image_extraction,
            "char_count": len(text),
        })
    except Exception as e:
        emit({
            "status": "FAILED",
            "error": f"{type(e).__name__}: {e}",
            "traceback": traceback.format_exc(),
        })
