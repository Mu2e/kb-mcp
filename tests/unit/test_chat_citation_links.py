"""A chat citation links to its document whichever identifier the agent copied.

The chat page turns `【...】` into /web/document/by-doc-id/<cited>. The agent
is asked for a doc_id, but kb_search results show a document's UUID on their
`ID:` line and "source_id/doc_id" in their kb_get commands, and agents cite
those. Looked up as a doc_id only, such links ended in "Document Not Found".
"""

from types import SimpleNamespace

import pytest

import kb_mcp.kb as kb
from kb_mcp.server.web.routes.documents import find_cited_document

UUID = "550e8400-e29b-41d4-a716-446655440000"
DOCKER = SimpleNamespace(id=UUID, source_id="mu2e-wiki", doc_id="Docker")
SUBPAGE = SimpleNamespace(id="660f9511-e29b-41d4-a716-446655440000", source_id="mu2e-wiki", doc_id="Computing/Accounts")
DOCS = [DOCKER, SUBPAGE]


@pytest.fixture
def calls(monkeypatch):
    """A `get` that knows two documents and records how it was asked."""
    seen = []

    def get(identifier=None, doc_id=None, defer_content=False, **kw):
        seen.append({"identifier": identifier, "doc_id": doc_id, "defer_content": defer_content})
        if doc_id is not None:
            found = [d for d in DOCS if d.doc_id == doc_id]
        elif len(identifier) == 36 and identifier.count("-") == 4:
            found = [d for d in DOCS if d.id == identifier]
        elif "/" in identifier:
            source, rest = identifier.split("/", 1)
            found = [d for d in DOCS if (d.source_id, d.doc_id) == (source, rest)]
        else:
            found = [d for d in DOCS if d.doc_id == identifier]
        return found[0] if found else None

    monkeypatch.setattr(kb, "get", get)
    return seen


@pytest.mark.parametrize("cited", ["Docker", UUID, "mu2e-wiki/Docker", "  Docker  "])
def test_every_identifier_a_search_result_shows_finds_the_document(calls, cited):
    assert find_cited_document(cited) is DOCKER


def test_a_doc_id_containing_a_slash_is_tried_as_written_first(calls):
    assert find_cited_document("Computing/Accounts") is SUBPAGE
    assert calls[0]["doc_id"] == "Computing/Accounts" and len(calls) == 1


def test_unknown_or_empty_citations_find_nothing(calls):
    assert find_cited_document("no-such-document") is None
    assert find_cited_document("") is None
    assert find_cited_document(None) is None


def test_only_the_id_is_needed_so_text_and_images_are_not_loaded(calls):
    find_cited_document("mu2e-wiki/Docker")
    assert all(c["defer_content"] for c in calls)


def test_a_doc_id_shared_by_several_documents_gives_the_first(monkeypatch):
    monkeypatch.setattr(kb, "get", lambda *a, **kw: [DOCKER, SUBPAGE] if kw.get("doc_id") else None)
    assert find_cited_document("Docker") is DOCKER


@pytest.mark.parametrize("cited", ["/", "mu2e-wiki/", "/Docker", "_", "mu2e-wiki_"])
def test_an_incomplete_citation_does_not_open_an_unrelated_document(monkeypatch, cited):
    """`get` reads empty parts as "no filter" and returns everything; none of it is the citation."""
    monkeypatch.setattr(kb, "get", lambda *a, **kw: None if kw.get("doc_id") else [DOCKER, SUBPAGE])
    assert find_cited_document(cited) is None


def test_a_lookup_that_returns_another_document_is_not_taken(monkeypatch):
    monkeypatch.setattr(kb, "get", lambda *a, **kw: None if kw.get("doc_id") else SUBPAGE)
    assert find_cited_document("mu2e-wiki/Docker") is None


# -- spellings agents use (2026-12-01) -------------------------------------------

import kb_mcp.server.web.routes.documents as documents


@pytest.mark.parametrize("dash", ["‐", "‑", "‒", "–", "—", "−", "－"])
def test_a_unicode_dash_in_the_citation_still_finds_the_document(calls, dash):
    """gpt-oss writes U+2011: 963‑Magnetic_Design did not match 963-Magnetic_Design."""
    assert find_cited_document(f"mu2e{dash}wiki/Docker") is DOCKER


@pytest.mark.parametrize("cited", ["52276", "DocDB 52276", "docdb-52276", "DocDB:52276", "mu2e-docdb #52276",
                                   "DocDB 52276".replace(" ", " "), "DocDB‑52276"])
def test_a_docdb_number_falls_back_to_that_entry(calls, monkeypatch, cited):
    entry = SimpleNamespace(id="e", source_id="mu2e-docdb", doc_id="52276-FinalThesis_Claudia")
    asked = []
    monkeypatch.setattr(documents, "_docdb_entry_document", lambda n: (asked.append(n), entry)[1])
    assert find_cited_document(cited) is entry
    assert asked == ["52276"]


@pytest.mark.parametrize("cited", ["Docker", "963-Magnetic_Design", "52276x", "run 52276", ""])
def test_other_citations_do_not_take_the_number_fallback(calls, monkeypatch, cited):
    monkeypatch.setattr(documents, "_docdb_entry_document", lambda n: pytest.fail(f"asked for {n}"))
    find_cited_document(cited)
