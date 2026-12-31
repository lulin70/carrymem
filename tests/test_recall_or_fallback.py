"""Recall fallback and temporal rerank tests (LongMemEval follow-up)."""

from carrymem.adapters.sqlite.query_builder import QueryBuilder
from carrymem.adapters.sqlite.recall_engine import RecallEngine


def test_sanitize_drops_stopwords_and_punctuation():
    assert QueryBuilder.sanitize_fts_query("What is the capital of France?") == '"capital" "France"'


def test_sanitize_or_mode_joins_with_or():
    result = QueryBuilder.sanitize_fts_query("What is the capital of France?", use_or=True)
    assert result == '"capital" OR "France"'


def test_sanitize_keeps_all_tokens_when_every_token_is_a_stopword():
    assert QueryBuilder.sanitize_fts_query("what is it") == '"what" "is" "it"'


def test_strict_and_query_would_miss_but_recall_finds_it(tmp_path):
    from carrymem import CarryMem

    cm = CarryMem(
        db_path=str(tmp_path / "or_fallback.db"),
        config={"enable_vector_search": False},
    )
    try:
        cm.classify_and_remember("I moved to Berlin in March.", session_id="s1")
        hits = cm.recall_memories(query="Where is Berlin?", limit=5)
        assert hits, "OR fallback must return the Berlin memory"
    finally:
        cm.close()


def _row(row_id, content, created):
    return {"id": row_id, "content": content, "created_at": created}


def test_temporal_rerank_promotes_date_match(monkeypatch):
    monkeypatch.setenv("CARRYMEM_TEMPORAL_BOOST", "1.0")
    rows = [
        _row(1, "no date in this memory", "2024-01-01T00:00:00+00:00"),
        _row(2, "we moved in March 2024", "2025-01-01T00:00:00+00:00"),
    ]
    out = RecallEngine._apply_temporal_rerank(None, rows, "When did we move in March 2024?")
    assert [r["id"] for r in out] == [2, 1]


def test_temporal_rerank_ignores_non_temporal_query(monkeypatch):
    monkeypatch.setenv("CARRYMEM_TEMPORAL_BOOST", "1.0")
    rows = [
        _row(1, "no date in this memory", "2024-01-01T00:00:00+00:00"),
        _row(2, "we moved in March 2024", "2025-01-01T00:00:00+00:00"),
    ]
    out = RecallEngine._apply_temporal_rerank(None, rows, "Show my code preferences")
    assert [r["id"] for r in out] == [1, 2]


def test_temporal_boost_can_be_disabled(monkeypatch):
    monkeypatch.setenv("CARRYMEM_TEMPORAL_BOOST", "0")
    rows = [
        _row(1, "no date in this memory", "2024-01-01T00:00:00+00:00"),
        _row(2, "we moved in March 2024", "2025-01-01T00:00:00+00:00"),
    ]
    out = RecallEngine._apply_temporal_rerank(None, rows, "When did we move in March 2024?")
    assert [r["id"] for r in out] == [1, 2]


def test_temporal_boost_weight_falls_back_to_off(monkeypatch):
    monkeypatch.setenv("CARRYMEM_TEMPORAL_BOOST", "not-a-number")
    rows = [
        _row(1, "first", "2024-01-01T00:00:00+00:00"),
        _row(2, "we moved in March 2024", "2025-01-01T00:00:00+00:00"),
    ]
    out = RecallEngine._apply_temporal_rerank(None, rows, "When did we move in March 2024?")
    assert [r["id"] for r in out] == [1, 2], "a bad env value must leave the order alone"


def test_temporal_boost_is_off_by_default(monkeypatch):
    monkeypatch.delenv("CARRYMEM_TEMPORAL_BOOST", raising=False)
    rows = [
        _row(1, "first", "2024-01-01T00:00:00+00:00"),
        _row(2, "we moved in March 2024", "2025-01-01T00:00:00+00:00"),
    ]
    out = RecallEngine._apply_temporal_rerank(None, rows, "When did we move in March 2024?")
    assert [r["id"] for r in out] == [1, 2]


def test_temporal_rerank_keeps_order_when_query_has_no_date(monkeypatch):
    monkeypatch.setenv("CARRYMEM_TEMPORAL_BOOST", "1.0")
    rows = [_row(i, "plain memory", "2024-01-01T00:00:00+00:00") for i in range(1, 6)]
    out = RecallEngine._apply_temporal_rerank(None, rows, "How many days passed between the two trips?")
    assert [r["id"] for r in out] == [1, 2, 3, 4, 5]
