"""
LocalCPA Local Hybrid Accounting Standards RAG Engine.
- Pure Python stdlib (SQLite FTS5 + Sublinear Word(1,2)-gram TF-IDF + RRF)
- Optional PDF extraction via PyMuPDF (`pip install localcpa[pdf]`)
- Preserves exact table line breaks and boosts authoritative citations (ASC, GASB, IRC, 2 CFR 200, AU-C, SAS, Pub.)
- 100% local, zero cloud embeddings or API calls
"""
from __future__ import annotations

import hashlib
import html
import math
import os
import re
import sqlite3
import urllib.parse
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import get_default_rag_db_path

CHUNK_SIZE = 1200
CHUNK_OVERLAP = 200

STOPWORDS = {
    "which", "following", "about", "under", "their", "there", "these", "those", "would", "could", "should",
    "where", "while", "after", "before", "between", "through", "during", "being", "having", "other", "using",
    "based", "except", "statement", "statements", "correct", "incorrect", "entity", "entities", "company",
    "financial", "accounting", "standard", "standards", "question", "answer", "select", "below", "above",
    "from", "with", "that", "this", "have", "been", "were", "when", "what", "does", "must", "only", "most",
    "more", "than", "into", "over", "also", "such", "each", "they", "them", "will", "not", "for", "and", "the",
    "true", "false", "all", "none", "both", "one", "two", "are", "was", "has", "had", "can", "may", "per",
}

SPECIAL_CITE_RE = re.compile(
    r"\b(?:"
    r"ASU\s+\d{4}-\d{2}|"
    r"ASC\s+\d{3}(?:-\d{2}(?:-\d{2})?)?|"
    r"GASB\s+(?:Statement\s+)?(?:No\.?\s*)?\d+|"
    r"SAS\s+(?:No\.?\s*)?\d+|"
    r"SSARS\s+(?:No\.?\s*)?\d+|"
    r"AU-C\s+\d{3}|"
    r"AR-C\s+\d{2,3}|"
    r"AS\s+\d{4}|"
    r"IRC\s*§?\s*\d+[A-Za-z]?|"
    r"(?:Section|Sec\.?|§)\s*\d+[A-Za-z]?(?:\([a-z0-9]+\))?|"
    r"Form\s+\d{3,4}[A-Za-z-]*|"
    r"Schedule\s+[A-Z0-9-]+|"
    r"Pub(?:lication)?\.?\s+\d{3,4}|"
    r"2\s*CFR\s*200(?:\.\d+)?|"
    r"OBBBA|TCJA|QBI|SALT|AMT|MAGI|AGI|CECL|SBITA|SEFA|ROU|LIFO|FIFO|NRV|MACRS|"
    r"\d{4}-\d{2}|\d{3}-\d{2}"
    r")\b",
    flags=re.I,
)


def extract_special_citations(text: str) -> List[str]:
    seen = set()
    out = []
    for m in SPECIAL_CITE_RE.findall(text):
        tok = re.sub(r"\s+", " ", m.strip().replace('"', ""))
        low = tok.lower()
        if low and low not in seen:
            seen.add(low)
            out.append(tok)
    return out


def tokenize_terms(text: str, keep_numbers: bool = True) -> List[str]:
    pat = r"[A-Za-z0-9][A-Za-z0-9._-]*" if keep_numbers else r"[A-Za-z][A-Za-z0-9_-]{1,}"
    raw = re.findall(pat, text.lower())
    out = []
    for t in raw:
        t = t.strip("._-")
        if len(t) < 2 or t in STOPWORDS:
            continue
        out.append(t)
    return out


def make_ngrams(tokens: Sequence[str]) -> Counter:
    c = Counter(tokens)
    for a, b in zip(tokens, tokens[1:]):
        c[f"{a}_{b}"] += 1
    return c


def build_fts_queries(query: str, max_broad: int = 24, max_narrow: int = 8) -> Tuple[str, str, List[str]]:
    cites = extract_special_citations(query)
    words = tokenize_terms(query, keep_numbers=True)

    broad_terms: List[str] = []
    seen = set()
    for c in cites:
        cl = c.lower()
        if cl not in seen:
            seen.add(cl)
            broad_terms.append(f'"{c}"')
    for w in words:
        if w not in seen and len(w) >= 3:
            seen.add(w)
            broad_terms.append(f'"{w}"')
            if len(broad_terms) >= max_broad:
                break

    focused_candidates: List[Tuple[int, str]] = []
    seen_f = set()
    for c in cites:
        cl = c.lower()
        if cl not in seen_f:
            seen_f.add(cl)
            focused_candidates.append((100, f'"{c}"'))
    for w in words:
        if w in seen_f or len(w) < 3:
            continue
        seen_f.add(w)
        score = len(w) + (12 if any(ch.isdigit() for ch in w) else 0) + (6 if "-" in w else 0)
        focused_candidates.append((score, f'"{w}"'))

    focused_candidates.sort(key=lambda x: x[0], reverse=True)
    focused_terms = [t for _, t in focused_candidates[:max_narrow]]
    return " OR ".join(broad_terms), " OR ".join(focused_terms), cites


def rrf_rerank_candidates(
    query: str,
    candidates: List[dict],
    bm25_broad_ranks: Dict[int, int],
    bm25_narrow_ranks: Dict[int, int],
    special_cites: Sequence[str],
    top_k: int = 6,
    rrf_k: int = 60,
) -> List[dict]:
    if not candidates:
        return []

    q_ngrams = make_ngrams(tokenize_terms(query, keep_numbers=True))
    doc_ngrams: List[Counter] = []
    df: Counter = Counter()
    for c in candidates:
        txt = (c.get("heading") or "") + " " + (c.get("citations") or "") + " " + (c.get("content") or "")
        ng = make_ngrams(tokenize_terms(txt, keep_numbers=True))
        doc_ngrams.append(ng)
        for term in ng:
            df[term] += 1

    n_docs = len(candidates) + 1
    idf = {term: math.log((n_docs + 1.0) / (cnt + 1.0)) + 1.0 for term, cnt in df.items()}

    q_vec: Dict[str, float] = {}
    for term, tf in q_ngrams.items():
        w = (1.0 + math.log(tf)) * idf.get(term, math.log(n_docs + 1.0) + 1.0)
        if "_" in term:
            w *= 1.45
        elif any(ch.isdigit() for ch in term):
            w *= 1.35
        q_vec[term] = w
    q_norm = math.sqrt(sum(v * v for v in q_vec.values())) or 1.0

    cos_scores: List[Tuple[int, float]] = []
    for idx, ng in enumerate(doc_ngrams):
        dot = 0.0
        d_sq = 0.0
        for term, tf in ng.items():
            dv = (1.0 + math.log(tf)) * idf.get(term, 1.0)
            d_sq += dv * dv
            if term in q_vec:
                dot += dv * q_vec[term]
        cos_scores.append((idx, dot / (q_norm * (math.sqrt(d_sq) or 1.0))))

    cos_scores.sort(key=lambda x: x[1], reverse=True)
    cos_ranks = {idx: rank for rank, (idx, _) in enumerate(cos_scores, 1)}
    cos_map = dict(cos_scores)

    cite_lows = [c.lower() for c in special_cites]
    scored: List[Tuple[float, dict]] = []
    for idx, c in enumerate(candidates):
        cid = c["id"]
        score = 0.0
        if cid in bm25_broad_ranks:
            score += 1.0 / (rrf_k + bm25_broad_ranks[cid])
        if cid in bm25_narrow_ranks:
            score += 1.15 / (rrf_k + bm25_narrow_ranks[cid])
        score += 1.35 / (rrf_k + cos_ranks[idx])
        if cite_lows:
            low_body = ((c.get("citations") or "") + " " + (c.get("content") or "")).lower()
            hits = sum(1 for cl in cite_lows if cl in low_body)
            if hits > 0:
                score += 0.008 * min(hits, 4)

        item = dict(c)
        item["hybrid_score"] = round(score, 6)
        item["tfidf_cos"] = round(cos_map[idx], 4)
        scored.append((score, item))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [item for _, item in scored[:top_k]]


def _chmod_0600(path: Path) -> None:
    if os.name == "posix" and path.exists():
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _open_rag_ro(path: Path) -> sqlite3.Connection:
    uri = f"file:{urllib.parse.quote(str(path.resolve()), safe='/:\\')}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def init_rag_db(db_path: Optional[Path] = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path else get_default_rag_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL,
            domain TEXT NOT NULL,
            source_type TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            pages INTEGER NOT NULL DEFAULT 0,
            ingested_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
            page INTEGER NOT NULL DEFAULT 0,
            heading TEXT NOT NULL DEFAULT '',
            citations TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
            content,
            heading,
            citations,
            content='chunks',
            content_rowid='id',
            tokenize='porter unicode61'
        );

        CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
            INSERT INTO chunks_fts(rowid, content, heading, citations)
            VALUES (new.id, new.content, new.heading, new.citations);
        END;

        CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
            INSERT INTO chunks_fts(chunks_fts, rowid, content, heading, citations)
            VALUES ('delete', old.id, old.content, old.heading, old.citations);
        END;
        """
    )
    con.commit()
    for suffix in ("", "-wal", "-shm"):
        _chmod_0600(Path(f"{path}{suffix}"))
    return con


def chunk_text(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> List[Tuple[str, str]]:
    lines = text.splitlines()
    heading = ""
    paras: List[Tuple[str, str]] = []
    buf: List[str] = []

    def flush():
        if buf:
            body = "\n".join(buf).strip()
            if body:
                paras.append((heading, body))
            buf.clear()

    for line in lines:
        stripped = line.strip()
        if re.match(r"^#{1,4}\s+\S", stripped):
            flush()
            heading = re.sub(r"^#+\s*", "", stripped)[:120]
        elif not stripped:
            flush()
        else:
            buf.append(line)
    flush()

    chunks: List[Tuple[str, str]] = []
    cur_h = ""
    cur_text = ""
    for h, p in paras:
        if len(p) > chunk_size:
            if cur_text:
                chunks.append((cur_h, cur_text))
                cur_text = ""
            start = 0
            while start < len(p):
                piece = p[start : start + chunk_size].strip()
                if piece:
                    chunks.append((h or cur_h, piece))
                start += max(1, chunk_size - overlap)
            cur_h = h or cur_h
            continue

        if cur_text and len(cur_text) + len(p) + 2 > chunk_size:
            chunks.append((cur_h, cur_text))
            tail = cur_text[-overlap:] if overlap > 0 else ""
            cur_text = (tail + "\n\n" + p).strip() if tail else p
            cur_h = h or cur_h
        else:
            if not cur_text:
                cur_h = h or cur_h
                cur_text = p
            else:
                cur_text = cur_text + "\n\n" + p
    if cur_text:
        chunks.append((cur_h, cur_text))
    return chunks


def read_file_pages(path: Path) -> List[Tuple[int, str]]:
    ext = path.suffix.lower()
    if ext == ".pdf":
        try:
            import pymupdf  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                f"PDF ingestion requires PyMuPDF: pip install 'localcpa[pdf]' (file: {path.name})"
            ) from exc
        doc = pymupdf.open(path)
        pages = []
        for i, page in enumerate(doc, 1):
            txt = page.get_text("text").strip()
            if txt:
                pages.append((i, txt))
        return pages
    if ext in {".md", ".txt", ".rst"}:
        txt = path.read_text(encoding="utf-8", errors="replace").strip()
        return [(1, txt)] if txt else []
    if ext in {".html", ".htm"}:
        raw = path.read_text(encoding="utf-8", errors="replace")
        raw = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
        raw = re.sub(r"</(p|div|tr|li|h[1-6]|br)\s*>", "\n", raw, flags=re.I)
        txt = html.unescape(re.sub(r"<[^>]+>", " ", raw))
        txt = txt.replace("\u00a0", " ")
        txt = re.sub(r"[ \t]+", " ", txt)
        txt = re.sub(r"\n{3,}", "\n\n", txt).strip()
        return [(1, txt)] if txt else []
    return []


def iter_source_files(target: Path) -> Iterable[Path]:
    if target.is_file():
        yield target
        return
    for root, dirs, files in os.walk(target):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in {"__pycache__", "node_modules"})
        for fn in sorted(files):
            p = Path(root) / fn
            if p.suffix.lower() in {".pdf", ".md", ".txt", ".html", ".htm"}:
                yield p


def ingest_path(
    db_path: Optional[Path],
    target: Path,
    domain: str = "general",
    source_type: str = "public_standard",
) -> dict:
    con = init_rag_db(db_path)
    added = 0
    skipped = 0
    total_chunks = 0
    try:
        for fpath in iter_source_files(target.resolve()):
            raw_bytes = fpath.read_bytes()
            digest = hashlib.sha256(raw_bytes).hexdigest()
            existing = con.execute("SELECT id, sha256 FROM documents WHERE path = ?", (str(fpath),)).fetchone()
            if existing and existing[1] == digest:
                skipped += 1
                continue

            pages = read_file_pages(fpath)
            if not pages:
                skipped += 1
                continue

            with con:
                if existing:
                    con.execute("DELETE FROM chunks WHERE doc_id = ?", (existing[0],))
                    con.execute("DELETE FROM documents WHERE id = ?", (existing[0],))
                cur = con.execute(
                    "INSERT INTO documents(path, title, domain, source_type, sha256, pages) VALUES (?, ?, ?, ?, ?, ?)",
                    (str(fpath), fpath.name, domain, source_type, digest, len(pages)),
                )
                doc_id = cur.lastrowid
                for page_no, page_txt in pages:
                    for heading, body in chunk_text(page_txt):
                        cites = ", ".join(extract_special_citations(f"{heading} {body}"))
                        con.execute(
                            "INSERT INTO chunks(doc_id, page, heading, citations, content) VALUES (?, ?, ?, ?, ?)",
                            (doc_id, page_no, heading, cites, body),
                        )
                        total_chunks += 1
            added += 1
    finally:
        con.close()
    return {"added": added, "skipped": skipped, "chunks": total_chunks}


def _fts_fetch(con: sqlite3.Connection, fts_q: str, limit: int, domain: Optional[str]) -> List[dict]:
    if not fts_q:
        return []
    sql = """
        SELECT c.id, c.doc_id, d.title, d.path, d.domain, d.source_type,
               c.page, c.heading, c.citations, c.content,
               bm25(chunks_fts, 1.0, 2.0, 4.0) AS score
        FROM chunks_fts
        JOIN chunks c ON c.id = chunks_fts.rowid
        JOIN documents d ON d.id = c.doc_id
        WHERE chunks_fts MATCH ?
    """
    params: list = [fts_q]
    if domain and domain != "all":
        sql += " AND d.domain = ?"
        params.append(domain)
    sql += " ORDER BY score LIMIT ?"
    params.append(limit)
    try:
        return [dict(r) for r in con.execute(sql, params).fetchall()]
    except sqlite3.OperationalError:
        return []


def search_index(
    query: str,
    db_path: Optional[Path] = None,
    top_k: int = 6,
    domain: Optional[str] = None,
    hybrid: bool = True,
) -> List[dict]:
    path = Path(db_path) if db_path else get_default_rag_db_path()
    if not path.is_file():
        return []

    con = _open_rag_ro(path)
    con.row_factory = sqlite3.Row
    try:
        broad_q, narrow_q, cites = build_fts_queries(query)
        if not hybrid:
            return _fts_fetch(con, broad_q, top_k, domain)

        pool_k = max(40, top_k * 8)
        broad_rows = _fts_fetch(con, broad_q, pool_k, domain)
        narrow_rows = _fts_fetch(con, narrow_q, pool_k, domain) if narrow_q and narrow_q != broad_q else broad_rows

        by_id: Dict[int, dict] = {}
        broad_ranks: Dict[int, int] = {}
        narrow_ranks: Dict[int, int] = {}
        for rk, row in enumerate(broad_rows, 1):
            by_id[row["id"]] = row
            broad_ranks[row["id"]] = rk
        for rk, row in enumerate(narrow_rows, 1):
            by_id[row["id"]] = row
            narrow_ranks[row["id"]] = rk
        if not by_id:
            return []

        return rrf_rerank_candidates(
            query=query,
            candidates=list(by_id.values()),
            bm25_broad_ranks=broad_ranks,
            bm25_narrow_ranks=narrow_ranks,
            special_cites=cites,
            top_k=top_k,
        )
    finally:
        con.close()


def rag_stats(db_path: Optional[Path] = None) -> Dict[str, Any]:
    path = Path(db_path) if db_path else get_default_rag_db_path()
    if not path.is_file():
        return {"db": str(path), "exists": False, "documents": 0, "chunks": 0, "by_domain": {}}
    con = _open_rag_ro(path)
    try:
        docs = con.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        by_dom = {
            dom: {"documents": cnt, "pages": pgs or 0}
            for dom, cnt, pgs in con.execute(
                "SELECT domain, COUNT(*), SUM(pages) FROM documents GROUP BY domain ORDER BY COUNT(*) DESC"
            ).fetchall()
        }
    finally:
        con.close()
    return {"db": str(path), "exists": True, "documents": docs, "chunks": chunks, "by_domain": by_dom}
