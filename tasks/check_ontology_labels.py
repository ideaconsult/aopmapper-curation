"""
check_ontology_labels.py — Ploomber task: do the ontology ids of the curated assays fit
their labels, and which id should replace a wrong one?

Reads the `xml_records` product of assay_consensus2solr and changes nothing in it: every
result goes to files of its own. See tasks/ontology_labels.py for the rules.

Ploomber (pipeline.ontology_check.yaml, on its own, so that running it can never rebuild
the published outputs):
  product:
    summary      counts per outcome
    terms        one row per distinct (label, id), with the outcome and the new id
    corrections  one entry per place in a record whose id does not fit its label:
                 {id, ke_id, slot, label, was, was_label, status, problem, now, now_label}.
                 Apply only those with status `corrected`; for the others `now` is a
                 suggestion, or empty
    review       the rows of `terms` a person has to settle, most used first, with empty
                 columns `decision`, `right_iri` and `note`
  params: xml_records, ols_cache (kept between runs), ontologies, threads, limit

A term that OLS did not answer for is `unchecked`, never `not_found`; run again to fill it.
"""
from __future__ import annotations

import csv
import json
import os
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from tasks.assay_xml import _CURIE, expand_iri
from tasks.kec_compare import iri_to_solr_id
from tasks.logutil import setup_logging
from tasks.ontology_labels import (DEFAULT_ONTOLOGIES, OK, REVIEW, OlsError, decide,
                                   fetch_candidates, fetch_term, label_key)

# ── Ploomber task header ──────────────────────────────────────────────────────
# + tags=["parameters"]
upstream = None
product = None
xml_records = None
ols_cache = None
ontologies = list(DEFAULT_ONTOLOGIES)
threads = 4
limit = None                   # cap the distinct (label, id) pairs (quick run)
# -

OUT = {k: Path(product[k]) for k in ("summary", "terms", "corrections", "review")}
OUT["summary"].parent.mkdir(parents=True, exist_ok=True)
logger = setup_logging(OUT["summary"].parent / "check_ontology_labels.log")

with open(xml_records, encoding="utf-8") as f:
    records = json.load(f)["records"]


def _expand(raw):
    """The IRI the XML export writes for this id, or None if it writes none."""
    sid = iri_to_solr_id(raw)
    if sid and _CURIE.match(sid):                   # "GO:0006954", as in assay_xml
        sid = sid.replace(":", "_", 1)
    expanded = expand_iri(sid)
    return expanded[0] if expanded else None


def _slots(rec):
    """(slot name, label, id as written) for every ontology term of a record."""
    for i, t in enumerate(rec.get("ontology_terms") or []):
        yield f"ontology_terms[{i}]", t.get("name"), t.get("id")
    for slot in ("biological_object", "biological_process"):
        t = (rec.get("kec_triple") or {}).get(slot) or {}
        yield f"kec_triple.{slot}", t.get("name"), t.get("iri")


places = []                    # (record, slot, label, iri)
skipped = Counter()
for rec in records:
    for slot, label, raw in _slots(rec):
        if not label_key(label):
            skipped["no_label"] += 1
        elif not raw or str(raw).strip().lower() in ("null", "none", "n/a", "na"):
            skipped["no_id"] += 1
        else:
            iri = _expand(raw)
            if iri is None:
                skipped["id_not_in_export"] += 1
            else:
                places.append((rec, slot, label.strip(), iri))

used = Counter((label_key(label), iri) for _, _, label, iri in places)
kes, shown = defaultdict(set), {}
for rec, _, label, iri in places:
    key = (label_key(label), iri)
    kes[key].add(rec["ke_id"])
    shown.setdefault(key, label)
pairs = sorted(used, key=lambda k: (-used[k], k))[:limit]
logger.info(f"{len(records)} records, {len(places)} terms with an id, {len(pairs)} distinct "
            f"(label, id) pairs; skipped {dict(skipped)}")

# ── OLS, through a cache that survives between runs ───────────────────────────
cache_path = Path(ols_cache)
cache = {"terms": {}, "labels": {}}
if cache_path.exists():
    cache = json.loads(cache_path.read_text(encoding="utf-8"))


def _save_cache() -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_path.with_name(cache_path.name + ".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(tmp, cache_path)


def _fill(part: str, keys, fetch) -> int:
    """Fetch what the cache lacks. Failures are logged and left out, so a re-run retries."""
    todo = [k for k in dict.fromkeys(keys) if k not in cache[part]]
    logger.info(f"{part}: {len(todo)} to fetch")
    failed = 0
    with ThreadPoolExecutor(max_workers=int(threads)) as pool:
        jobs = {pool.submit(fetch, k): k for k in todo}
        for n, job in enumerate(as_completed(jobs), 1):
            try:
                cache[part][jobs[job]] = job.result()
            except OlsError as e:
                failed += 1
                logger.warning(f"{part} '{jobs[job]}': {e}")
            if n % 250 == 0:
                logger.info(f"{part}: {n}/{len(todo)}")
                _save_cache()
    _save_cache()
    return failed


# the ontologies searched are part of the key: another list gives other candidates
def _label_id(label: str) -> str:
    return f"{','.join(ontologies)}|{label}"


n_failed = _fill("terms", [iri for _, iri in pairs], fetch_term)
needs_search = [_label_id(lab) for lab, iri in pairs if iri in cache["terms"]
                and decide(lab, iri, cache["terms"][iri], [])["status"] not in OK]
n_failed += _fill("labels", needs_search,
                  lambda k: fetch_candidates(k.split("|", 1)[1], ontologies))

# ── decide ────────────────────────────────────────────────────────────────────
results = {}
for lab, iri in pairs:
    unchecked = {"status": "unchecked", "problem": None, "new_iri": None,
                 "new_label": None, "candidates": []}
    if iri not in cache["terms"]:
        results[lab, iri] = unchecked
        continue
    term = cache["terms"][iri]
    r = decide(lab, iri, term, cache["labels"].get(_label_id(lab), []))
    if r["status"] not in OK and _label_id(lab) not in cache["labels"]:
        r = unchecked
    results[lab, iri] = {**r, "official": (term or {}).get("label")}

# ── write ─────────────────────────────────────────────────────────────────────
COLS = ["label", "iri", "official_label", "status", "problem", "new_iri", "new_label",
        "candidates", "n_uses", "n_kes", "ke_ids"]


def _row(key):
    r = results[key]
    return [shown[key], key[1], r.get("official") or "", r["status"], r["problem"] or "",
            r["new_iri"] or "", r["new_label"] or "",
            " | ".join(f"{c['iri']} {c['label']}" for c in r["candidates"]),
            used[key], len(kes[key]), " ".join(sorted(kes[key], key=lambda k: int(k[2:])))]


for name, keys, extra in (
        ("terms", pairs, []),
        ("review", [k for k in pairs if results[k]["status"] in REVIEW],
         ["decision", "right_iri", "note"])):
    with open(OUT[name], "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(COLS + extra)
        w.writerows(_row(k) + [""] * len(extra) for k in keys)

corrections = []
for rec, slot, label, iri in places:
    r = results.get((label_key(label), iri))
    if r and (r["status"] == "corrected" or r["status"] in REVIEW):
        corrections.append({"id": rec["id"], "ke_id": rec["ke_id"], "slot": slot,
                            "label": label, "was": iri, "was_label": r.get("official"),
                            "status": r["status"], "problem": r["problem"],
                            "now": r["new_iri"], "now_label": r["new_label"]})
OUT["corrections"].write_text(json.dumps(corrections, ensure_ascii=False, indent=1) + "\n",
                              encoding="utf-8")

by_use = Counter()
for key, r in results.items():
    by_use[r["status"]] += used[key]
summary = {
    "xml_records": Path(xml_records).as_posix(),
    "n_records": len(records),
    "n_records_with_a_correction": len({c["id"] for c in corrections
                                        if c["status"] == "corrected"}),
    "n_records_to_review": len({c["id"] for c in corrections if c["status"] in REVIEW}),
    "n_terms_with_id": sum(used[k] for k in pairs),
    "n_distinct_pairs": len(pairs),
    "skipped": dict(skipped),
    "status_distinct": dict(Counter(r["status"] for r in results.values()).most_common()),
    "status_uses": dict(by_use.most_common()),
    "problem_distinct": dict(Counter(r["problem"] for r in results.values()
                                     if r["problem"]).most_common()),
    "n_ols_failures": n_failed,
    "ontologies": list(ontologies),
}
OUT["summary"].write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                          encoding="utf-8")
logger.info(json.dumps(summary, ensure_ascii=False))
