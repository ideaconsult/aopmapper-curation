"""Unit tests for tasks/ontology_labels.py — the decision and the parsing (no network)."""
from tasks.ontology_labels import (decide, label_key, parse_search, parse_term, prefix_of,
                                   same_label)

OBO = "http://purl.obolibrary.org/obo/"


def term(label, exact=(), related=(), obsolete=False):
    return {"label": label, "exact": list(exact), "related": list(related),
            "obsolete": obsolete}


def cand(ident, label, exact=()):
    return {"iri": OBO + ident, "label": label, "exact": list(exact)}


def test_label_key_ignores_case_spacing_and_hyphens_but_not_charge():
    assert label_key(" Cell-Cycle  arrest ") == label_key("cell cycle_arrest")
    assert not same_label("NAD+", "NAD")


def test_plural_of_last_word():
    assert same_label("Hepatocytes", "hepatocyte")
    assert not same_label("apoptosis", "apoptosi")
    assert not same_label("", "")


def test_prefix_of():
    assert prefix_of(OBO + "GO_0006915") == "GO"
    assert prefix_of("http://www.bioassayontology.org/bao#BAO_0002177") == "BAO"


def test_right_id_is_kept():
    iri = OBO + "GO_0006915"
    assert decide("Apoptotic process", iri, term("apoptotic process"), [])["status"] == "ok_label"
    assert decide("apoptosis", iri, term("apoptotic process", ["apoptosis"]), [])["status"] \
        == "ok_synonym"
    assert decide("apoptosis", iri, term("apoptotic process", related=["apoptosis"]), [])[
        "status"] == "ok_related_synonym"


def test_existing_but_wrong_id_is_corrected():
    r = decide("estradiol", OBO + "CHEBI_16422", term("androst-4-ene-3,17-dione"),
               [cand("CHEBI_23965", "estradiol"), cand("CHEBI_16469", "17beta-estradiol",
                                                       ["estradiol"])])
    assert (r["status"], r["problem"]) == ("corrected", "other_label")
    assert r["new_iri"] == OBO + "CHEBI_23965"     # the official label beats a synonym


def test_same_ontology_breaks_a_tie():
    both = [cand("CL_0000182", "hepatocyte"), cand("NCIT_C12588", "hepatocyte")]
    assert decide("hepatocyte", OBO + "CL_0000071", term("x"), both)["new_iri"] \
        == OBO + "CL_0000182"
    r = decide("hepatocyte", OBO + "GO_0000001", term("x"), both)
    assert r["status"] == "review_ambiguous" and r["new_iri"] is None


def test_synonym_only_is_a_suggestion_not_a_correction():
    r = decide("inflammation", OBO + "GO_0005239", None,
               [cand("GO_0006954", "inflammatory response", ["inflammation"])])
    assert (r["status"], r["problem"]) == ("review_suggested", "not_found")
    assert r["new_iri"] == OBO + "GO_0006954"


def test_a_term_from_another_ontology_is_only_a_suggestion():
    r = decide("DNA methylation", OBO + "GO_0006306", term("DNA methylation", obsolete=True),
               [{"iri": "http://www.ebi.ac.uk/efo/EFO_0022599", "label": "DNA methylation",
                 "exact": []}])
    assert (r["status"], r["problem"]) == ("review_suggested", "obsolete")


def test_a_close_label_may_be_what_was_meant():
    iri = OBO + "GO_0006979"
    r = decide("oxidative stress", iri, term("response to oxidative stress"),
               [cand("MP_0003674", "oxidative stress")])
    assert r["status"] == "review_close" and r["new_iri"] == OBO + "MP_0003674"
    # but an exact label in the same ontology still wins
    r = decide("cytokine production", OBO + "GO_0001817", term("regulation of cytokine production"),
               [cand("GO_0001816", "cytokine production")])
    assert r["status"] == "corrected"
    # sharing some words is not close
    assert decide("estrogen receptor signaling pathway", iri,
                  term("androgen receptor signaling pathway"), [])["status"] == "review_no_match"


def test_no_candidate():
    assert decide("made up", OBO + "GO_1", None, [])["status"] == "review_no_match"


def test_obsolete_id_is_not_kept_even_if_the_label_fits():
    iri = OBO + "GO_0005623"
    r = decide("cell", iri, term("cell", obsolete=True), [cand("CL_0000000", "cell")])
    assert (r["status"], r["problem"]) == ("review_suggested", "obsolete")


def test_the_given_id_is_never_its_own_replacement():
    iri = OBO + "GO_0005623"
    assert decide("cell", iri, term("cell", obsolete=True),
                  [{"iri": iri, "label": "cell", "exact": []}])["status"] == "review_no_match"


def test_parse_term_takes_the_defining_ontology_and_drops_narrow_synonyms():
    payload = {"_embedded": {"terms": [
        {"label": "imported", "is_defining_ontology": False},
        {"label": "defined", "is_defining_ontology": True, "is_obsolete": False,
         "synonyms": ["e", "r", "n", "u"],
         "obo_synonym": [{"name": "e", "scope": "hasExactSynonym"},
                         {"name": "r", "scope": "hasRelatedSynonym"},
                         {"name": "n", "scope": "hasNarrowSynonym"}]}]}}
    assert parse_term(payload) == term("defined", ["e"], ["r", "u"])
    assert parse_term({}) is None


def test_parse_search_keeps_only_defining_classes():
    docs = [{"iri": "a", "label": "x", "type": "class", "is_defining_ontology": True},
            {"iri": "a", "label": "x", "type": "class", "is_defining_ontology": False},
            {"iri": "b", "label": "x", "type": "property", "is_defining_ontology": True}]
    assert parse_search({"response": {"docs": docs}}) == [{"iri": "a", "label": "x", "exact": []}]
