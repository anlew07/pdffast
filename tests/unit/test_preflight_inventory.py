"""Preflight must inventory each distribution once, including isolated interpreters."""

import json
from importlib import metadata

import pytest

from pdffast.application import production_preflight


@pytest.mark.parametrize("isolated", [False, True])
def test_distribution_metadata_read_once_per_probe(monkeypatch, capsys, isolated):
    reads = []

    class Distribution:
        def __init__(self, name):
            self.name = name

        @property
        def metadata(self):
            reads.append(self.name)
            return {"Name": self.name, "Version": "1.0+local"}

        @property
        def version(self):
            return self.metadata["Version"]

    names = ["Z_test", "", "A-test"]
    monkeypatch.setattr(metadata, "distributions", lambda: map(Distribution, names))
    for _ in range(2):
        if isolated:
            exec(production_preflight.ENV_PROBE, {})
            _, entries = json.loads(capsys.readouterr().out)
            assert entries == sorted(entries)
            packages = dict(entries)
        else:
            _, packages = production_preflight._packages(None, environment={})
        assert packages == {"z_test": "1.0+local", "a-test": "1.0+local"}
    assert reads == names * 2
