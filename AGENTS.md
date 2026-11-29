# AGENTS.md — LocalCPA Engineering & Product Guide

This file captures the strategic positioning, architectural invariants, and competitive guardrails for agents working in this repository.

## 1. Strategic Positioning (What to Build vs. What Not to Build)

- **Core Wedge (`v0.3` → `v0.5`):** LocalCPA is the **open-source, `IRC § 7216`-safe write-up, audit, and tax-planning workbench for Small Business CPAs** (and the only open-source deterministic toolset for GASB governmental fund accounting & `2 CFR Part 200` Single Audits). See `docs/smb-product-architecture-design.md` and `docs/competitive-eval.md`.
- **DO build & sharpen:**
  - Upstream write-up loop: messy client bank/card statements → exact `opening + Σ = closing` tie-outs → transfer/draw/`1099-K`/`1099-NEC`/split-payee guardrails → payee-grouped review UX → reconciled double-entry books → Schedule C Lead Sheet, `1099-NEC` prep worksheet, `1040-ES` safe-harbor planning worksheet, and immutable year-end CPA workpaper packets.
  - Deterministic GAAP, GASB, Single Audit, and AU-C 240/500/530 audit tooling.
  - Machine-verifiable statutory citations and derivation/audit hashes on workpaper outputs.
  - Strict missing-input refusal (`NEEDS_FACTS`-style) when ambiguous tax/accounting facts cross statutory thresholds (e.g., never silently assume `is_sstb=False` above the § 199A threshold or mortgage debt `<= $750k`).
- **DO NOT drift into full Form 1040 / state tax return filing:**
  - Dedicated open-source engines (`@invaro/opentax`, `filedcom/opentax`) already maintain 200–770+ Form 1040 nodes, 25+ state returns, and IRS MeF XML under BSL 1.1 / AGPL-3.0.
  - LocalCPA is **complementary** to tax-filing software (Drake, Lacerte, ProConnect, UltraTax, or open tax engines). Keep tax calculators focused on verified federal planning math and always state explicit scope boundaries (e.g., IRS Tax Table `$50` midpoints `<$100k` TI, whole-dollar SE rounding, TY2026 IRC § 68 omission).

## 2. Non-Negotiable Architectural Invariants

1. **Zero third-party core dependencies:** Core library, CLI, MCP server, ledger, RAG, and web UI must remain pure Python stdlib (`pyproject.toml`). Optional extras (e.g., PDF parsing) must stay strictly optional.
2. **Apache-2.0 & zero cloud egress (`IRC § 7216`):** Never add default telemetry, external CDNs, or non-loopback LLM API calls. Preserve loopback DNS validation, proxy bypass, redirect blocking, CSRF token checks, and `0600` path-confined SQLite storage.
3. **Exact math only:** Use `Decimal` or integer cents / basis points (`10000 = 100%`). Never use floating-point arithmetic for monetary totals, tie-outs, or tax brackets.
4. **Ledger Schema v2 compatibility:** Preserve `SCHEMA_VERSION = "2"` hash-chain compatibility (`verify_chain`) and append-only triggers. New SMB workflow state belongs in sidecar tables inside the per-client `books.sqlite` (and never name a sidecar table `documents` due to RAG DB detection in `open_ledger()`).
5. **Preserve within-statement repeat vs. cross-batch duplicate separation:** Both `src/local_cpa/intake.py` (`audit_bank_csv`) and `src/local_cpa/smb_intake.py` (`import_bank_csv`) separate legitimate same-day repeat charges (`duplicate_ordinal` / `within_batch_repeat`, non-blocking) from cross-batch duplicates (`cross_batch_duplicate`, excluded) so `opening + Σ == closing` `$0.00` tie-outs never deadlock draft posting.
6. **Small-model (`4B–8B`) ergonomics:** Keep `SMB_ASK_TOOLS` (`src/local_cpa/smb_chat_tools.py`) compact (`<= 8` read-only tools, `<900` schema tokens, `slug`/`db_path` bound server-side) and preserve Ollama native `/api/chat` (`think: false`, `"reason"` ordered before `"choice"` in `classifier.py`) so 16 GB laptops run accurately in seconds.

## 3. Verification

Run the full test suite before finishing any code change:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```
