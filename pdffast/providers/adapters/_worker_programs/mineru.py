"""MinerU 的独立常驻 Worker 程序。"""

import contextlib
import importlib.metadata as md
import inspect
import json
import os
import runpy
import sys
import tempfile
import time
import traceback
from pathlib import Path


def package_version(name):
    try:
        return md.version(name)
    except Exception as e:
        return f"unavailable:{type(e).__name__}:{e}"


def scan_outputs(root, stem):
    """一次遍历选出 Markdown、引用文件和失败诊断所需的文件名。"""
    root = Path(root)
    suffix_order = ("_content_list_v2.json", "_content_list.json", "_middle.json")
    output_suffixes = (".md", *suffix_order)
    markdown_candidates = []
    ref_candidates = {suffix: None for suffix in suffix_order}
    files = []

    for directory, _dirnames, filenames in os.walk(root):
        directory_path = Path(directory)
        for name in filenames:
            if len(files) >= 80 and not name.endswith(output_suffixes):
                continue
            path = directory_path / name
            if len(files) < 80:
                files.append(str(path.relative_to(root)))
            if not name.endswith(output_suffixes) or not path.is_file():
                continue
            if name.endswith(".md"):
                markdown_candidates.append(path)
                continue
            for suffix in suffix_order:
                if name.endswith(suffix):
                    current = ref_candidates[suffix]
                    if current is None or path < current:
                        ref_candidates[suffix] = path
                    break

    exact = [path for path in markdown_candidates if path.name == f"{stem}.md"]
    pool = exact or markdown_candidates
    # 等长文件按路径排序，使正文选择不依赖文件系统遍历顺序。
    markdown_path = min(pool, key=lambda path: (-path.stat().st_size, path), default=None)

    refs = [str(markdown_path)] if markdown_path is not None else []
    for suffix in suffix_order:
        match = ref_candidates[suffix]
        if match is not None:
            refs.append(str(match))
    return markdown_path, refs, files


def parse_request(cmd, capture_supplemental):
    started = time.perf_counter()
    input_path = Path(str(cmd["input"]))
    raw_output_dir = Path(str(cmd["output_dir"]))
    output_root = raw_output_dir / "mineru_output"
    try:
        output_root.mkdir(parents=True)
    except FileExistsError:
        # 兼容独立调用时复用的输出目录，避免清除或误选前一次识别的文件。
        output_root = Path(tempfile.mkdtemp(prefix="mineru_output-", dir=raw_output_dir))

    backend = str(cmd.get("backend") or "pipeline")
    parse_method = str(cmd.get("parse_method") or "ocr")
    lang = str(cmd.get("lang") or "ch")
    formula_enable = bool(cmd.get("formula_enable", True))
    table_enable = bool(cmd.get("table_enable", True))
    stem = input_path.stem

    # MinerU、tqdm 和日志输出走标准错误，JSONL 响应使用独立的协议描述符。
    with contextlib.redirect_stdout(sys.stderr):
        from mineru.cli.common import do_parse, read_fn

        pdf_bytes = read_fn(input_path)
        kwargs = {
            "output_dir": str(output_root),
            "pdf_file_names": [stem],
            "pdf_bytes_list": [pdf_bytes],
            "p_lang_list": [lang],
            "backend": backend,
            "parse_method": parse_method,
            "formula_enable": formula_enable,
            "table_enable": table_enable,
            "f_draw_layout_bbox": False,
            "f_draw_span_bbox": False,
            "f_dump_md": True,
            "f_dump_middle_json": True,
            "f_dump_model_output": False,
            "f_dump_orig_pdf": False,
            "f_dump_content_list": True,
        }
        sig = inspect.signature(do_parse)
        accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if not accepts_varkw:
            kwargs = {k: v for k, v in kwargs.items() if k in sig.parameters}
        import mineru.cli.common as mineru_common
        with capture_supplemental(mineru_common, cmd.get("physical_page"), cmd.get("task_id")) as supplemental_evidence:
            do_parse(**kwargs)

    md_path, refs, files = scan_outputs(output_root, stem)
    if md_path is None:
        raise FileNotFoundError(
            "MinerU 未生成 Markdown；output files=" + json.dumps(files, ensure_ascii=False)
        )
    text = md_path.read_text(encoding="utf-8", errors="replace")
    return {
        "status": "SUCCESS",
        "markdown_path": str(md_path),
        "raw_refs": refs,
        "elapsed_seconds": time.perf_counter() - started,
        "backend": backend,
        "parse_method": parse_method,
        "lang": lang,
        "formula_enable": formula_enable,
        "table_enable": table_enable,
        "char_count": len(text),
        "supplemental_evidence": supplemental_evidence,
    }


def main():
    protocol_out = sys.stdout

    if "__file__" in globals():
        # 单独保留协议描述符，避免本地库写入 fd 1 时污染响应。
        _protocol_fd = os.dup(sys.stdout.fileno())
        protocol_out = os.fdopen(_protocol_fd, "w", buffering=1, encoding="utf-8")
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        sys.stdout = sys.stderr

    capture_supplemental = globals().get("capture_supplemental")
    if capture_supplemental is None:
        # 隔离解释器不搜索脚本目录。按受信任的同目录路径加载辅助逻辑。
        _program_directory = Path(__file__).resolve().parent
        runpy.run_path(str(_program_directory / "mineru_logging.py"))
        capture_supplemental = runpy.run_path(
            str(_program_directory / "mineru_capture.py")
        )["capture_supplemental"]

    def emit(payload):
        protocol_out.write(json.dumps(payload, ensure_ascii=False) + "\n")
        protocol_out.flush()

    try:
        with contextlib.redirect_stdout(sys.stderr):
            import torch
            import torchvision
            from mineru.cli.common import do_parse, read_fn
            from mineru.backend.pipeline.pipeline_analyze import doc_analyze_streaming
        emit({
            "status": "READY",
            "provider_kind": "mineru_worker",
            "package": "mineru",
            "package_version": package_version("mineru"),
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
                emit({"status": "BYE"})
                break
            if op != "parse":
                emit({"status": "BAD_COMMAND", "op": op})
                continue

            emit(parse_request(cmd, capture_supplemental))
        except Exception as e:
            emit({
                "status": "FAILED",
                "error": f"{type(e).__name__}: {e}",
                "traceback": traceback.format_exc(),
            })


# WORKER_CODE can also be executed in a fresh namespace without __name__.
if globals().get("__name__", "__main__") == "__main__":
    main()
