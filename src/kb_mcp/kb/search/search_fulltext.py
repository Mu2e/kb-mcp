"""Full-text search implementation using PostgreSQL tsvector."""

import logging
import time
from typing import List, Optional, Dict, Any

from sqlalchemy import text

logger = logging.getLogger(__name__)


class FulltextTooBroad(RuntimeError):
    """The full-text query matches too many chunks to be ranked in time.

    Full-text search earns its place on rare, exact tokens (an error code, a
    part number, a function name), which embeddings handle badly and which
    match few chunks. Ranking needs every matching chunk's tsvector, which the
    GIN index does not hold: one or more table reads per match. Measured
    2026-11-25 (1.6M chunks, cold cache): 2-600 matches 0.1-2 s, 20,000
    matches 7 s, 120,000 matches 30 s, `magnet` (316,000) 29 s even as a
    parallel scan. Words that match that widely are ordinary vocabulary, which
    the semantic half covers, so such a query is skipped (`reason` "estimate")
    or stopped (`reason` "timeout") instead of making every search wait.
    A hybrid search then returns its semantic half; a full-text-only search
    gets this error rather than an empty result that looks like "no match".
    """

    def __init__(self, reason: str, detail: str):
        super().__init__(f"full-text query too broad ({reason}): {detail}")
        self.reason = reason


def _estimated_matches(session, query: str) -> Optional[int]:
    """The planner's estimate of how many chunks match, or None if unknown.

    Costs under a millisecond and reads no table: it comes from the word
    statistics ANALYZE keeps. Right for single words; for several words it
    assumes they are independent and so errs low, by up to a few hundred times
    for words that belong together (measured 2026-11-25: 19 estimated, 11,214
    real). So a high estimate is a safe reason to skip, and a low one proves
    nothing -- the statement timeout covers those.
    """
    import json

    try:
        with session.begin_nested():  # a failed EXPLAIN must not abort the search's transaction
            plan = session.execute(
                text("EXPLAIN (FORMAT JSON) SELECT 1 FROM chunks "
                     "WHERE text_search_vector @@ websearch_to_tsquery('english', :query)"),
                {"query": query},
            ).scalar()
        if isinstance(plan, str):
            plan = json.loads(plan)
        return int(plan[0]["Plan"]["Plan Rows"])
    except Exception:
        return None


def _is_statement_timeout(exc: Exception) -> bool:
    return "statement timeout" in str(exc) or "QueryCanceled" in type(getattr(exc, "orig", exc)).__name__


def search_fulltext(
    query: str,
    max_results: int = 10,
    source_id: Optional[str] = None,
    doc_type: Optional[str] = None,
    parser_id: Optional[str] = None,
    chunking_strategy: Optional[str] = None,
    filter: Optional[Dict[str, Any]] = None,
    session=None,
    explain_analyse: bool = False,
    max_chunks_per_doc: Optional[int] = None,
    enforce_visibility: bool = False,
    **kwargs
) -> Dict[str, Any]:
    """
    Search for documents using PostgreSQL full-text search.

    Uses the text_search_vector column on chunks table which combines:
    - document.title or document.title_gen (weight 'A' - highest)
    - chunk.text (weight 'B')
    - document.summary (weight 'D' - lower)

    Args:
        query: Search query text (will be converted to tsquery)
        max_results: Maximum number of unique documents to return
        source_id: Optional filter by source ID
        doc_type: Optional filter by document type
        chunking_strategy: Optional filter by chunking strategy (e.g., "tokens", "slide").
                         If None, searches across all chunking strategies.
        filter: Optional Elasticsearch-style filter query (dict). Supports same filters
                as semantic search (term, terms, range, match, wildcard, bool).
        session: Optional database session
        explain_analyse: If True, print EXPLAIN ANALYZE output for the query (PostgreSQL only)
        **kwargs: Simple metadata filters (backward compatible). Direct field names are treated
                 as metadata filters. Example: author="John" filters meta.author == "John"

    Returns:
        Dictionary containing:
        - results: List of dictionaries, each containing:
            - document: Document object
            - chunks: List of matching chunks with their relevance scores (sorted by score, best first)
        - metadata: Dictionary with search metadata:
            - time_search_total: Total time taken to execute the search (in seconds)
            - time_deduplication: Time taken to deduplicate and group results by document (in seconds)
            - total_results: Number of documents returned
            - query: The original search query
            - max_results: Maximum results requested

    Example:
        ```python
        from kb_mcp.kb.search.search_fulltext import search_fulltext

        # Basic search
        response = search_fulltext("machine learning algorithms")

        # With filters
        response = search_fulltext(
            "neural networks",
            source_id="arxiv",
            filter={"range": {"date": {"gte": "2020-01-01"}}}
        )

        # Access results
        for result in response['results']:
            print(f"Document: {result['document'].title}")
            if result['chunks']:
                print(f"  Best match score: {result['chunks'][0]['score']:.3f}")
        ```
    """
    from ..database import get_db_session

    # Determine if we own the session
    should_close = session is None

    with get_db_session(session) as session:
        # Track total time from the beginning
        start_time = time.time()

        # Check if we're using PostgreSQL
        dialect_name = session.bind.dialect.name if session.bind else None

        if dialect_name != "postgresql":
            raise NotImplementedError(
                "Full-text search is only supported on PostgreSQL. "
                "Current database dialect: " + str(dialect_name)
            )

        # Build WHERE clause using unified helper
        from .filters import build_where_clause
        where_clause_sql, filter_params_dict = build_where_clause(
            source_id=source_id,
            doc_type=doc_type,
            chunking_strategy=chunking_strategy,
            parser_id=parser_id,
            filter=filter,
            skip_kwargs={"session", "explain_analyse", "max_results", "embedding_name"},
            **kwargs
        )

        # Get search configuration
        from ...config import get_search_config
        search_config = get_search_config()

        # Get more chunks initially to account for deduplication
        initial_limit = max_results * search_config['initial_limit_multiplier']

        # Limit chunks per document for diversity (allow override via parameter)
        if max_chunks_per_doc is None:
            max_chunks_per_doc = search_config['max_chunks_per_doc']

        # Build the full-text search query
        # Use websearch_to_tsquery for natural language queries
        # Use ts_rank_cd (cover density) which rewards proximity of matching terms
        # Deduplicate to top documents in SQL using window functions
        #
        # enforce_visibility (opt-in, see kb_search/the search() family): a
        # plain LEFT JOIN is fine here, unlike the pgvector path -- full-text
        # search already goes through a normal GIN index scan, not an
        # approximate one sensitive to join-vs-subquery shape. No
        # document_visibility_current row, or visible_search left NULL,
        # means visible (COALESCE ... TRUE).
        visibility_join = ""
        visibility_condition = ""
        if enforce_visibility:
            visibility_join = """
                LEFT JOIN document_visibility_current dvc
                    ON dvc.raw_document_id = d.raw_document_id
                   AND dvc.group_name = '*'"""
            visibility_condition = "\n                  AND COALESCE(dvc.visible_search, TRUE)"
        fulltext_query = f"""
            WITH query AS (
                SELECT websearch_to_tsquery('english', :query) AS tsq
            ),
            base_candidates AS (
                SELECT
                    c.id AS chunk_id,
                    c.document_id,
                    c.chunk_index,
                    c.chunk_strategy,
                    c.char_start_index,
                    c.char_end_index,
                    c.token_length,
                    c.section_path,
                    ts_rank_cd(c.text_search_vector, query.tsq) AS score,
                    ROW_NUMBER() OVER (PARTITION BY c.document_id ORDER BY ts_rank_cd(c.text_search_vector, query.tsq) DESC) AS rank_in_doc
                FROM chunks c
                CROSS JOIN query
                JOIN documents d ON c.document_id = d.id{visibility_join}
                WHERE c.text_search_vector @@ query.tsq
                  AND {where_clause_sql}{visibility_condition}
                ORDER BY score DESC
                LIMIT :initial_limit
            ),
            diverse_chunks AS (
                SELECT *
                FROM base_candidates
                WHERE rank_in_doc <= :max_chunks_per_doc
            ),
            top_documents AS (
                SELECT document_id
                FROM diverse_chunks
                GROUP BY document_id
                ORDER BY MAX(score) DESC
                LIMIT :max_results
            )
            SELECT
                dc.chunk_id,
                dc.document_id,
                dc.chunk_index,
                dc.chunk_strategy,
                dc.char_start_index,
                dc.char_end_index,
                dc.token_length,
                dc.section_path,
                dc.score,
                dc.rank_in_doc
            FROM diverse_chunks dc
            WHERE dc.document_id IN (SELECT document_id FROM top_documents)
            ORDER BY dc.score DESC
        """

        query_params: Dict[str, Any] = {
            "query": query,
            "initial_limit": initial_limit,
            "max_chunks_per_doc": max_chunks_per_doc,
            "max_results": max_results,
            **filter_params_dict,
        }

        # Too broad to be worth ranking? See FulltextTooBroad. First the free
        # check, then a bound on the query itself. The savepoint keeps a
        # cancelled statement from aborting the caller's transaction, and
        # takes the SET LOCAL with it.
        max_estimate = int(search_config['fulltext_max_estimated_matches'])
        if max_estimate > 0:
            estimate = _estimated_matches(session, query)
            if estimate is not None and estimate > max_estimate:
                raise FulltextTooBroad("estimate", f"about {estimate} chunks match, limit {max_estimate}")
        timeout_ms = int(search_config['fulltext_timeout_ms'])

        # Optional EXPLAIN ANALYZE: after the breadth check, since it runs the
        # whole ranking query (a broad one for tens of seconds).
        if explain_analyse:
            explain_query = f"EXPLAIN (ANALYSE, BUFFERS) {fulltext_query}"
            explain_results = session.execute(text(explain_query), query_params)
            explain_output = [
                str(row[0] if isinstance(row, tuple) else row) for row in explain_results
            ]
            logger.info("Full-text search query execution plan:\n" + "\n".join(explain_output))

        try:
            with session.begin_nested():
                if timeout_ms > 0:
                    session.execute(text(f"SET LOCAL statement_timeout = {timeout_ms}"))
                results = session.execute(text(fulltext_query), query_params).all()
                if timeout_ms > 0:
                    session.execute(text("SET LOCAL statement_timeout = DEFAULT"))
        except Exception as e:
            if timeout_ms > 0 and _is_statement_timeout(e):
                raise FulltextTooBroad("timeout", f"not ranked within {timeout_ms} ms") from e
            raise

        logger.debug(
            "Full-text search retrieved %d chunk results",
            len(results),
        )

        if not results:
            time_search_total = time.time() - start_time
            return {
                "results": [],
                "metadata": {
                    "time_search_total": time_search_total,
                    "total_results": 0,
                    "query": query,
                    "max_results": max_results,
                },
            }

        # Group by document and fetch Document objects
        from .search import log_search
        from ..db_models import Document

        dedup_start = time.time()

        # Group chunks by document
        doc_chunks: Dict[str, List[Dict[str, Any]]] = {}
        for row in results:
            doc_id = row.document_id
            if doc_id not in doc_chunks:
                doc_chunks[doc_id] = []

            chunk_info = {
                "chunk_id": row.chunk_id,
                "chunk_index": row.chunk_index,
                "chunk_strategy": row.chunk_strategy,
                "score": float(row.score),
                "char_start": row.char_start_index,
                "char_end": row.char_end_index,
                "token_length": row.token_length,
                "section_path": row.section_path if row.section_path else None,
            }
            doc_chunks[doc_id].append(chunk_info)

        # Fetch Document objects only for documents in results
        unique_doc_ids = list(doc_chunks.keys())
        documents_by_id = {
            doc.id: doc
            for doc in session.query(Document).filter(Document.id.in_(unique_doc_ids)).all()
        }

        # Build final results
        final_results = []
        for doc_id, chunks in doc_chunks.items():
            doc = documents_by_id.get(doc_id)
            if not doc or not chunks:
                continue

            # Rebuild each chunk's text from the live document and sort
            # best-first (also collapses a split summary back to one result).
            from .chunk_text import attach_chunk_text
            chunks = attach_chunk_text(chunks, doc, score_key="score")

            from .provenance import doc_provenance
            result_dict = {
                "doc_uid": doc.id,
                "doc_id": doc.doc_id,
                "doc_source_id": doc.source_id,
                "doc_uri": doc.uri,
                "doc_title": doc.title if doc.title else doc.title_gen if doc.title_gen else None,
                "best_score": chunks[0]["score"],  # Using score as similarity for fulltext
                "chunks": chunks,
                "document": doc,
            }
            result_dict.update(doc_provenance(doc))
            final_results.append(result_dict)

        # Sort documents by best chunk similarity (score for fulltext)
        final_results.sort(
            key=lambda x: x["best_score"] if x["best_score"] else 0,
            reverse=True
        )

        time_deduplication = time.time() - dedup_start

        time_search_total = time.time() - start_time

        # Log search to database.
        # `search_type` is set explicitly here, so drop any copy travelling in
        # **kwargs - see the same guard in search_semantic().
        log_kwargs = {k: v for k, v in kwargs.items() if k != "search_type"}
        log_search(
            search_type="fulltext",
            query=query,
            final_results=final_results,
            session=session,
            should_close=should_close,
            max_results=max_results,
            source_id=source_id,
            doc_type=doc_type,
            chunking_strategy=chunking_strategy,
            filter=filter,
            time_search_total=time_search_total,
            time_deduplication=time_deduplication,
            **log_kwargs
        )

        return {
            "results": final_results,
            "metadata": {
                "time_search_total": time_search_total,
                "time_deduplication": time_deduplication,
                "total_results": len(final_results),
                "query": query,
                "max_results": max_results,
            },
        }
