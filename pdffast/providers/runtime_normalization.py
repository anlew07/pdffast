"""保留既有运行时结果标准化入口。"""

from .normalizers.runtime import (
    _runtime_manifest as _runtime_manifest,
    normalize_runtime_result as normalize_runtime_result,
)
