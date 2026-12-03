"""RapidOCR 子进程程序和可复用的结果转换。"""

from __future__ import annotations

import importlib
import json
import os
import statistics
import sys
from typing import Any


def create_engine(config: dict[str, Any]) -> Any:
    """加载指定模型和参数，生产锁定配置统一使用 ONNX Runtime。"""
    module = importlib.import_module("rapidocr")
    params = config.get("params") or {}
    if not isinstance(params, dict):
        raise ValueError("RapidOCR params must be an object")
    if config.get("locked_onnx") is True:
        params = {
            **params,
            **{f"{channel}.engine_type": module.EngineType.ONNXRUNTIME for channel in ("Det", "Cls", "Rec")},
        }
    config_path = config.get("config_path")
    return module.RapidOCR(
        config_path=str(config_path) if config_path else None,
        params=params or None,
    )


def recognize(engine: Any, input_image: str, call_options: dict[str, Any]) -> dict[str, Any]:
    """将模型结果转换为保留文本、置信度和行几何的 JSON 对象。"""
    result = engine(input_image, **call_options)
    texts = [str(value) for value in (getattr(result, "txts", None) or [])]
    scores = [float(value) for value in (getattr(result, "scores", None) or [])]
    raw_boxes = getattr(result, "boxes", None)
    boxes = raw_boxes.tolist() if hasattr(raw_boxes, "tolist") else raw_boxes
    boxes = boxes if isinstance(boxes, list) else []
    spatial_items: list[dict[str, Any]] = []
    for index, value in enumerate(texts):
        text = value.strip()
        if not text:
            continue
        polygon = boxes[index] if index < len(boxes) else []
        polygon = polygon if isinstance(polygon, list) else []
        spatial_items.append(
            {
                "item_id": f"ocr_{len(spatial_items) + 1:03d}",
                "text": text,
                "confidence": scores[index] if index < len(scores) else None,
                "polygon": polygon,
                "provider_order": index,
            }
        )
    text = "\n".join(value.strip() for value in texts if value.strip())
    warnings = () if text else ("EMPTY_TEXT",)
    payload = {
        "text": text,
        "confidence": statistics.mean(scores) if scores else None,
        "warnings": list(warnings),
        "structure": {
            "ocr_line_count": len(texts),
            "box_count": len(boxes),
            "spatial_text_items": spatial_items,
            "spatial_text_semantics": "OCR_GEOMETRY_ONLY_NO_READING_ORDER_NO_RELATIONS",
            "provider_elapse_seconds": getattr(result, "elapse", None),
            "provider_stage_elapse_seconds": getattr(result, "elapse_list", None),
        },
        "raw": {
            "txts": texts,
            "scores": scores,
            "boxes": boxes,
            "elapse": getattr(result, "elapse", None),
            "elapse_list": getattr(result, "elapse_list", None),
        },
    }
    return payload


def main() -> None:
    """启动后逐条处理初始化、识别和关闭命令。"""
    # 保留协议描述符，并将 Python 与本地库的常规输出送到标准错误。
    stdout = sys.stdout.fileno()
    protocol = os.fdopen(os.dup(stdout), "w", encoding="utf-8", buffering=1)
    os.dup2(sys.stderr.fileno(), stdout)
    sys.stdout = sys.stderr

    def send(payload: dict[str, Any]) -> None:
        protocol.write(json.dumps(payload, ensure_ascii=False) + "\n")
        protocol.flush()

    try:
        module = importlib.import_module("rapidocr")
        getattr(module, "RapidOCR")
    except Exception as exc:
        send({"status": "INIT_FAILED", "error": f"{type(exc).__name__}: {exc}"})
        return
    send({"status": "READY"})
    engine = None
    for raw_line in sys.stdin:
        try:
            command = json.loads(raw_line)
            match command.get("op"):
                case "initialize":
                    engine = create_engine(command["config"])
                    send({"status": "SUCCESS"})
                case "parse":
                    if engine is None:
                        raise RuntimeError("RapidOCR engine has not been initialized")
                    payload = recognize(engine, command["input"], command["call_options"])
                    send({"status": "SUCCESS", "payload": payload})
                case "close":
                    engine = None
                    send({"status": "BYE"})
                    return
                case operation:
                    send({"status": "BAD_COMMAND", "op": operation})
        except Exception as exc:
            send({"status": "FAILED", "error": f"{type(exc).__name__}: {exc}"})


if __name__ == "__main__":
    main()
