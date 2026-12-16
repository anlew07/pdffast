"""Immutable test data captured independently of the code under test."""

from hashlib import sha256
import json
from pathlib import Path

import pytest


@pytest.fixture(scope="session")
def migration_baseline() -> dict:
    path = Path(__file__).resolve().parents[1] / "fixtures/migration/baseline.json"
    data = path.read_bytes()
    assert sha256(data).hexdigest() == "bf1f78ab865d0bf467456c9b4fc6ef9a092db1745a89e9bc65b7a9fb494ce5c0"
    return json.loads(data)
