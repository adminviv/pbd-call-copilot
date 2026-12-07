"""Read-only search over the local knowledge bases.

Both sources are COPIES in ~/pbd-corpus-repo; they are opened with SQLite's
read-only mode so nothing here can ever modify them.

- PeroxiOS: 3,219 PMC open-access peroxisome papers (FTS5 index).
- PEX10 RAG (Adam Freygang / ARIA, HuggingFace SkyWhal3/PEX10-RAG-Nemotron):
  835 PMC-OA papers as ~99k text chunks plus ClinVar/variant cards. Searched
  lexically through Chroma's built-in trigram FTS table; the embedding index
  is not used (it needs the Nemotron embedder and the skipped .pickle files).
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
import xml.etree.ElementTree as ET
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List

import net

import os

# Andrew's PC can point this elsewhere with COPILOT_DATA; a missing source is skipped.
REPO = Path(os.environ.get("COPILOT_DATA", Path.home() / "pbd-corpus-repo"))
PEROXIOS_DB = REPO / "index" / "corpus.sqlite3"
PEX10_DB = REPO / "huggingface" / "SkyWhal3" / "PEX10-RAG-Nemotron" / "chroma.sqlite3"


def _ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def _clean(term: str) -> str:
    return re.sub(r'["*^:()]', " ", term).strip()


def _fts_query(terms: List[str]) -> str:
    """Each term matches when all its words appear (any order); terms are OR'ed."""
    groups = []
    for t in terms:
        words = [w for w in _clean(t).split() if len(w) >= 3]
        if words:
            groups.append("(" + " AND ".join(f'"{w}"' for w in words) + ")")
    return " OR ".join(groups)


def search_peroxios(terms: List[str], limit: int = 6) -> List[Dict]:
    """Papers matching ANY of the given phrases, best BM25 rank first."""
    query = _fts_query(terms)
    if not query or not PEROXIOS_DB.exists():
        return []
    with _ro(PEROXIOS_DB) as conn:
        rows = conn.execute(
            "SELECT pmc_id, pmid, doi, title, authors, "
            "substr(abstract, 1, 1500) || char(10) || '… ' || snippet(papers, 5, '', '', ' … ', 60) "
            "FROM papers WHERE papers MATCH ? ORDER BY rank LIMIT ?",
            (query, limit),
        ).fetchall()
    return [
        {"source": "PeroxiOS", "pmcid": r[0], "pmid": r[1], "doi": r[2],
         "title": r[3], "authors": r[4], "text": r[5]}
        for r in rows
    ]


def search_pex10(terms: List[str], limit: int = 6) -> List[Dict]:
    """Paper chunks from Adam's PEX10 corpus (skips the ClinVar cards)."""
    query = _fts_query(terms)
    if not query or not PEX10_DB.exists():
        return []
    out: List[Dict] = []
    seen = set()
    with _ro(PEX10_DB) as conn:
        ids = [r[0] for r in conn.execute(
            "SELECT rowid FROM embedding_fulltext_search "
            "WHERE embedding_fulltext_search MATCH ? ORDER BY rank LIMIT ?",
            (query, limit * 8),
        )]
        for rid in ids:
            meta = dict(conn.execute(
                "SELECT key, coalesce(string_value, cast(int_value as text), "
                "cast(float_value as text)) FROM embedding_metadata WHERE id = ?",
                (rid,),
            ).fetchall())
            pmcid = meta.get("pmcid")
            if not pmcid or pmcid in seen:
                continue
            seen.add(pmcid)
            out.append({
                "source": "PEX10 RAG", "pmcid": pmcid, "pmid": None,
                "doi": meta.get("doi"), "title": meta.get("title"),
                "authors": meta.get("authors"), "year": meta.get("year"),
                "text": (meta.get("chroma:document") or "")[:900],
            })
            if len(out) >= limit:
                break
    return out


EUROPEPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"


def _epmc_query(terms: List[str]) -> str:
    """Same shape as the local search: words AND'ed within a term, terms OR'ed."""
    groups = []
    for term in terms:
        words = [w for w in _clean(term).split() if len(w) > 1]
        if words:
            groups.append("(" + " AND ".join(f'"{w}"' for w in words) + ")")
    return f"({' OR '.join(groups)}) AND IN_PMC:y AND SRC:MED" if groups else ""


_EPMC_DOWN_UNTIL = 0.0   # after a failure, don't make every round wait for Europe PMC again
EPMC_PAUSE_S = 600


def search_europepmc(terms: List[str], limit: int = 10) -> List[Dict]:
    """Papers from Europe PMC (free, public). Works on any computer with internet,
    so a fresh install needs no private library. Every hit has a PMC ID, which
    verify.py then checks against NCBI before a card can cite it."""
    global _EPMC_DOWN_UNTIL
    query = _epmc_query(terms)
    if not query or time.time() < _EPMC_DOWN_UNTIL:
        return []
    try:
        results = net.get(EUROPEPMC, params={"query": query, "format": "json", "resultType": "core",
                                             "pageSize": limit}, timeout=10).get("resultList", {}).get("result", [])
    except Exception:
        _EPMC_DOWN_UNTIL = time.time() + EPMC_PAUSE_S   # down or offline: PubMed takes over for a while
        return []
    out = []
    for r in results:
        if not r.get("pmcid") or not r.get("abstractText"):
            continue
        out.append({
            "source": "Europe PMC", "pmcid": r["pmcid"], "pmid": r.get("pmid"), "doi": r.get("doi"),
            "title": re.sub(r"<[^>]+>", "", r.get("title", "")).strip(),
            "authors": r.get("authorString"), "year": r.get("pubYear"),
            "text": re.sub(r"<[^>]+>", "", r["abstractText"])[:1500],
        })
    return out


EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"


def _pubmed_query(terms: List[str]) -> str:
    groups = []
    for term in terms:
        words = [w for w in _clean(term).split() if len(w) > 1]
        if words:
            groups.append("(" + " AND ".join(f'"{w}"[Title/Abstract]' for w in words) + ")")
    return " OR ".join(groups)


def search_pubmed(terms: List[str], limit: int = 10) -> List[Dict]:
    """Backup when Europe PMC is down (it was, Oct 27 and Dec 2026): the same kind of papers
    from NCBI PubMed Central, with abstracts from PubMed. Every hit has a PMC ID, so the
    same NCBI citation check applies before a card can cite it."""
    query = _pubmed_query(terms)
    if not query:
        return []
    try:
        ids = net.get(EUTILS + "esearch.fcgi", params={"db": "pmc", "term": query, "retmax": limit,
                                                         "sort": "relevance", "retmode": "json"},
                      timeout=10).get("esearchresult", {}).get("idlist", [])
        if not ids:
            return []
        summ = net.get(EUTILS + "esummary.fcgi", params={"db": "pmc", "id": ",".join(ids), "retmode": "json"},
                       timeout=10).get("result", {})
        papers = {}
        for i in ids:
            r = summ.get(i) or {}
            pmid = next((a.get("value") for a in r.get("articleids", []) if a.get("idtype") == "pmid"), None)
            if pmid and r.get("title"):
                papers[pmid] = {"source": "PubMed", "pmcid": f"PMC{i}", "pmid": pmid,
                                "doi": next((a.get("value") for a in r.get("articleids", []) if a.get("idtype") == "doi"), None),
                                "title": re.sub(r"<[^>]+>", "", r["title"]).strip(),
                                "authors": ", ".join(a.get("name", "") for a in (r.get("authors") or [])[:6]),
                                "year": (r.get("pubdate") or "")[:4]}
        if not papers:
            return []
        req = urllib.request.Request(EUTILS + "efetch.fcgi?" + urllib.parse.urlencode(
            {"db": "pubmed", "id": ",".join(papers), "retmode": "xml"}), headers={"User-Agent": "PBD-Call-Copilot"})
        with urllib.request.urlopen(req, timeout=15, context=net._CONTEXT) as resp:
            root = ET.fromstring(resp.read())
    except Exception:
        return []
    out = []
    for art in root.iter("PubmedArticle"):
        pmid = art.findtext(".//MedlineCitation/PMID")
        abstract = " ".join("".join(t.itertext()) for t in art.iter("AbstractText")).strip()
        if pmid in papers and abstract:
            out.append({**papers[pmid], "text": abstract[:1500]})
    return out


def search_all(terms: List[str], max_papers: int = 12) -> List[Dict]:
    """Local libraries first (if this computer has them), then Europe PMC, and PubMed when
    Europe PMC is down or finds nothing. One entry per paper; local wins on duplicates."""
    merged: Dict[str, Dict] = {}
    online = search_europepmc(terms) or search_pubmed(terms)
    for hit in search_peroxios(terms) + search_pex10(terms) + online:
        merged.setdefault(hit["pmcid"], hit)
    return list(merged.values())[:max_papers]
