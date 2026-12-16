"""Check the provenance and coverage of the small in-repo migration fixtures."""

from hashlib import sha256
from pathlib import Path

import pytest


pytestmark = pytest.mark.migration


def test_baseline_matches_the_audited_source_manifest(migration_baseline):
    manifest = Path(__file__).resolve().parents[1] / "contracts/reference_source_manifest.json"
    assert sha256(manifest.read_bytes()).hexdigest() == migration_baseline["source_manifest_sha256"]


def test_every_native_sample_has_all_four_accounting_checks(migration_baseline):
    samples = migration_baseline["native"]
    assert set(samples) == {"synthetic.pdf", "case_001.pdf", "case_002.pdf"}
    for sample in samples.values():
        assert set(sample["word_counts"]) == {
            "valid_raw_word_count", "accounted_word_count",
            "accounted_table_word_count", "unaccounted_native_word_count",
        }
