"""`kb tools db-maintain --prewarm` loads the vector index searches use into memory.

Pinned without a database: which index is chosen (half-precision when valid,
else full precision, else none), and that a failing pg_prewarm (extension
missing, no privilege) is reported, not raised.
"""
import importlib

tc = importlib.import_module("kb_mcp.kb.cli.tools_commands")


class FakeResult:
    def __init__(self, value):
        self.value = value

    def scalar(self):
        return self.value


class FakeConn:
    def __init__(self, valid, fail=False):
        self.valid, self.fail, self.prewarmed = valid, fail, []

    def execution_options(self, **kw):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, stmt, params=None):
        sql = str(stmt)
        name = params["n"].strip('"')
        if "pg_index" in sql:
            return FakeResult(self.valid.get(name))
        if "pg_prewarm" in sql:
            if self.fail:
                raise RuntimeError('function pg_prewarm(regclass, unknown) does not exist\nHINT: ...')
            self.prewarmed.append(name)
            return FakeResult(1234)
        raise AssertionError(sql)


class FakeEngine:
    def __init__(self, conn):
        self.conn = conn

    def connect(self):
        return self.conn


T = "embeddings_x"


def test_half_precision_index_is_preferred(capsys):
    conn = FakeConn({f"{T}_hnsw_half_idx": True, f"{T}_hnsw_idx": True})
    tc._prewarm_vector_indexes(FakeEngine(conn), [T])
    assert conn.prewarmed == [f"{T}_hnsw_half_idx"]
    assert "1,234 blocks" in capsys.readouterr().out


def test_an_invalid_half_index_falls_back_to_full_precision():
    conn = FakeConn({f"{T}_hnsw_half_idx": False, f"{T}_hnsw_idx": True})
    tc._prewarm_vector_indexes(FakeEngine(conn), [T])
    assert conn.prewarmed == [f"{T}_hnsw_idx"]


def test_no_hnsw_index_prewarms_nothing(capsys):
    conn = FakeConn({})
    tc._prewarm_vector_indexes(FakeEngine(conn), [T])
    assert conn.prewarmed == []
    assert "nothing to prewarm" in capsys.readouterr().out


def test_a_failing_prewarm_is_reported_not_raised(capsys):
    conn = FakeConn({f"{T}_hnsw_idx": True}, fail=True)
    tc._prewarm_vector_indexes(FakeEngine(conn), [T])
    out = capsys.readouterr().out
    assert "not prewarmed" in out and "pg_prewarm" in out
