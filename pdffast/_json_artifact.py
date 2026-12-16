"""Hash the precise bytes handed to the canonical pipeline while writing them."""

import hashlib
import io
import json
from pathlib import Path
from typing import Any


class _DigestBuffer(io.BufferedWriter):
    def __init__(self, path: Path):
        super().__init__(io.FileIO(path, "w"))
        self.digest = hashlib.sha256()

    def write(self, data: bytes) -> int:
        size = super().write(data)
        self.digest.update(data)
        return size


def write_json_artifact(path: Path, value: Any, *, newline: bool = False) -> str:
    # TextIOWrapper batches the encoder's small chunks. Keep large native flows streaming.
    buffer = _DigestBuffer(path)
    with io.TextIOWrapper(buffer, encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        if newline:
            stream.write("\n")
    return buffer.digest.hexdigest()
