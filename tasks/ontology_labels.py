"""
ontology_labels.py — does an ontology id really carry the label it was given?
Import-safe library; the network calls are kept apart from the decision (`decide`).

validate_assay_iris.py / validate_kec_iris.py ask whether an id EXISTS in OLS. A model can
also return an id that exists but names something else: "estradiol" with CHEBI_16422, which
is androst-4-ene-3,17-dione. Here the term's official label and synonyms are compared with
the label in the record, and for a wrong id a term with exactly that label is looked up.
"""
from __future__ import annotations

import re
import threading
import time
import unicodedata
from typing import Optional

import requests

OLS_TERMS_URL = "https://www.ebi.ac.uk/ols4/api/terms"
OLS_SEARCH_URL = "https://www.ebi.ac.uk/ols4/api/search"

# ontologies a replacement may come from (OLS ontology ids)
DEFAULT_ONTOLOGIES = ("go", "chebi", "pr", "cl", "uberon", "so", "chmo", "obi", "bao",
                      "pato", "mp", "hp", "mondo", "doid", "ncbitaxon", "efo")

OK = ("ok_label", "ok_synonym", "ok_related_synonym")
REVIEW = ("review_close", "review_suggested", "review_ambiguous", "review_no_match")


class OlsError(RuntimeError):
    """OLS gave no usable answer; the term stays unchecked, it is not 'not found'."""


# ── comparing labels ──────────────────────────────────────────────────────────

def label_key(text: Optional[str]) -> str:
    """Case, spacing, hyphens and underscores do not matter. Charges, primes and brackets
    do ("NAD+" is not "NAD"), unlike kec_compare._norm_name, which drops them."""
    s = unicodedata.normalize("NFKC", str(text or "")).casefold()
    s = re.sub(r"[\s_\-‐-―]+", " ", s)
    return s.strip(" .,;:")


def same_label(a: Optional[str], b: Optional[str]) -> bool:
    """Equal keys, or equal but for a plural -s on the last word."""
    x, y = label_key(a), label_key(b)
    return bool(x) and (x == y or _singular(x) == _singular(y))


def _singular(key: str) -> str:
    if len(key) > 4 and key.endswith("s") and not key.endswith(("ss", "us", "is")):
        return key[:-1]
    return key


def close_label(a: Optional[str], b: Optional[str]) -> bool:
    """All words of one label occur in the other: "oxidative stress" and "response to
    oxidative stress". Another concept, strictly, but it may be the one that was meant."""
    x, y = ({_singular(w) for w in label_key(t).split()} for t in (a, b))
    return bool(x) and bool(y) and (x <= y or y <= x)


def prefix_of(iri: str) -> str:
    """'…/obo/GO_0006915' or '…/bao#BAO_1' -> 'GO', 'BAO'."""
    m = re.search(r"([A-Za-z]+)_[A-Za-z0-9.\-]+$", iri or "")
    return m.group(1).upper() if m else ""


# ── the decision (no network) ─────────────────────────────────────────────────

def decide(label: str, iri: str, term: Optional[dict], candidates: list[dict]) -> dict:
    """
    term:       what the id really is, {label, exact, related, obsolete}; None = not in OLS
    candidates: terms found for the label, each {iri, label, exact}

    Returns {status, problem, new_iri, new_label, candidates}:
      ok_label / ok_synonym / ok_related_synonym   the id fits, keep it
      corrected          another term of the SAME ontology has exactly this official label
      review_close       the id's own label is close (see close_label); it may be right
      review_suggested   one term fits, but in another ontology or only by an exact synonym
      review_ambiguous   several terms fit
      review_no_match    no term fits
    Only `corrected` is safe to apply without a person. A term from another ontology is not:
    the same words can mean a measurement or a disease there.
    `problem` says what is wrong with the given id: other_label, not_found or obsolete.
    """
    out = {"status": None, "problem": None, "new_iri": None, "new_label": None,
           "candidates": []}
    if term is None:
        out["problem"] = "not_found"
    elif term.get("obsolete"):
        out["problem"] = "obsolete"
    elif same_label(label, term.get("label")):
        return {**out, "status": "ok_label"}
    elif any(same_label(label, s) for s in term.get("exact") or []):
        return {**out, "status": "ok_synonym"}
    elif any(same_label(label, s) for s in term.get("related") or []):
        return {**out, "status": "ok_related_synonym"}
    else:
        out["problem"] = "other_label"

    others = [c for c in candidates if c["iri"] != iri]
    by_label = [c for c in others if same_label(label, c.get("label"))]
    by_synonym = [c for c in others if c not in by_label
                  and any(same_label(label, s) for s in c.get("exact") or [])]
    same = [c for c in by_label if prefix_of(c["iri"]) == prefix_of(iri)]
    if len(same) == 1:
        return {**out, "status": "corrected", "new_iri": same[0]["iri"],
                "new_label": same[0]["label"], "candidates": by_label}
    pool = by_label or by_synonym
    out["candidates"] = pool
    if len(pool) == 1:
        out.update(new_iri=pool[0]["iri"], new_label=pool[0]["label"])
    if out["problem"] == "other_label" and close_label(label, term.get("label")):
        return {**out, "status": "review_close"}
    return {**out, "status": "review_suggested" if len(pool) == 1 else
            "review_ambiguous" if pool else "review_no_match"}


# ── OLS ───────────────────────────────────────────────────────────────────────

_local = threading.local()


def _session() -> requests.Session:
    """One session per thread, so that connections are reused."""
    if not hasattr(_local, "session"):
        _local.session = requests.Session()
        _local.session.headers["Accept"] = "application/json"
    return _local.session


def _get(url: str, params: dict, timeout: float, retries: int) -> dict:
    last = "no attempt"
    for attempt in range(retries):
        try:
            r = _session().get(url, params=params, timeout=timeout)
            if r.status_code == 200:
                return r.json()
            if r.status_code == 404:
                return {}
            last = f"http {r.status_code}"
        except (requests.RequestException, ValueError) as e:
            last = type(e).__name__
        time.sleep(2 ** attempt)
    raise OlsError(last)


def parse_term(payload: dict) -> Optional[dict]:
    """The answer of /terms?iri=…: one entry per ontology that contains the term."""
    terms = (payload.get("_embedded") or {}).get("terms") or []
    if not terms:
        return None
    t = next((x for x in terms if x.get("is_defining_ontology")), terms[0])
    scoped = t.get("obo_synonym") or []
    exact = {s["name"] for s in scoped if s.get("scope") == "hasExactSynonym"}
    # broad and narrow synonyms name another concept, so they are left out
    other = {s["name"] for s in scoped if s.get("scope") != "hasExactSynonym"}
    related = {s["name"] for s in scoped if s.get("scope") == "hasRelatedSynonym"}
    related |= set(t.get("synonyms") or []) - exact - other      # scope not given
    return {"label": t.get("label"), "exact": sorted(exact), "related": sorted(related),
            "obsolete": bool(t.get("is_obsolete"))}


def parse_search(payload: dict) -> list[dict]:
    """The answer of /search: keep each term once, from the ontology that defines it."""
    found = {}
    for d in (payload.get("response") or {}).get("docs") or []:
        if d.get("is_defining_ontology") and d.get("iri") and d.get("type") == "class":
            found.setdefault(d["iri"], {"iri": d["iri"], "label": d.get("label"),
                                        "exact": sorted(set(d.get("exact_synonyms") or []))})
    return sorted(found.values(), key=lambda c: c["iri"])


def fetch_term(iri: str, *, timeout: float = 20, retries: int = 4) -> Optional[dict]:
    return parse_term(_get(OLS_TERMS_URL, {"iri": iri, "size": 100}, timeout, retries))


def fetch_candidates(label: str, ontologies=DEFAULT_ONTOLOGIES, *, timeout: float = 20,
                     retries: int = 4) -> list[dict]:
    return parse_search(_get(OLS_SEARCH_URL, {
        "q": label, "exact": "true", "queryFields": "label,synonym", "rows": 100,
        "ontology": ",".join(ontologies), "obsoletes": "false",
        "fieldList": "iri,label,exact_synonyms,is_defining_ontology,type",
    }, timeout, retries))
