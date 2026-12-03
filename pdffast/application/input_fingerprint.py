"""供各 PDFFast 解析入口共享的输入文件指纹元数据。

解析前读取源文件，记录当时观察到的文件状态。
"""

from __future__ import annotations

import hashlib
from pathlib import Path


def fingerprint_input(pdf: Path) -> dict:
    """记录解析前观察到的字节数，原始 PDF 无需另存。

    直接调用时必须在解析期间保持源文件不变。
    若文件被并发修改，此摘要无法提供快照保证。
    """
    metadata = {
        "algorithm": "sha256", "sha256": None, "byte_size": None,
        "filename": pdf.name, "status": "FAILED",
    }
    try:
        digest = hashlib.sha256()
        byte_size = 0
        with pdf.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
                byte_size += len(chunk)
        metadata.update(sha256=digest.hexdigest(), byte_size=byte_size, status="COMPLETE")
    except OSError as exc:
        # 沿用解析器的错误处理语义。未知大小须显式保留为未知。
        metadata["error"] = f"{type(exc).__name__}: {exc}"
    return metadata

