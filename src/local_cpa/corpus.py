"""
LocalCPA Public-Domain Standards Corpus Fetcher (17 U.S.C. § 105).
Downloads ONLY official public-domain US federal government publications:
  - OMB Uniform Guidance 2 CFR Part 200 (Subparts E & F, live dated eCFR API)
  - SEC Staff Accounting Bulletins (SAB Codification & Topic 13)
  - IRS Publications & Instructions (Pub 17, 334, 463, 501, 505, 526, 527, 590-A,
    590-B, 946, 970; Schedule C Instructions; Forms 1099-MISC/NEC Instructions).
    Note: IRS Publication 535 (Business Expenses) was retired by the IRS and
    superseded by the Schedule C Instructions and Publication 463.
Zero copyrighted third-party standards or exam-prep content.
"""
from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import get_data_dir, get_default_rag_db_path
from .rag import ingest_path

UA = "LocalCPA/0.1 (local-rag; public-domain-fetcher)"
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_FETCH_BYTES = 50 * 1024 * 1024  # 50 MiB

STATIC_PUBLIC_DOCS: List[Tuple[str, str, str]] = [
    ("tax", "irs_pub17_individual_tax.pdf", "https://www.irs.gov/pub/irs-pdf/p17.pdf"),
    ("tax", "irs_pub334_small_business.pdf", "https://www.irs.gov/pub/irs-pdf/p334.pdf"),
    ("tax", "irs_inst_schedule_c.pdf", "https://www.irs.gov/pub/irs-pdf/i1040sc.pdf"),
    ("tax", "irs_inst_1099_misc_nec.pdf", "https://www.irs.gov/pub/irs-pdf/i1099mec.pdf"),
    ("tax", "irs_pub463_travel_car_gift.pdf", "https://www.irs.gov/pub/irs-pdf/p463.pdf"),
    ("tax", "irs_pub501_dependents_std_ded.pdf", "https://www.irs.gov/pub/irs-pdf/p501.pdf"),
    ("tax", "irs_pub505_withholding_est_tax.pdf", "https://www.irs.gov/pub/irs-pdf/p505.pdf"),
    ("tax", "irs_pub526_charitable_contrib.pdf", "https://www.irs.gov/pub/irs-pdf/p526.pdf"),
    ("tax", "irs_pub527_residential_rental.pdf", "https://www.irs.gov/pub/irs-pdf/p527.pdf"),
    ("tax", "irs_pub590a_ira_contributions.pdf", "https://www.irs.gov/pub/irs-pdf/p590a.pdf"),
    ("tax", "irs_pub590b_ira_distributions.pdf", "https://www.irs.gov/pub/irs-pdf/p590b.pdf"),
    ("tax", "irs_pub946_depreciation_macrs.pdf", "https://www.irs.gov/pub/irs-pdf/p946.pdf"),
    ("tax", "irs_pub970_education_tax.pdf", "https://www.irs.gov/pub/irs-pdf/p970.pdf"),
    ("fasb", "sec_sab_codification.html", "https://www.sec.gov/interps/account/sabcodet1.htm"),
    ("fasb", "sec_sab_topic13_rev_rec.html", "https://www.sec.gov/interps/account/sabcodet13.htm"),
]


def _sanitize_ecfr_date(raw: Optional[str]) -> str:
    """Validate an eCFR up_to_date_as_of date strictly against YYYY-MM-DD (fallback 'unknown')."""
    if isinstance(raw, str):
        cleaned = raw.strip()
        if _ISO_DATE_RE.fullmatch(cleaned):
            return cleaned
    return "unknown"


def _validate_gov_https_url(url: str) -> str:
    """Enforce strictly `https://` scheme and `.gov` hostname allowlist (no credentials)."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Corpus fetcher requires a non-empty HTTPS .gov URL.")
    cleaned = url.strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"Corpus fetcher blocked non-HTTPS scheme: {parsed.scheme!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Corpus fetcher blocked URL containing embedded credentials.")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or not host.endswith(".gov") or len(host) <= 4:
        raise ValueError(f"Corpus fetcher blocked non-.gov host: {host!r}")
    return cleaned


class _GovOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow HTTP redirects ONLY to validated `https://*.gov` destinations."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _validate_gov_https_url(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _build_gov_https_opener() -> urllib.request.OpenerDirector:
    """
    Build an OpenerDirector with ONLY HTTPS + ProxyHandler({}) + _GovOnlyRedirectHandler.
    Explicitly omits FileHandler, FTPHandler, DataHandler, and plain HTTPHandler.
    """
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        _GovOnlyRedirectHandler(),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.UnknownHandler(),
    ):
        opener.add_handler(handler)
    return opener


def resolve_ecfr_title2_date() -> Optional[str]:
    """Query live eCFR versioner API for Title 2's current up_to_date_as_of date."""
    try:
        url = _validate_gov_https_url("https://www.ecfr.gov/api/versioner/v1/titles.json")
        opener = _build_gov_https_opener()
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with opener.open(req, timeout=20) as r:
            raw_bytes = r.read(MAX_FETCH_BYTES + 1)
            if len(raw_bytes) > MAX_FETCH_BYTES:
                return None
            data = json.loads(raw_bytes.decode("utf-8"))
        for t in data.get("titles", []):
            if t.get("number") == 2:
                cand = t.get("up_to_date_as_of") or t.get("latest_issue_date")
                return _sanitize_ecfr_date(cand)
    except Exception:
        return None
    return None


def fetch_url(url: str, dest: Path, *, root_dir: Optional[Path] = None) -> bool:
    try:
        safe_url = _validate_gov_https_url(url)
    except ValueError:
        return False
    resolved_dest = dest.resolve()
    if root_dir is not None:
        resolved_root = root_dir.resolve()
        try:
            resolved_dest.relative_to(resolved_root)
        except ValueError:
            return False
    if resolved_dest.exists() and resolved_dest.stat().st_size > 2_000:
        return True
    resolved_dest.parent.mkdir(parents=True, exist_ok=True)
    opener = _build_gov_https_opener()
    req = urllib.request.Request(safe_url, headers={"User-Agent": UA})
    try:
        with opener.open(req, timeout=60) as r:
            data = r.read(MAX_FETCH_BYTES + 1)
        if len(data) < 1_000 or len(data) > MAX_FETCH_BYTES:
            return False
        resolved_dest.write_bytes(data)
        return True
    except Exception:
        return False


def fetch_public_corpus(
    db_path: Optional[Path] = None,
    corpus_dir: Optional[Path] = None,
    html_only: bool = False,
) -> Dict[str, object]:
    """Download public-domain US Gov accounting/tax/Single Audit sources and ingest into local RAG DB."""
    cdir = (Path(corpus_dir) if corpus_dir else (get_data_dir() / "corpus")).resolve()
    rag_db = Path(db_path) if db_path else get_default_rag_db_path()

    docs = list(STATIC_PUBLIC_DOCS)
    raw_t2_date = resolve_ecfr_title2_date()
    t2_date: Optional[str] = _sanitize_ecfr_date(raw_t2_date) if raw_t2_date is not None else None
    if t2_date and t2_date != "unknown":
        docs.extend([
            ("gasb", f"omb_2cfr200_subpart_f_audit_{t2_date}.html",
             f"https://www.ecfr.gov/api/renderer/v1/content/enhanced/{t2_date}/title-2?part=200&subpart=F"),
            ("gasb", f"omb_2cfr200_subpart_e_cost_principles_{t2_date}.html",
             f"https://www.ecfr.gov/api/renderer/v1/content/enhanced/{t2_date}/title-2?part=200&subpart=E"),
        ])

    fetched = []
    skipped = []
    errors = []
    total_chunks = 0

    for domain, fname, url in docs:
        if html_only and fname.endswith(".pdf"):
            skipped.append(fname)
            continue
        domain_dir = (cdir / domain).resolve()
        dest = (domain_dir / fname).resolve()
        try:
            dest.relative_to(cdir)
            dest.relative_to(domain_dir)
        except ValueError:
            errors.append(f"path confinement rejected: {fname}")
            continue
        if not fetch_url(url, dest, root_dir=domain_dir):
            errors.append(f"download failed: {fname}")
            continue
        try:
            res = ingest_path(rag_db, dest, domain=domain, source_type="public_standard")
            fetched.append({"file": fname, "domain": domain, **res})
            total_chunks += res["chunks"]
        except Exception as exc:
            errors.append(f"{fname}: {exc}")

    return {
        "db": str(rag_db),
        "corpus_dir": str(cdir),
        "ecfr_title2_date": t2_date,
        "ingested_count": len(fetched),
        "total_new_chunks": total_chunks,
        "skipped": skipped,
        "errors": errors,
    }
