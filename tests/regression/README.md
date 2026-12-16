# Real-data regression tests

These tests exercise current V3 behavior against real PDFs or previously generated regression
artifacts. They are excluded from the default deterministic suite so a fresh checkout does not
silently depend on untracked data under `outputs/`.

For PDF-backed cases, set `PDFFAST_TEST_DATA_ROOT` to a directory containing
`benchmark/samples/real/case_001.pdf` through `case_004.pdf`. The first two also run the
[frozen migration checks](../migration/README.md) with real documents. Keep these files
local. Both Git and Docker exclude the repository's `benchmark/` directory.

For artifact-backed checks, set `PDFFAST_REGRESSION_ARTIFACTS_ROOT` to a directory containing
`final_structure_regression/case_002`, `case_003`, `case_004`;
`template_removal_review/case_003`, `case_004`; and/or
`mineru_case003_pages43_44_validation/run_3fe3efd98b/page_43` through `page_46`.

Run from the V3 root with local samples and outputs.

```bash
PDFFAST_TEST_DATA_ROOT="$PWD" \
PDFFAST_REGRESSION_ARTIFACTS_ROOT="$PWD/outputs" \
  .venv/bin/python -m pytest -q -m regression
```

Unset roots can cause skips. A missing or mismatched input under a configured root can fail
the run. Review skipped cases separately before reporting acceptance.
