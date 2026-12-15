# V2 → V3 migration tests

These opt-in tests compare V3 with a separate, read-only V2 checkout. The default test suite
and production runs require no V2 files or environments.

Run the migration checks with the V2 checkout and a development sample.

```bash
PDFFAST_REFERENCE_ROOT=/path/to/read-only-v2 \
PDFFAST_SAMPLE_PDF=/path/to/case_002.pdf \
  uv run pytest -q -rP -m migration
```

For the two native section cases, `-rP` shows which V2 reference supplied the ordered text
records and the four word counts.

| Label | Reference |
| --- | --- |
| `stored` | Files under `outputs/pipeline_runs/<case>_final_bench_v1` in the V2 checkout. This label alone does not verify their history. |
| `stored-rebuild` | Stored files whose root has a `rebuild_manifest.json` declaring `rebuild: true`. |
| `v2-replay` | The entire run directory was absent. The test verified V2 against [the frozen source manifest](../contracts/reference_source_manifest.json) and ran stages 1–7 on the same PDF using V2's `.venv/bin/python`. |

Replays use a temporary directory that is removed on success or failure. They require no OCR
models. A partial or corrupt run, a source manifest mismatch, or a failed V2 stage fails the
check. A replay verifies agreement with the frozen source. It cannot recover lost archives.

Do not point this variable at the active V3 checkout. Do not use a migration test's historical PASS
as evidence for the current V3 commit.
