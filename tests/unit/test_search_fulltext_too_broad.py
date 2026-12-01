"""A full-text query that matches too many chunks is skipped or stopped.

Ranking needs each matching chunk's tsvector from the table, so its cost grows
with the number of matches: measured 2026-11-25 on 1.6M chunks, 2-600 matches
took 0.1-2 s and 120,000 took 30 s. Words that match that widely are ordinary
vocabulary, which the semantic half covers. These tests pin, without a
database:

  planner estimate above SEARCH_FULLTEXT_MAX_ESTIMATED_MATCHES -> not run
  statement timeout (SEARCH_FULLTEXT_TIMEOUT_MS)               -> stopped
  either one in a hybrid search -> semantic results, fulltext_status says why
"""

import importlib
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

ft = importlib.import_module("kb_mcp.kb.search.search_fulltext")
hybrid = importlib.import_module("kb_mcp.kb.search.search_hybrid")
# The package also exports a function named `search`, so the module is imported by path.
search_module = importlib.import_module("kb_mcp.kb.search.search")


class FakeSession:
    """Answers the EXPLAIN with `estimate` rows; the ranking query returns no rows or times out."""

    def __init__(self, estimate=5, times_out=False):
        self.estimate, self.times_out = estimate, times_out
        self.sql = []
        self.bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.sql.append(sql.strip())
        if sql.startswith("EXPLAIN (FORMAT JSON)"):
            return SimpleNamespace(scalar=lambda: [{"Plan": {"Plan Rows": self.estimate}}])
        if "base_candidates AS" in sql and self.times_out:
            raise RuntimeError("(psycopg2.errors.QueryCanceled) canceling statement due to statement timeout")
        return SimpleNamespace(all=lambda: [], scalar=lambda: None)

    @contextmanager
    def begin_nested(self):
        yield

    def ranking_queries(self):
        return [s for s in self.sql if "base_candidates AS" in s]


@pytest.fixture(autouse=True)
def search_env(monkeypatch):
    monkeypatch.setenv("SEARCH_FULLTEXT_MAX_ESTIMATED_MATCHES", "20000")
    monkeypatch.setenv("SEARCH_FULLTEXT_TIMEOUT_MS", "3000")


def run(session):
    return ft.search_fulltext("magnet", max_results=5, session=session)


def test_a_selective_query_runs_under_the_statement_timeout_and_resets_it():
    s = FakeSession(estimate=12)
    assert run(s)["results"] == []
    i = s.sql.index(s.ranking_queries()[0])
    assert s.sql[i - 1] == "SET LOCAL statement_timeout = 3000"
    assert s.sql[i + 1] == "SET LOCAL statement_timeout = DEFAULT"


def test_a_query_estimated_to_match_too_many_chunks_is_not_run():
    s = FakeSession(estimate=322622)
    with pytest.raises(ft.FulltextTooBroad) as e:
        run(s)
    assert e.value.reason == "estimate" and "322622" in str(e.value)
    assert not s.ranking_queries()


def test_a_query_that_runs_out_of_time_is_reported_as_too_broad():
    s = FakeSession(estimate=19, times_out=True)  # the estimate errs low for words that belong together
    with pytest.raises(ft.FulltextTooBroad) as e:
        run(s)
    assert e.value.reason == "timeout"


def test_another_failure_is_not_mistaken_for_a_timeout():
    s = FakeSession()
    s.times_out = True
    orig = s.execute

    def execute(stmt, params=None):
        if "base_candidates AS" in str(stmt):
            raise ValueError("syntax error in tsquery")
        return orig(stmt, params)

    s.execute = execute
    with pytest.raises(ValueError):
        run(s)


def test_both_checks_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("SEARCH_FULLTEXT_MAX_ESTIMATED_MATCHES", "0")
    monkeypatch.setenv("SEARCH_FULLTEXT_TIMEOUT_MS", "0")
    s = FakeSession(estimate=322622)
    run(s)
    assert s.ranking_queries()
    assert not [q for q in s.sql if q.startswith("EXPLAIN") or "statement_timeout" in q]


def test_an_unreadable_estimate_does_not_skip_the_query():
    s = FakeSession()
    s.estimate = "not a number"
    run(s)
    assert s.ranking_queries()


@pytest.mark.parametrize("estimate, times_out, status", [
    (12, False, "ok"),
    (322622, False, "too_broad_estimate"),
    (19, True, "too_broad_timeout"),
])
def test_hybrid_search_keeps_its_semantic_half_and_says_what_happened(monkeypatch, estimate, times_out, status):
    doc = SimpleNamespace(id="d1")
    semantic = {"results": [{"doc_id": "d1", "document": doc, "best_score": 0.9,
                             "chunks": [{"chunk_id": "c1", "similarity": 0.9}]}],
                "metadata": {"total_results": 1, "embedding_name": "st_test"}}
    monkeypatch.setattr(search_module, "search_semantic", lambda **kw: semantic)
    monkeypatch.setattr(search_module, "log_search", lambda **kw: None)
    s = FakeSession(estimate=estimate, times_out=times_out)
    out = hybrid.search_hybrid("magnet", max_results=5, session=s, rerank=False)
    assert out["metadata"]["fulltext_status"] == status
    assert [r["doc_id"] for r in out["results"]] == ["d1"]


# -- what an agent sees ----------------------------------------------------------

@pytest.mark.parametrize("reason", ["estimate", "timeout"])
def test_kb_search_fulltext_only_answers_with_a_hint(monkeypatch, reason):
    """A full-text-only kb_search that is too broad tells the agent what to do instead."""
    import json
    mcp = importlib.import_module("kb_mcp.server.mcp")
    search_pkg = importlib.import_module("kb_mcp.kb.search")

    def too_broad(**kw):
        raise ft.FulltextTooBroad(reason, "detail")

    monkeypatch.setattr(search_pkg, "search_fulltext", too_broad)
    out = json.loads(mcp.kb_search(query="magnet", search_type="fulltext"))
    assert out["error"].startswith(f"full-text query too broad ({reason})")
    assert "hybrid" in out["hint"]


def test_kb_search_other_errors_have_no_hint(monkeypatch):
    import json
    mcp = importlib.import_module("kb_mcp.server.mcp")
    search_pkg = importlib.import_module("kb_mcp.kb.search")

    def broken(**kw):
        raise RuntimeError("database down")

    monkeypatch.setattr(search_pkg, "search_fulltext", broken)
    out = json.loads(mcp.kb_search(query="magnet", search_type="fulltext"))
    assert out == {"error": "database down"}


@pytest.mark.parametrize("status,results,expected", [
    ("ok", [1], None),
    ("too_broad_estimate", [1], "too many chunks"),
    ("too_broad_timeout", [], "too many chunks"),
    ("error", [1], "failed"),
])
def test_kb_search_says_when_the_full_text_half_was_left_out(monkeypatch, status, results, expected):
    """Results without the full-text half are labelled, empty or not (review of #36)."""
    import json
    kb = importlib.import_module("kb_mcp.kb")
    mcp = importlib.import_module("kb_mcp.server.mcp")

    monkeypatch.setattr(kb, "search", lambda **kw: {"results": results, "metadata": {"fulltext_status": status}})
    monkeypatch.setattr(mcp, "_format_search_results", lambda rs: [{"text": "x"} for _ in rs])
    out = json.loads(mcp.kb_search(query="magnet field map"))
    if expected is None:
        assert "note" not in out
    else:
        assert expected in out["note"]
