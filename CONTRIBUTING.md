# Contributing to LocalCPA

Thank you for helping build a 100% local, auditable, open-source accounting workbench!

## Core Engineering Rules

1. **Exact Math Only:** All monetary calculations must use `decimal.Decimal` (28-digit precision, `ROUND_HALF_UP`) or integer cents (`int`). Never use binary `float` for money accumulation or journal entry balancing.
2. **Zero Required Dependencies:** Core `localcpa` (`calc`, `ledger`, `rag`, `mcp_server`, `web`, `setup_wizard`, `cli`) must remain pure Python 3.10+ stdlib so any CPA can install and run offline with zero dependency hell. Heavy parsers (like `pymupdf` or `docling`) belong in optional extras (`[pdf]`, `[pdf-intake]`).
3. **100% Public-Domain Corpus Hygiene:** Never commit copyrighted FASB/AICPA/GASB text, paid CPA/CPE exam questions, or non-commercial (`CC BY-NC`) datasets. Only official US Government public-domain sources (`17 U.S.C. § 105`) and permissive (`Apache-2.0`/`MIT`/`CC0`/`CC BY 4.0`) data are permitted.
4. **NoCRUD Immutability:** Never bypass or drop the SQLite immutability triggers or SHA-256 hash chain on `journal_entries` / `journal_lines`.
5. **Test Every Standard & Edge Case:** Every new calculator or ledger feature must include unit tests covering both normal and adversarial/negative cases (e.g., unbalanced entries, reversed signs, phaseout floors).

## Running Tests Locally

Zero-install (no `pip` / `setuptools` required):

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

Or after an editable install:

```bash
pip install -e .
python3 -m unittest discover -s tests -v
```
