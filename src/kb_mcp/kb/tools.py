"""Tools for batch operations on the knowledge base."""

import json
import threading
import logging
import shutil
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, List, Optional, Union

from sqlalchemy import exc as sa_exc
from sqlalchemy import inspect as sqlalchemy_inspect
from tqdm import tqdm

from .database import get_db_session
from .db_models import (
    Document,
    PrivacyFilter,
    DocumentVisibilityDecision,
    DocumentVisibilityCurrent,
    DOCUMENT_VISIBILITY_DEFAULT_GROUP,
)
from .embedding.db_models import Chunk, get_embedding_table
from .embedding.chunking import resolve_strategy_name
from ..config import get_embedding_config

# Single-record document types: chunked one record at a time under a strategy
# named after the doc_type (see chunking.chunk_document), and swept separately
# from text documents by record_chunk_and_embed_all.
RECORD_DOC_TYPES = ("image", "table")

logger = logging.getLogger(__name__)


def ingest(
    file_path: Union[str, Path],
    *,
    source_id: str,
    doc_id: str,
    parser_name: Optional[str] = None,
    extract_images: Optional[bool] = None,
    describe_images: Optional[bool] = None,
    dedup_level: Optional[int] = None,
    force_reparse: bool = False,
    copy_to_kb: bool = False,
    uri: Optional[str] = None,
    meta: Optional[Dict] = None,
    creating_time: Optional[datetime] = None,
    update_time: Optional[datetime] = None,
    generate_summary: bool = True,
    summary_include_metadata: bool = False,
    chunk_and_embed: bool = True,
    create_summary_chunks: bool = True,
    chunk_strategy: Optional[str] = None,
    chunk_config: Optional[Dict[str, Any]] = None,
    embedding_name: Optional[str] = None,
    embedding_provider: Optional[str] = None,
    embedding_model: Optional[str] = None,
    session: Optional[Any] = None,
) -> Dict[str, Any]:
    """High-level function to ingest a document with full processing workflow.

    This is the top-level wrapper that executes the complete document ingestion pipeline:
    1. Add document (parse file and create Document records)
    2. Generate summaries (default: True)
    3. Chunk and embed (default: True)

    For lower-level control, use add_document() directly.

    Args:
        file_path: Path to the document file
        source_id: Source identifier
        doc_id: Document ID within the source
        parser_name: Parser to use (default: "kb-mcp")
        extract_images: If True, create separate Document objects for extracted images
        describe_images: If True, generate LLM descriptions for images
        dedup_level: Deduplication level (0-4). See add_document() for details.
        force_reparse: If True, re-parse even if document already exists
        copy_to_kb: If True, copy file to data/sources/{source_id}/ directory
        uri: Optional URI for the document
        meta: Optional metadata dictionary
        creating_time: When the document was created in the source system
        update_time: When the document was last updated in the source system
        generate_summary: If True, generate title, gist, and summary for documents (default: True)
        chunk_and_embed: If True, chunk and embed the documents (default: True)
        create_summary_chunks: If True, create summary chunks when summary is generated (default: True)
        chunk_strategy: Chunking strategy ("tokens", "slide"). Default from config.
        chunk_config: Optional chunking configuration dict
        embedding_name: Optional embedding name (e.g., "openai-small")
        embedding_provider: Optional embedding provider (e.g., "openai")
        embedding_model: Optional embedding model (e.g., "text-embedding-3-small")
        session: Optional database session

    Returns:
        Dictionary with:
        - document_ids: List of created Document IDs
        - num_documents: Number of documents created
        - parsed: Whether documents were parsed
        - num_summaries: Number of summaries generated (if generate_summary=True)
        - num_metadata_enriched: Number of documents with structured metadata enrichment
        - num_chunks: Total number of chunks created (if chunk_and_embed=True)
        - num_text_chunks: Number of text document chunks (if chunk_and_embed=True)
        - num_summary_chunks: Number of summary chunks (if chunk_and_embed=True and generate_summary=True)
        - num_image_chunks: Number of image chunks (if chunk_and_embed=True)

    Example:
        ```python
        from kb_mcp.kb.tools import ingest

        # Full workflow with defaults (parse + summarize + chunk/embed)
        result = ingest(
            "paper.pdf",
            source_id="arxiv",
            doc_id="2301.12345",
        )
        print(f"Created {result['num_documents']} documents with {result['num_chunks']} chunks")

        # Just parse and add (no summary, no embedding)
        result = ingest(
            "paper.pdf",
            source_id="arxiv",
            doc_id="2301.12345",
            generate_summary=False,
            chunk_and_embed=False,
        )

        # Parse + summarize only (no embedding)
        result = ingest(
            "paper.pdf",
            source_id="arxiv",
            doc_id="2301.12345",
            chunk_and_embed=False,
        )

        # Disable summary chunks
        result = ingest(
            "paper.pdf",
            source_id="arxiv",
            doc_id="2301.12345",
            create_summary_chunks=False,
        )
        ```
    """
    from .documents import add_document, get

    # Step 1: Add document (parse and create Document records)
    with get_db_session(session) as session:
        add_result = add_document(
            file_path,
            source_id=source_id,
            doc_id=doc_id,
            parser_name=parser_name,
            extract_images=extract_images,
            describe_images=describe_images,
            dedup_level=dedup_level,
            force_reparse=force_reparse,
            copy_to_kb=copy_to_kb,
            uri=uri,
            meta=meta,
            creating_time=creating_time,
            update_time=update_time,
            session=session,
        )

        # Initialize result dictionary by merging add_result with additional fields
        result = add_result | {
            "num_summaries": 0,
            "num_metadata_enriched": 0,
            "num_chunks": 0,
            "num_text_chunks": 0,
            "num_summary_chunks": 0,
            "num_image_chunks": 0,
        }

        # If file was skipped (already processed), return early
        if add_result.get("skipped", False):
            return result

        # If no documents were created, return early
        if not add_result["document_ids"]:
            return result

        # Retrieve documents for further processing
        docs = get(uid=add_result["document_ids"], session=session)
        if docs is None:
            return result

        # Ensure docs is a list
        if not isinstance(docs, list):
            docs = [docs]

        # Separate text and image documents
        text_documents = [doc for doc in docs if doc.doc_type != "image"]
        image_documents = [doc for doc in docs if doc.doc_type == "image"]

        # Step 2: Generate summaries (if requested). Tables are chunked and
        # embedded below but not summarized: their summaries are never turned
        # into summary chunks, and each one costs an LLM call.
        if generate_summary and text_documents:
            for doc in text_documents:
                if doc.doc_type == "table":
                    continue
                try:
                    doc.generate_summary(
                        include_title=True,
                        include_gist=True,
                        include_summary=True,
                        include_metadata=summary_include_metadata,
                    )
                    result["num_summaries"] += 1
                    if summary_include_metadata and isinstance(doc.meta, dict) and doc.meta.get("metadata_enriched"):
                        result["num_metadata_enriched"] += 1
                    logger.info(f"Generated summary for document {doc.id}")
                except Exception as e:
                    logger.warning(f"Could not generate summary for document {doc.id}: {e}")

        # Step 3: Chunk and embed (if requested)
        if chunk_and_embed:
            # Chunk and embed text documents
            for doc in text_documents:
                try:
                    chunks = doc.chunk_and_embed(
                        chunk_strategy=chunk_strategy,
                        chunk_config=chunk_config,
                        embedding_name=embedding_name,
                        provider=embedding_provider,
                        model=embedding_model,
                    )
                    if chunks:
                        result["num_text_chunks"] += len(chunks)
                        result["num_chunks"] += len(chunks)
                        logger.info(f"Chunked and embedded document {doc.id} ({len(chunks)} chunks)")

                    # Also create summary chunks if summary was generated and enabled
                    if generate_summary and create_summary_chunks and doc.summary:
                        summary_chunks = doc.chunk_and_embed(
                            chunk_strategy="summary",
                            embedding_name=embedding_name,
                            provider=embedding_provider,
                            model=embedding_model,
                        )
                        if summary_chunks:
                            result["num_summary_chunks"] += len(summary_chunks)
                            result["num_chunks"] += len(summary_chunks)
                            logger.info(f"Created and embedded summary chunk for document {doc.id}")
                except Exception as e:
                    logger.error(f"Error chunking/embedding document {doc.id}: {e}", exc_info=True)

            # Chunk and embed image documents. Decorative ones (logos, banners)
            # carry only a short label and are never embedded.
            for doc in image_documents:
                if (doc.meta or {}).get("boilerplate"):
                    continue
                try:
                    chunks = doc.chunk_and_embed(
                        chunk_strategy="image",
                        embedding_name=embedding_name,
                        provider=embedding_provider,
                        model=embedding_model,
                    )
                    if chunks:
                        result["num_image_chunks"] += len(chunks)
                        result["num_chunks"] += len(chunks)
                        logger.info(f"Chunked and embedded image document {doc.id}")
                except Exception as e:
                    logger.error(f"Error chunking/embedding image document {doc.id}: {e}", exc_info=True)

        # Only commit here if we opened this session ourselves. A caller that
        # passed one in (e.g. parse_all()'s force-reparse path, which holds a
        # FOR UPDATE SKIP LOCKED transaction across a whole batch) must stay
        # in control of when it commits — committing here would release that
        # batch's row locks after the first document instead of the whole
        # batch, defeating the point of the lock.
        if session.is_local:
            session.commit()

    return result


def _rebuild_text_from_parser_output(doc, session):
    """Re-render `doc.text` from its stored DoclingDocument, or return None.

    Exactly what the parser does — Docling's own markdown export, unescaped,
    with undecoded formulas and image markers filled in the same order
    `DoclingParser.parse()` does. No re-parse, no GPU, no LLM calls.
    """
    import html as html_module

    from docling_core.types.doc import DoclingDocument

    from ..parser.parse import (
        DOCLING_PAGE_BREAK_PLACEHOLDER,
        inline_docling_image_descriptions,
        number_docling_page_breaks,
    )
    from ..parser.parser_docling import _fill_undecoded_formulas

    parser_output = doc.parser_output
    if not parser_output or parser_output.get("schema_name") != "DoclingDocument":
        return None

    dl_doc = DoclingDocument.model_validate(parser_output)
    text = html_module.unescape(dl_doc.export_to_markdown(
        page_break_placeholder=DOCLING_PAGE_BREAK_PLACEHOLDER
    ))
    # Same order as DoclingParser.parse(): formulas filled before page
    # breaks are numbered. Missing this step left `--from-stored` rebuilds
    # silently dropping the raw-formula fallback that the original parse
    # applied, so a document rebuilt this way kept its
    # <!-- formula-not-decoded --> markers forever.
    text = _fill_undecoded_formulas(text, parser_output)
    text = number_docling_page_breaks(text, parser_output)

    image_children = session.query(Document).filter(
        Document.parent_id == doc.id,
        Document.doc_type == "image",
    ).all()
    image_dicts = [
        {"doc_id": c.doc_id, "text": c.text, "meta": c.meta or {}}
        for c in image_children
    ]
    return inline_docling_image_descriptions(text, image_dicts, parser_output)


def _chunk_ids_for(document_id, session):
    """Ids of every chunk belonging to `document_id` and its children.

    Re-generating a document invalidates all of its chunks, but
    `chunk_and_embed()` only deletes chunks whose strategy it is about to
    re-emit (chunking.py). A document moving from `tokens_1000_200` to
    `section` would otherwise keep both sets and return each passage twice in
    search. Snapshot the ids first, delete them only once the rebuild has
    succeeded, so a failure leaves the old chunks in place.
    """
    doc_ids = [document_id] + [
        row[0] for row in session.query(Document.id).filter(
            Document.parent_id == document_id
        ).all()
    ]
    return [
        row[0] for row in session.query(Chunk.id).filter(
            Chunk.document_id.in_(doc_ids)
        ).all()
    ]


def _delete_chunks(chunk_ids, session):
    """Drop chunks captured before a rebuild. Returns the number removed."""
    if not chunk_ids:
        return 0
    return session.query(Chunk).filter(
        Chunk.id.in_(chunk_ids)
    ).delete(synchronize_session=False)


def parse_all(
    source_id: Optional[str] = None,
    parser_name: str = "kb-mcp",
    extract_images: Optional[bool] = None,
    describe_images: Optional[bool] = None,
    force_reparse: bool = False,
    batch_size: Optional[int] = None,
    limit: Optional[int] = None,
    *,
    from_stored: bool = False,
    doc_ids: Optional[List[str]] = None,
    exclude_doc_ids: Optional[List[str]] = None,
    empty_only: bool = False,
    dry_run: bool = False,
    generate_summary: bool = True,
    chunk_and_embed: bool = True,
    full_pipeline: bool = False,
    max_file_size_mb: Optional[float] = None,
) -> Dict[str, Any]:
    """Parse raw documents in parallel-safe batches (FOR UPDATE SKIP LOCKED).

    Three things this now covers, replacing what used to be the separate
    `kb reparse` command (default / --from-raw / --from-stored modes), all of
    which ran as an unlocked sequential loop and couldn't be run in parallel:

    - New raw documents with no Document yet (the original, default behavior).
    - force_reparse=True also reprocesses RawDocuments that already have a
      Document: it resolves the existing Document by (source_id, doc_id) —
      not by raw_document_id, since one (source_id, doc_id) can own several
      raw rows (re-fetched versions), with the parent document linked to a
      different raw row than its image children — and runs the full
      parse+summary+chunk/embed pipeline (via ingest()) so timestamps and
      chunks carry over correctly, instead of just add_document()'s bare parse.
    - from_stored=True rebuilds document.text from the already-stored
      DoclingDocument parser output instead of re-running the parser (no GPU,
      no re-fetch) — see _parse_all_from_stored().

    Args:
        source_id: Optional source identifier to filter by. If None, processes all sources.
        parser_name: Parser to use (default: "kb-mcp")
        extract_images: If True, create separate Document objects for extracted images.
                       If None, reads from PARSE_IMAGE_ADDITIONAL_DOC env var.
        describe_images: If True, generate LLM descriptions for images using vision model.
                        If None, reads from PARSE_IMAGE_LLM_DESCRIPTION env var.
        force_reparse: If True, also reprocess RawDocuments that already have a Document
                      (see above) instead of only ones missing one.
        batch_size: If provided, process in batches with LOCK/SKIP LOCKED for parallel processing.
                   If None, uses default from get_batch_config()['parse_batch_size'].
                   Set to a large value (e.g., 999999) to disable batching and process all at once.
        limit: If provided, stop after parsing this many documents (useful for testing).
        from_stored: If True, rebuild from stored parser output instead of re-parsing;
                    dispatches to _parse_all_from_stored() (see its docstring for details).
        doc_ids: Restrict to specific doc_id(s).
        exclude_doc_ids: Skip these specific doc_id(s) — e.g. a document known to
                        blow up memory during parsing (large in-memory expansion,
                        pathological structure). Left for a later, targeted run.
        empty_only: Only process rows whose existing Document has empty text. Requires
                   force_reparse or from_stored (there's nothing to check against otherwise).
        dry_run: List what would be processed and return without taking any locks or
                changes.
        generate_summary: Whether to (re)generate the summary. Only takes effect when
                         force_reparse, from_stored, or full_pipeline triggers the
                         full pipeline — a plain new-document parse never summarizes
                         otherwise (that's summarize_all()'s job).
        chunk_and_embed: Whether to (re)chunk and embed. Same scope caveat as
                        generate_summary.
        full_pipeline: If True, brand-new raw documents (the ones that would
                      otherwise get add_document()'s bare parse) also run
                      through ingest() for summary/chunk/embed in the same
                      call, honoring generate_summary/chunk_and_embed. Useful
                      when summarize-all/chunk-and-embed-all would otherwise
                      have to run as separate concurrent processes against
                      the same rows — each parse_all() worker instead does
                      one document's whole pipeline itself, so there's no
                      cross-tool contention on document_parser_outputs/chunks.
        max_file_size_mb: If set, skip raw documents whose file_size exceeds
                          this many MB — they're left for a later run. Large
                          files (big PDFs, wide spreadsheets) parse slower and
                          use more memory per worker; this keeps a run from
                          being dominated by them.

    Returns:
        Dictionary with:
        - total_raw: Total number of RawDocuments found
        - parsed: Number of documents successfully parsed
        - skipped: Number of documents skipped (file not found, or empty_only excluded)
        - errors: Number of errors encountered
        - document_ids: List of created/updated Document IDs
        (dry_run=True instead returns {"dry_run": True, "targets": [...], "total": N})
    """
    if empty_only and not (force_reparse or from_stored):
        raise ValueError(
            "empty_only filters on an existing Document's text, which only makes "
            "sense when reprocessing existing documents — pass force_reparse or from_stored"
        )

    if from_stored:
        return _parse_all_from_stored(
            source_id=source_id,
            doc_ids=doc_ids,
            empty_only=empty_only,
            dry_run=dry_run,
            generate_summary=generate_summary,
            chunk_and_embed=chunk_and_embed,
            batch_size=batch_size,
            limit=limit,
        )

    from pathlib import Path
    from sqlalchemy import and_
    from .db_models import RawDocument
    from .documents import add_document
    from ..imports.docdb import docdb_times  # here, not at the top: imports -> kb -> imports

    from ..config import get_batch_config

    batch_size = batch_size or get_batch_config()['parse_batch_size']

    def _build_query(session):
        # Query for RawDocuments that don't have Documents with the specified parser
        # Use NOT EXISTS instead of LEFT JOIN to avoid FOR UPDATE on outer join
        #
        # parser_name is usually an auto-pick sentinel ("kb-mcp"/None/"auto"),
        # but add_document() always stores the concrete backend it actually
        # ran (e.g. "docling") in Document.parser_id — comparing against the
        # sentinel literally would never match, making every already-parsed
        # docling document look perpetually unparsed. resolved_parser_id_expr
        # mirrors add_document()'s own resolve_parser_name() call per-row via
        # RawDocument.source_type, so this matches what actually got stored.
        from ..parser.parse import resolved_parser_id_expr

        resolved_parser_id = resolved_parser_id_expr(RawDocument.source_type, parser_name)
        subquery = session.query(Document.id).filter(
            and_(
                Document.raw_document_id == RawDocument.id,
                Document.parser_id == resolved_parser_id
            )
        ).exists()

        query = session.query(RawDocument)
        # force_reparse widens selection to raw rows that already have a
        # Document too — without it, keep the original "only unparsed" filter.
        if not force_reparse:
            query = query.filter(~subquery)

        if source_id:
            query = query.filter(RawDocument.source_id == source_id)
        if doc_ids:
            query = query.filter(RawDocument.doc_id.in_(doc_ids))
        if exclude_doc_ids:
            query = query.filter(~RawDocument.doc_id.in_(exclude_doc_ids))
        if max_file_size_mb is not None:
            query = query.filter(RawDocument.file_size <= max_file_size_mb * 1_000_000)
        return query

    if dry_run:
        with get_db_session() as session:
            query = _build_query(session)
            if limit is not None:
                query = query.limit(limit)
            targets = [
                {
                    "raw_id": r.id,
                    "source_id": r.source_id,
                    "doc_id": r.doc_id,
                    "file_path": r.file_path,
                }
                for r in query.all()
            ]
        return {"dry_run": True, "targets": targets, "total": len(targets)}

    parsed = 0
    skipped = 0
    errors = 0
    document_ids = []
    total_processed = 0

    # Snapshot the target ids once, up front. force_reparse's query has no
    # "already done" predicate to exclude a row once it's reprocessed (unlike
    # the default query, where a freshly-created Document naturally drops the
    # row out via ~subquery) — re-running the same open-ended query every
    # batch iteration would never terminate. Snapshotting a fixed id list and
    # walking it once is correct either way, so do it uniformly.
    with get_db_session() as session:
        id_query = _build_query(session).with_entities(RawDocument.id)
        if limit is not None:
            id_query = id_query.limit(limit)
        target_ids = [row[0] for row in id_query.all()]

    if target_ids:
        logger.info(f"Processing {len(target_ids)} document(s) in batches of {batch_size}")

    # Process in batches with lock/commit cycle
    for batch_start in range(0, len(target_ids), batch_size):
        batch_ids = target_ids[batch_start:batch_start + batch_size]
        with get_db_session(auto_expunge=False) as session:
            # For parallel processing: lock this batch of rows. SKIP LOCKED
            # means a row another worker already grabbed just isn't returned
            # here — it's simply not reprocessed this run.
            raw_docs = (
                session.query(RawDocument)
                .filter(RawDocument.id.in_(batch_ids))
                .with_for_update(skip_locked=True)
                .all()
            )

            if not raw_docs:
                continue

            # Parse inside the same session so the FOR UPDATE row locks are held
            # across the whole batch, committed once when this `with` block exits
            # below. Anything called from here that might commit on its own
            # (ingest()) must only do so when it created its own session, or it
            # would release these locks early — see ingest()'s session.is_local
            # check.
            batch_num = batch_start // batch_size + 1
            for raw_doc in tqdm(raw_docs, desc=f"Parsing documents (batch {batch_num})", unit="doc"):
                # Cache the id before anything else: once a DB-level error
                # (e.g. the NUL-byte-in-JSONB DataError below) aborts the
                # transaction, touching a lazy/expired ORM attribute like
                # raw_doc.id triggers an implicit reload that itself raises
                # (transaction aborted) — that second, uncaught exception is
                # what actually crashed the whole worker, not the original
                # error the `except` below is supposed to handle.
                raw_doc_id = raw_doc.id
                try:
                    if not raw_doc.file_path:
                        logger.warning(f"Raw document {raw_doc_id} has no file_path, skipping")
                        skipped += 1
                        continue

                    file_path = Path(raw_doc.file_path)

                    if not file_path.exists():
                        logger.warning(f"Skipping raw_doc {raw_doc_id}: file not found at {raw_doc.file_path}")
                        skipped += 1
                        continue

                    logger.debug(f"Parsing raw document {raw_doc_id}: {raw_doc.file_path}")
                    # For marker-preloaded parser, we don't need the original PDF file
                    # We only need the filename stem to find the Marker output directory
                    if parser_name != "marker-preloaded":
                        # Check if file exists (only for parsers that need the actual file)
                        if not file_path.exists():
                            logger.warning(f"Skipping raw_doc {raw_doc_id}: file not found at {raw_doc.file_path}")
                            skipped += 1
                            continue
                        logger.debug(f"Parsing raw document {raw_doc_id}: {raw_doc.file_path}")
                    else:
                        # For marker-preloaded, log the expected output directory instead
                        logger.debug(f"Parsing raw document {raw_doc_id} from stem: {file_path.stem}")

                    # doc_id is nullable in the schema; fall back to the filename.
                    resolved_doc_id = raw_doc.doc_id or file_path.stem

                    existing = None
                    if force_reparse:
                        # Which document does ingest() actually update? It dedups
                        # on (source_id, doc_id) — NOT on raw_document_id (see the
                        # docstring above for why those differ in practice).
                        existing = session.query(Document).filter(
                            Document.source_id == raw_doc.source_id,
                            Document.doc_id == resolved_doc_id,
                            Document.parent_id.is_(None),
                        ).first()

                        if empty_only and (existing is None or (existing.text or "") != ""):
                            skipped += 1
                            continue

                    # A SAVEPOINT around the actual DB writes: a failure here
                    # (e.g. Postgres rejecting a NUL byte in JSONB) aborts the
                    # whole shared transaction otherwise, poisoning every
                    # remaining document in this batch with "transaction is
                    # aborted" errors. Rolling back to the savepoint instead
                    # keeps earlier documents in this batch intact and leaves
                    # the session usable for the rest of the loop.
                    meta_created, meta_updated = docdb_times(raw_doc.meta)
                    savepoint = session.begin_nested()
                    try:
                        if existing is not None:
                            stale_chunk_ids = (
                                _chunk_ids_for(existing.id, session) if chunk_and_embed else []
                            )
                            result = ingest(
                                file_path,
                                source_id=raw_doc.source_id,
                                doc_id=resolved_doc_id,
                                uri=raw_doc.uri,
                                meta=dict(raw_doc.meta or {}),
                                # Passed straight into add_document() so they land on
                                # whichever row ends up holding the new parse —
                                # including a freshly INSERTed row when identity
                                # misses (e.g. a parser change), which patching
                                # existing.id after the fact would miss entirely.
                                # A document parsed before from a --skip-parse
                                # download has none: take them from the metadata.
                                creating_time=existing.creating_time or meta_created,
                                update_time=existing.update_time or meta_updated,
                                force_reparse=True,
                                parser_name=parser_name,
                                extract_images=extract_images,
                                describe_images=describe_images,
                                # Already under data/sources/{source_id}/ — copying
                                # it onto itself would rewrite documents_raw.file_path.
                                copy_to_kb=False,
                                generate_summary=generate_summary,
                                chunk_and_embed=chunk_and_embed,
                                create_summary_chunks=generate_summary,
                                session=session,
                            )
                            # Only now that the re-parse succeeded: chunks captured
                            # before it ran and not replaced by it belong to the old
                            # text.
                            if chunk_and_embed:
                                _delete_chunks(stale_chunk_ids, session)
                            document_ids.extend(result.get("document_ids", []))
                        elif full_pipeline:
                            # Brand-new document, but the caller wants
                            # summary/chunk/embed done here rather than by a
                            # separate summarize-all/chunk-and-embed-all pass.
                            # No existing Document, so no stale chunks to clean up.
                            result = ingest(
                                file_path,
                                source_id=raw_doc.source_id,
                                doc_id=resolved_doc_id,
                                uri=raw_doc.uri,
                                meta=dict(raw_doc.meta or {}),
                                creating_time=meta_created,
                                update_time=meta_updated,
                                parser_name=parser_name,
                                extract_images=extract_images,
                                describe_images=describe_images,
                                copy_to_kb=False,
                                generate_summary=generate_summary,
                                chunk_and_embed=chunk_and_embed,
                                create_summary_chunks=generate_summary,
                                session=session,
                            )
                            document_ids.extend(result.get("document_ids", []))
                        else:
                            result = add_document(
                                file_path,
                                source_id=raw_doc.source_id,
                                doc_id=resolved_doc_id,
                                meta=raw_doc.meta,
                                # The file was downloaded without parsing
                                # (--skip-parse): the source's own dates are
                                # only in the metadata, so read them from there.
                                creating_time=meta_created,
                                update_time=meta_updated,
                                parser_name=parser_name,
                                extract_images=extract_images,
                                describe_images=describe_images,
                                force_reparse=force_reparse,
                                copy_to_kb=False,
                                session=session,
                            )
                            document_ids.extend(result["document_ids"])
                        try:
                            savepoint.commit()
                        except sa_exc.ResourceClosedError:
                            # ingest()'s chunk/embed path calls session.commit()
                            # internally regardless of whether it owns the
                            # session (see e.g. embedding.py, chunking.py) —
                            # that's a *full* commit, which ends our SAVEPOINT
                            # as a side effect. We only reach this line after
                            # the try body above returned normally (no
                            # exception), so the work already succeeded and
                            # was already committed; there's nothing left to
                            # commit, and it isn't an error.
                            pass
                    except Exception:
                        # If the failure already invalidated the session (e.g.
                        # something inside add_document()/ingest() called a
                        # plain session.rollback() of its own before this
                        # propagated), the savepoint may already be closed —
                        # rolling it back then raises its own "This
                        # transaction is closed" error that would otherwise
                        # replace and hide the real one below.
                        try:
                            savepoint.rollback()
                        except Exception:
                            pass
                        raise

                    parsed += 1
                    logger.debug(f"Successfully parsed raw document {raw_doc_id}")

                except FileNotFoundError as e:
                    # For marker-preloaded, this means Marker output doesn't exist
                    # Skip this document and don't retry
                    skipped += 1
                    logger.debug(f"Skipping raw document {raw_doc_id}: {e}")
                    continue
                except Exception as e:
                    errors += 1
                    logger.error(f"Error parsing raw document {raw_doc_id}: {e}", exc_info=True)
                    continue
            # Commit here (via the `with` block exiting) — releases the FOR
            # UPDATE locks only after this whole batch is parsed and all
            # Document rows are visible to other workers.

    if not target_ids:
        logger.info(f"No unparsed raw documents found{' for source_id: ' + source_id if source_id else ''}")

    logger.info(
        f"Parse complete: {parsed} parsed, {skipped} skipped, {errors} errors"
    )

    return {
        "total_raw": len(target_ids),
        "parsed": parsed,
        "skipped": skipped,
        "errors": errors,
        "document_ids": document_ids,
    }


def _parse_all_from_stored(
    source_id: Optional[str] = None,
    doc_ids: Optional[List[str]] = None,
    empty_only: bool = False,
    dry_run: bool = False,
    generate_summary: bool = True,
    chunk_and_embed: bool = True,
    batch_size: Optional[int] = None,
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    """Rebuild documents from their stored parser output, in parallel-safe batches.

    Unlike the rest of parse_all(), this is rooted at Document, not RawDocument
    — OUTER JOINed to RawDocument only for the file path, since a document
    whose raw file is gone (or was never linked) is still reachable here. That
    outer join is also why the lock below is scoped explicitly to `of=Document`:
    Postgres refuses FOR UPDATE on the nullable side of an outer join, and
    RawDocument is exactly that side.

    Reuses parser_output, so it cannot change what the parser saw, only how
    the text is rendered from it. No re-parse, no GPU, no LLM calls for the
    text itself — summary and chunks are still regenerated so they can't drift
    from the rebuilt text.
    """
    from .db_models import RawDocument
    from ..config import get_batch_config

    batch_size = batch_size or get_batch_config()['parse_batch_size']

    def _build_query(session):
        query = (
            session.query(Document, RawDocument.file_path)
            .outerjoin(RawDocument, Document.raw_document_id == RawDocument.id)
            .filter(Document.doc_type == "text")
        )
        if source_id:
            query = query.filter(Document.source_id == source_id)
        if doc_ids:
            query = query.filter(Document.doc_id.in_(doc_ids))
        if empty_only:
            from sqlalchemy import func
            query = query.filter(func.coalesce(Document.text, "") == "")
        return query

    if dry_run:
        with get_db_session() as session:
            query = _build_query(session)
            if limit is not None:
                query = query.limit(limit)
            targets = [
                {
                    "id": doc.id,
                    "source_id": doc.source_id,
                    "doc_id": doc.doc_id,
                    "text_len": len(doc.text or ""),
                    "file_path": file_path,
                }
                for doc, file_path in query.all()
            ]
        return {"dry_run": True, "targets": targets, "total": len(targets)}

    parsed = 0
    skipped = 0
    errors = 0
    document_ids = []

    # Snapshot the target ids once, up front — rebuilding a document's text
    # doesn't remove it from this query (doc_type stays "text"; empty_only is
    # the only predicate a rebuild could flip, and only when set), so
    # re-running the same open-ended query every batch iteration could loop
    # forever. A fixed id list walked once is correct regardless.
    with get_db_session() as session:
        id_query = _build_query(session).with_entities(Document.id)
        if limit is not None:
            id_query = id_query.limit(limit)
        target_ids = [row[0] for row in id_query.all()]

    if target_ids:
        logger.info(f"Rebuilding {len(target_ids)} document(s) in batches of {batch_size}")

    for batch_start in range(0, len(target_ids), batch_size):
        batch_ids = target_ids[batch_start:batch_start + batch_size]
        with get_db_session(auto_expunge=False) as session:
            # `of=Document` is required: Postgres refuses FOR UPDATE on the
            # nullable side of an outer join (RawDocument here), so the lock
            # must be scoped explicitly to Document.
            rows = (
                session.query(Document, RawDocument.file_path)
                .outerjoin(RawDocument, Document.raw_document_id == RawDocument.id)
                .filter(Document.id.in_(batch_ids))
                .with_for_update(skip_locked=True, of=Document)
                .all()
            )

            if not rows:
                continue

            batch_num = batch_start // batch_size + 1
            for doc, _file_path in tqdm(rows, desc=f"Rebuilding documents (batch {batch_num})", unit="doc"):
                try:
                    text = _rebuild_text_from_parser_output(doc, session)
                    if text is None:
                        errors += 1
                        logger.error(
                            f"No DoclingDocument parser_output to rebuild {doc.id} from "
                            "— re-parse from the raw file instead (drop from_stored)"
                        )
                        continue

                    stale_chunk_ids = _chunk_ids_for(doc.id, session) if chunk_and_embed else []
                    doc.text = text
                    session.flush()

                    if generate_summary:
                        doc.generate_summary(
                            include_title=True, include_gist=True, include_summary=True,
                        )

                    if chunk_and_embed:
                        _delete_chunks(stale_chunk_ids, session)
                        doc.chunk_and_embed()
                        if generate_summary and doc.summary:
                            doc.chunk_and_embed(chunk_strategy="summary")

                    document_ids.append(doc.id)
                    parsed += 1

                except Exception as e:
                    errors += 1
                    logger.error(f"Error rebuilding document {doc.id}: {e}", exc_info=True)
                    continue
            # Commit here (via the `with` block exiting) — releases the lock
            # on this batch once it's fully rebuilt.

    if not target_ids:
        logger.info(f"No matching documents found{' for source_id: ' + source_id if source_id else ''}")

    logger.info(
        f"Rebuild complete: {parsed} rebuilt, {skipped} skipped, {errors} errors"
    )

    return {
        "total_raw": len(target_ids),
        "parsed": parsed,
        "skipped": skipped,
        "errors": errors,
        "document_ids": document_ids,
    }


def chunk_and_embed_all(
    source_id: str,
    chunk_strategy: Optional[str] = None,
    chunk_config: Optional[Dict[str, Any]] = None,
    include_images: bool = True,
    include_tables: bool = True,
    embedding_name: Optional[str] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    parser_name: Optional[str] = None,
    force: bool = False,
    max_text_chars: Optional[int] = None,
) -> Dict[str, Any]:
    """Chunk and embed all documents for a source_id that don't have chunks yet.

    Find documents without chunks, then chunks and embeds them.
    Assumes that if chunks exist, they are already embedded.

    Args:
        source_id: Source identifier to process documents for
        chunk_strategy: Optional chunking strategy ("tokens" or "slide" or "summary"). If None, uses default.
        chunk_config: Optional chunking configuration dict. Supports:
                     - prepend_gist: If False, don't prepend gist (default: True)
                     - prepend_section_path: If False, don't prepend section path (default: True)
                     - chunk_size: Token chunk size (for tokens/slide strategies)
                     - chunk_overlap: Token overlap (for tokens/slide strategies)
        include_images: If True, also process image documents using "image" strategy (default: True)
        include_tables: If True, also process table documents using "table" strategy (default: True)
        embedding_name: Optional short name for embedding config (e.g., "openai-small").
                       If provided, overrides provider/model.
        provider: Optional embedding provider (e.g., "openai", "voyage")
        model: Optional embedding model (e.g., "text-embedding-3-small")
        parser_name: Optional parser ID to filter documents by (e.g., "marker", "nougat", "docling").
        max_text_chars: If set, documents whose extracted text is longer than
            this are left in the backlog rather than processed this call —
            lets a routine/cron sweep skip the corpus's few giant documents
            (e.g. financial spreadsheets that run 10k+ chunks each and can
            dominate run time on their own) while a separate, less frequent
            pass handles them without a time budget.

    Returns:
        Dictionary with:
        - processed: Number of text documents processed
        - chunked: Number of text documents that were chunked and embedded
        - skipped: Number of text documents skipped (no text or already had chunks)
        - errors: Number of text documents that failed
        - oversized_skipped: Number of text documents left in the backlog because
          their text exceeded max_text_chars (0 if max_text_chars is None)
        - image_processed: Number of image documents processed (if include_images=True)
        - image_chunked: Number of image documents chunked (if include_images=True)
        - image_skipped: Number of image documents skipped (if include_images=True)
        - image_errors: Number of image documents that failed (if include_images=True)
        - table_processed/table_chunked/table_skipped/table_errors: Same, for
          table documents (if include_tables=True)

    Example:
        ```python
        from kb_mcp.kb.tools import chunk_and_embed_all
        result = chunk_and_embed_all("inspire-hep")
        print(f"Processed {result['processed']} documents, chunked {result['chunked']}")
        print(f"Processed {result['image_processed']} images, chunked {result['image_chunked']}")
        ```
    """
    
    logger.info(f"Starting chunk_and_embed_all for source_id: {source_id}" + (f", parser_name: {parser_name}" if parser_name else ""))

    with get_db_session() as session:
        # Build query based on chunk strategy
        # For "summary" strategy, find documents with summaries but without summary chunks
        # For other strategies, find documents without any chunks
        query = session.query(Document).filter(
            Document.source_id == source_id,
            Document.text.isnot(None),
            Document.text != "",
            # Images and tables are single-record documents: the chunker
            # always stores their chunks under their own doc_type name
            # ("image"/"table"), never under the requested strategy, so the
            # backlog check below would never see them as done. They get
            # their own sweep (record_chunk_and_embed_all) instead.
            Document.doc_type.notin_(RECORD_DOC_TYPES),
        )

        oversized_skipped = 0
        if max_text_chars is not None:
            from sqlalchemy import func
            # An approximate count for the caller's benefit: how many
            # documents over the cap exist at all, not how many were
            # *actually* left in the backlog by this call (some may already
            # be fully chunked and would've been excluded below anyway).
            oversized_skipped = query.filter(func.length(Document.text) > max_text_chars).count()
            query = query.filter(func.length(Document.text) <= max_text_chars)

        if parser_name is not None:
            query = query.filter(Document.parser_id == parser_name)
        
        # Determine the actual strategy name that will be created
        chunk_strategy = chunk_strategy or get_embedding_config()['chunk_strategy']
        # Resolved (stored) name, e.g. summary -> summary_256. The request
        # keeps the bare name; only what lands in the DB carries the window.
        strategy_full_name = resolve_strategy_name(chunk_strategy, chunk_config)

        if chunk_strategy == "summary":
            # For summary strategy: only documents that have a summary at all
            from sqlalchemy import and_
            query = query.filter(
                Document.summary.isnot(None),
                Document.summary != ""
            )
            if not force:
                # LEFT JOIN to find documents without summary chunks.
                # Gated on `force` like the branch below: without the gate a
                # document that already has a summary chunk is invisible here,
                # so `force=True` was silently a no-op and re-chunking existing
                # summaries — after a chunker or embedding-window change —
                # was impossible.
                query = query.outerjoin(
                    Chunk,
                    and_(
                        Document.id == Chunk.document_id,
                        Chunk.chunk_strategy == strategy_full_name
                    )
                ).filter(Chunk.id.is_(None))
        else:
            if not force:
                # For other strategies: find documents without chunks of this specific strategy
                # This allows creating multiple strategies for the same documents (e.g., tokens and tokens_no_gist)
                from sqlalchemy import and_
                accepted_names = {strategy_full_name}
                if chunk_strategy == "section":
                    # A document with no DoclingDocument parser_output never
                    # takes the section walker (see chunking.py's
                    # `use_section_walker` branch) — it falls back to the
                    # plain token chunker and its chunks get stored under
                    # the *tokens* window name, never `section_*`. Checking
                    # only for `section_*` here made every such document
                    # (non-PDF/DOCX/PPTX/HTML sources: xlsx, plain text, ...)
                    # look permanently un-chunked: this backlog query would
                    # find it, and chunk_and_embed_all would re-chunk and
                    # re-embed it, on *every single call* forever — for the
                    # giant financial spreadsheets (11k+ chunks each) that
                    # was minutes of wasted work per document, every run.
                    # Accept the fallback name too, as evidence the document
                    # already has current chunks (whichever path produced
                    # them). Trade-off: a document that later gains Docling
                    # output after previously falling back stays on its
                    # stale token chunks until a deliberate `force=True`
                    # re-chunk — same lever already used to redo any
                    # already-chunked document on purpose.
                    accepted_names.add(resolve_strategy_name("tokens", chunk_config))
                query = query.outerjoin(
                    Chunk,
                    and_(
                        Document.id == Chunk.document_id,
                        Chunk.chunk_strategy.in_(accepted_names)
                    )
                ).filter(Chunk.id.is_(None))
        
        documents = query.all()

        processed = 0
        chunked = 0
        skipped = 0
        errors = 0

        # No early return when the text backlog is empty: the image/table
        # sweeps below still need to run.
        if not documents:
            logger.info(f"No documents found for source_id: {source_id}" + (f", parser_name: {parser_name}" if parser_name else "") + " that need chunking")
        else:
            logger.info(f"Found {len(documents)} document(s) for source_id: {source_id}" + (f", parser_name: {parser_name}" if parser_name else "") + " that need chunking")

        # Use tqdm progress bar for better user experience
        for doc in tqdm(documents, desc="Chunking and embedding", unit="doc"):
            try:
                processed += 1

                # Drop existing chunks for this strategy if force mode
                if force:
                    dropped = doc.drop_chunks(chunk_strategy=strategy_full_name)
                    if dropped:
                        logger.debug(f"Dropped {dropped} existing chunks for document {doc.id}")

                # Chunk and embed the document using the document method
                logger.debug(f"Chunking and embedding document {doc.id} ({doc.doc_id or doc.id})")
                chunks = doc.chunk_and_embed(
                    chunk_strategy=chunk_strategy,
                    chunk_config=chunk_config,
                    embedding_name=embedding_name,
                    provider=provider,
                    model=model,
                )

                if chunks:
                    chunked += 1
                    logger.debug(f"Successfully chunked and embedded document {doc.id} ({len(chunks)} chunks)")
                else:
                    skipped += 1
                    logger.warning(f"No chunks created for document {doc.id}")

            except Exception as e:
                errors += 1
                logger.error(f"Error processing document {doc.id}: {e}", exc_info=True)
                continue

    result = {
        "processed": processed,
        "chunked": chunked,
        "skipped": skipped,
        "errors": errors,
        "oversized_skipped": oversized_skipped,
    }

    # Optionally process the single-record document types
    for doc_type, include in (("image", include_images), ("table", include_tables)):
        if not include:
            continue
        logger.info(f"Processing {doc_type} documents for source_id: {source_id}")
        record_result = record_chunk_and_embed_all(
            source_id=source_id,
            doc_type=doc_type,
            embedding_name=embedding_name,
            provider=provider,
            model=model,
        )
        for key in ("processed", "chunked", "skipped", "errors"):
            result[f"{doc_type}_{key}"] = record_result[key]

    log_msg = (
        f"Completed chunk_and_embed_all for source_id: {source_id}. "
        f"Text docs - Processed: {processed}, Chunked: {chunked}, Skipped: {skipped}, Errors: {errors}"
    )
    if max_text_chars is not None:
        log_msg += f", Left in backlog (over {max_text_chars} chars): {oversized_skipped}"
    for doc_type in ("image", "table"):
        if f"{doc_type}_processed" in result:
            log_msg += (
                f". {doc_type.capitalize()} docs - Processed: {result[f'{doc_type}_processed']}, "
                f"Chunked: {result[f'{doc_type}_chunked']}, Skipped: {result[f'{doc_type}_skipped']}, "
                f"Errors: {result[f'{doc_type}_errors']}"
            )
    logger.info(log_msg)

    return result


def record_chunk_and_embed_all(
    source_id: str,
    doc_type: str,
    embedding_name: Optional[str] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    session: Optional[Any] = None,
) -> Dict[str, Any]:
    """Chunk and embed all single-record documents of one doc_type that don't have chunks yet.

    Image and table documents are self-contained records: the chunker stores
    each as one chunk (or a few, if the record is longer than the embedding
    window) under a strategy named after the doc_type itself. So "done" here
    simply means "has any chunk", with no strategy-name matching needed.

    Args:
        source_id: Source identifier to process documents for
        doc_type: One of RECORD_DOC_TYPES ("image" or "table")
        embedding_name: Optional short name for embedding config (e.g., "openai-small").
                       If provided, overrides provider/model.
        provider: Optional embedding provider (e.g., "openai", "voyage")
        model: Optional embedding model (e.g., "text-embedding-3-small")
        session: Optional database session. If None, creates a new session.

    Returns:
        Dictionary with:
        - processed: Number of documents processed
        - chunked: Number of documents that were chunked and embedded
        - skipped: Number of documents for which no chunks were created
        - errors: Number of documents that failed
    """
    if doc_type not in RECORD_DOC_TYPES:
        raise ValueError(f"doc_type must be one of {RECORD_DOC_TYPES}, got {doc_type!r}")

    logger.info(f"Starting record_chunk_and_embed_all for source_id: {source_id}, doc_type: {doc_type}")

    with get_db_session(session) as session:
        # Find documents of this type without chunks using LEFT JOIN
        query = session.query(Document).filter(
            Document.source_id == source_id,
            Document.doc_type == doc_type,
            Document.text.isnot(None),
            Document.text != ""
        ).outerjoin(Chunk, Document.id == Chunk.document_id).filter(Chunk.id.is_(None))
        if doc_type == "image":
            # Decorative images (logos, template graphics) keep their record
            # but are never embedded: see kb_mcp.parser.boilerplate.
            query = query.filter(Document.meta["boilerplate"].astext.is_(None))

        documents = query.all()

        if not documents:
            logger.info(f"No {doc_type} documents found for source_id: {source_id} that need chunking")
            return {
                "processed": 0,
                "chunked": 0,
                "skipped": 0,
                "errors": 0,
            }

        logger.info(f"Found {len(documents)} {doc_type} document(s) for source_id: {source_id} that need chunking")

        processed = 0
        chunked = 0
        skipped = 0
        errors = 0

        for doc in documents:
            try:
                processed += 1

                logger.debug(f"Chunking and embedding {doc_type} document {doc.id} ({doc.doc_id or doc.id})")
                chunks = doc.chunk_and_embed(
                    chunk_strategy=doc_type,
                    embedding_name=embedding_name,
                    provider=provider,
                    model=model,
                )

                if chunks:
                    chunked += 1
                    logger.debug(f"Successfully chunked and embedded {doc_type} document {doc.id}")
                else:
                    skipped += 1
                    logger.warning(f"No chunks created for {doc_type} document {doc.id}")

            except Exception as e:
                errors += 1
                logger.error(f"Error processing {doc_type} document {doc.id}: {e}", exc_info=True)
                continue

        result = {
            "processed": processed,
            "chunked": chunked,
            "skipped": skipped,
            "errors": errors,
        }

        logger.info(
            f"Completed record_chunk_and_embed_all for source_id: {source_id}, doc_type: {doc_type}. "
            f"Processed: {processed}, Chunked: {chunked}, Skipped: {skipped}, Errors: {errors}"
        )

        return result


def image_chunk_and_embed_all(
    source_id: str,
    embedding_name: Optional[str] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    session: Optional[Any] = None,
) -> Dict[str, Any]:
    """Chunk and embed all image documents for a source_id that don't have chunks yet.

    Thin wrapper around record_chunk_and_embed_all(doc_type="image"); see there.
    """
    return record_chunk_and_embed_all(
        source_id=source_id,
        doc_type="image",
        embedding_name=embedding_name,
        provider=provider,
        model=model,
        session=session,
    )


def embed_all(
    source_id: Optional[str] = None,
    chunk_strategy: Optional[str] = None,
    embedding_name: Optional[str] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
) -> Dict[str, Any]:
    """Generate embeddings for all chunks that don't have them yet.

    Finds chunks (optionally filtered by source_id and/or chunk_strategy) that don't have
    embeddings for the specified embedding config, and generates embeddings for them.

    This is useful for:

    - Embedding chunks that were created without embeddings (e.g. from a new importer)
    - Re-embedding existing chunks with a different embedding model
    

    Args:
        source_id: Optional source identifier to filter chunks. If None, processes all sources.
        chunk_strategy: Optional chunking strategy to filter ("tokens", "slide", "summary", "image").
                       If None, processes chunks from all strategies.
        embedding_name: Optional short name for embedding config (e.g., "openai-small").
                       If provided, overrides provider/model.
        provider: Optional embedding provider (e.g., "openai", "sentence-transformers")
        model: Optional embedding model (e.g., "text-embedding-3-small")

    Returns:
        Dictionary with:
        - total_chunks: Total number of chunks found matching filters
        - embedded: Number of chunks that were embedded
        - errors: Number of chunks that failed

    Example:
        ```python
        from kb_mcp.kb.tools import embed_all

        # Embed all chunks from a source with default embedding model
        result = embed_all(source_id="inspire-hep")

        # Embed all summary chunks across all sources with a specific model
        result = embed_all(chunk_strategy="summary", provider="openai", model="text-embedding-3-large")

        # Re-embed everything with a different embedding model
        result = embed_all(provider="sentence-transformers", model="all-MiniLM-L6-v2")

        print(f"Embedded {result['embedded']} of {result['total_chunks']} chunks")
        ```
    """
    from .embedding import embed_chunks

    logger.info(
        f"Starting embed_all - source_id: {source_id or 'all'}, "
        f"chunk_strategy: {chunk_strategy or 'all'}"
    )

    with get_db_session() as session:
        # Build base query to find chunks
        query = session.query(Chunk)

        # Filter by source_id if provided
        if source_id:
            query = query.join(Document).filter(Document.source_id == source_id)

        # Filter by chunk_strategy if provided
        if chunk_strategy:
            query = query.filter(Chunk.chunk_strategy == chunk_strategy)

        # Get embedding table if config exists
        embedding_table = get_embedding_table(
            session,
            embedding_name=embedding_name,
            provider=provider,
            model=model
        )

        if embedding_table is not None:
            # Handle bootstrap case where config exists but table was never created.
            inspector = sqlalchemy_inspect(session.bind)
            if embedding_table.name not in inspector.get_table_names():
                logger.info(
                    f"Embedding table '{embedding_table.name}' missing; creating it now"
                )
                embedding_table.create(bind=session.bind, checkfirst=True)

            # Do LEFT JOIN to find chunks without embeddings
            query = query.outerjoin(
                embedding_table,
                Chunk.id == embedding_table.c.chunk_id
            ).filter(embedding_table.c.chunk_id.is_(None))
        else:
            # Config doesn't exist - all chunks need embedding
            logger.info(
                "Embedding config doesn't exist yet - all matching chunks will be embedded"
            )

        # Get all chunks that need embedding
        chunks = query.all()

        if not chunks:
            logger.info(
                f"No chunks found that need embedding - source_id: {source_id or 'all'}, "
                f"chunk_strategy: {chunk_strategy or 'all'}"
            )
            return {
                "total_chunks": 0,
                "embedded": 0,
                "errors": 0,
            }

        total_chunks = len(chunks)
        logger.info(f"Found {total_chunks} chunk(s) to embed")

        # Group chunks by document
        from collections import defaultdict
        chunks_by_doc = defaultdict(list)
        for chunk in chunks:
            chunks_by_doc[chunk.document_id].append(chunk)

        num_documents = len(chunks_by_doc)
        logger.info(f"Chunks belong to {num_documents} document(s)")

        # Embed chunks document by document with progress bar
        # This allows us to create proper logs per document
        from tqdm import tqdm
        import time
        import socket

        embedded = 0
        errors = 0

        # Progress bar shows chunks, not documents
        with tqdm(total=total_chunks, desc="Embedding chunks", unit="chunk") as pbar:
            for doc_id, doc_chunks in chunks_by_doc.items():
                try:
                    from .embedding.db_models import ChunkEmbeddingLog

                    embed_start = time.time()
                    embed_chunks(
                        doc_chunks,
                        embedding_name=embedding_name,
                        provider=provider,
                        model=model,
                        session=session,
                    )
                    embed_time = time.time() - embed_start

                    # Create log entry for this document
                    # Get embedding config name for logging
                    from .embedding.utils import get_embedder
                    embedder = get_embedder(
                        embedding_name=embedding_name,
                        provider=provider,
                        model=model,
                        session=session
                    )
                    config_name = embedder._generate_short_name()

                    hostname = socket.gethostname()
                    log_entry = ChunkEmbeddingLog(
                        document_id=doc_id,
                        chunking_time_seconds=0.0,  # Only embedding, not chunking
                        embedding_time_seconds=round(embed_time, 3),
                        total_time_seconds=round(embed_time, 3),
                        num_chunks=len(doc_chunks),
                        num_embeddings=len(doc_chunks),
                        chunk_strategy=doc_chunks[0].chunk_strategy if doc_chunks else chunk_strategy,
                        embedding_name=config_name,
                        hostname=hostname,
                    )
                    session.add(log_entry)
                    session.commit()

                    embedded += len(doc_chunks)
                    pbar.update(len(doc_chunks))
                except Exception as e:
                    errors += len(doc_chunks)
                    logger.error(f"Error embedding document {doc_id}: {e}")
                    pbar.update(len(doc_chunks))

        logger.info(f"Successfully embedded {embedded} chunks from {num_documents} documents")

    result = {
        "total_chunks": total_chunks,
        "embedded": embedded,
        "errors": errors,
    }

    logger.info(
        f"Completed embed_all - Embedded: {embedded}, Errors: {errors} "
        f"(out of {total_chunks} chunks)"
    )

    return result


def summarize_all(
    source_id: str,
    model: Optional[str] = None,
    create_summary_chunk: bool = True,
    embed_summary_chunk: bool = False,
    embedding_name: Optional[str] = None,
    embedding_provider: Optional[str] = None,
    embedding_model: Optional[str] = None,
    parser_name: Optional[str] = None,
    batch_size: int = 10,
    doc_types: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Generate summaries for all documents from a source that don't have them yet.

    Finds documents without summaries and generates title, gist, and summary.
    Optionally creates a summary chunk and embeds it.

    Args:
        source_id: Source identifier to process documents for
        model: Optional model name for summary generation (overrides SUMMARY_MODEL env var)
        create_summary_chunk: Whether to create a chunk with strategy="summary" (default: True)
        embed_summary_chunk: Whether to embed the summary chunk (requires create_summary_chunk=True, default: False)
        embedding_name: Optional embedding name for summary chunk (used if embed_summary_chunk=True)
        embedding_provider: Optional embedding provider (used if embed_summary_chunk=True and embedding_name not provided)
        embedding_model: Optional embedding model (used if embed_summary_chunk=True and embedding_name not provided)
        parser_name: Optional parser ID to filter documents by (e.g., "marker", "nougat", "docling").
        batch_size: Commit summaries to the DB every N documents (default: 10).
        doc_types: Optional list of doc_types to summarise. Default ``["text"]`` —
            i.e., only the parent text doc per PDF/PPTX, not its table
            children. Pass ``None`` plus an explicit override to include
            structural records (e.g., ``["text", "table"]``) — at
            production scale this can be many more LLM calls. ``"image"`` records
            are always excluded (their description already lives in ``text``).

    Returns:
        Dictionary with:
        - processed: Number of documents processed
        - summarized: Number of documents that got summaries
        - chunked: Number of summary chunks created (if create_summary_chunk=True)
        - embedded: Number of summary chunks embedded (if embed_summary_chunk=True)
        - skipped: Number of documents skipped (no text)
        - errors: Number of documents that failed

    Example:
        ```python
        from kb_mcp.kb.tools import summarize_all
        # Default: only doc_type='text' parents
        result = summarize_all("inspire-hep", create_summary_chunk=True)
        print(f"Summarized {result['summarized']} documents, created {result['chunked']} chunks")

        # Include table records too (heavy)
        result = summarize_all("inspire-hep", doc_types=["text", "table"])
        ```
    """
    # Summary module availability is checked by doc.generate_summary()

    if doc_types is None:
        doc_types = ["text"]

    logger.info(
        f"Starting summarize_all for source_id={source_id} doc_types={doc_types}"
        + (f", parser_name={parser_name}" if parser_name else "")
    )

    with get_db_session() as session:
        # Find documents without summaries
        # Image documents always excluded — their description lives in `text`.
        from sqlalchemy import or_
        query = session.query(Document).filter(
            Document.source_id == source_id,
            Document.text.isnot(None),
            Document.text != "",
            or_(
                Document.summary.is_(None),
                Document.summary == ""
            ),  # No summary yet (None or empty string)
            Document.doc_type != "image",
            Document.doc_type.in_(doc_types),
        )

        if parser_name is not None:
            query = query.filter(Document.parser_id == parser_name)

        documents = query.all()

        if not documents:
            logger.info(f"No documents found for source_id: {source_id}" + (f", parser_name: {parser_name}" if parser_name else "") + " that need summarization")
            return {
                "processed": 0,
                "summarized": 0,
                "chunked": 0,
                "embedded": 0,
                "skipped": 0,
                "errors": 0,
            }

        logger.info(f"Found {len(documents)} document(s) for source_id: {source_id} that need summarization")

        processed = 0
        summarized = 0
        chunked = 0
        embedded = 0
        skipped = 0
        errors = 0

        # Use tqdm progress bar for better user experience
        for doc in tqdm(documents, desc="Summarizing documents", unit="doc"):
            try:
                processed += 1

                # Generate summary using the document method
                logger.debug(f"Generating summary for document {doc.id} ({doc.doc_id or doc.id})")
                doc.generate_summary(
                    include_title=True,
                    include_gist=True,
                    include_summary=True,
                    model=model,
                )

                summarized += 1
                if summarized % batch_size == 0:
                    session.commit()
                    logger.debug(f"Committed batch of {batch_size} summaries")
                logger.debug(f"Successfully generated summary for document {doc.id}")

                # Optionally create summary chunk
                if create_summary_chunk and doc.summary:
                    logger.debug(f"Creating summary chunk for document {doc.id}")

                    if embed_summary_chunk:
                        # Create and embed the summary chunk using the document method
                        chunks = doc.chunk_and_embed(
                            chunk_strategy="summary",
                            embedding_name=embedding_name,
                            provider=embedding_provider,
                            model=embedding_model,
                        )
                        if chunks:
                            chunked += 1
                            embedded += 1
                            logger.debug(f"Created and embedded summary chunk for document {doc.id}")
                    else:
                        # Just create the chunk without embedding
                        chunks = doc.chunk(chunk_strategy="summary")
                        if chunks:
                            chunked += 1
                            logger.debug(f"Created summary chunk for document {doc.id}")

            except Exception as e:
                errors += 1
                logger.error(f"Error processing document {doc.id}: {e}", exc_info=True)
                session.rollback()
                continue

    result = {
        "processed": processed,
        "summarized": summarized,
        "chunked": chunked,
        "embedded": embedded,
        "skipped": skipped,
        "errors": errors,
    }

    logger.info(
        f"Completed summarize_all for source_id: {source_id}. "
        f"Processed: {processed}, Summarized: {summarized}, "
        f"Chunked: {chunked}, Embedded: {embedded}, Errors: {errors}"
    )

    return result


def _build_visibility_current_upsert(
    raw_document_id: str,
    group_name: str,
    visible_search: bool,
    visible_get: bool,
    reason: Optional[str],
    decision_id: str,
    decision_seq: int,
):
    """Build the ON CONFLICT upsert into document_visibility_current for one decision.

    Pulled out of `record_visibility_decision` as a pure function (takes the
    already-flushed decision's id/seq as plain values, builds no session) so
    the statement shape — in particular the ordering guard in `where=` — can
    be compiled and inspected without a database. See
    `DocumentVisibilityCurrent`'s docstring for why the guard compares `seq`
    rather than merging toward the more restrictive value.
    """
    from sqlalchemy import func
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    upsert = pg_insert(DocumentVisibilityCurrent).values(
        raw_document_id=raw_document_id,
        group_name=group_name,
        visible_search=visible_search,
        visible_get=visible_get,
        reason=reason,
        decision_id=decision_id,
        decision_seq=decision_seq,
    )
    return upsert.on_conflict_do_update(
        index_elements=[
            DocumentVisibilityCurrent.raw_document_id,
            DocumentVisibilityCurrent.group_name,
        ],
        set_={
            "visible_search": upsert.excluded.visible_search,
            "visible_get": upsert.excluded.visible_get,
            "reason": upsert.excluded.reason,
            "decision_id": upsert.excluded.decision_id,
            "decision_seq": upsert.excluded.decision_seq,
            "updated_time": func.now(),
        },
        where=(
            DocumentVisibilityCurrent.decision_seq.is_(None)
            | (DocumentVisibilityCurrent.decision_seq < upsert.excluded.decision_seq)
        ),
    )


def record_visibility_decision(
    raw_document_id: str,
    visible_search: bool = True,
    visible_get: bool = True,
    reason: Optional[str] = None,
    group_name: str = DOCUMENT_VISIBILITY_DEFAULT_GROUP,
    run_id: Optional[str] = None,
    model: Optional[str] = None,
    meta: Optional[Dict[str, Any]] = None,
    session=None,
) -> Dict[str, Any]:
    """Record a document visibility decision and resolve it into the current-state table.

    Inserts an immutable row into `document_visibility_decisions`, then upserts
    `document_visibility_current` for (raw_document_id, group_name) — but only
    if this decision is newer than whatever currently holds that key. "Newer"
    is decided by the decision's DB-assigned `seq`, not wall-clock time, so a
    decision that was issued earlier can't clobber one issued later just
    because its transaction happened to commit second (see
    `DocumentVisibilityDecision.seq`).

    No row in either table means "visible" (see `DocumentVisibilityDecision`'s
    docstring) — pass explicit True values to record that a document was
    reviewed and confirmed visible (stops a sweep from re-flagging it), or
    False to hide it.

    Args:
        raw_document_id: The documents_raw.id this decision covers.
        visible_search: Whether matching documents may appear in search results.
        visible_get: Whether matching documents may be fetched directly (e.g. `kb get`).
        reason: Free-text reason for this decision.
        group_name: Which group this applies to (default: everyone).
        run_id: The document_visibility_runs.id that produced this decision, if any.
        model: LLM model used, if this decision was LLM-assisted.
        meta: Additional metadata to store on the decision row.
        session: Optional existing session to write within.

    Returns:
        Dictionary with the new decision's `decision_id` / `seq`, and
        `applied` (False means a decision with a higher `seq` already held
        that key, so this one lost the race and left current state alone —
        the decision row itself is still recorded either way).
    """
    with get_db_session(session) as session:
        decision = DocumentVisibilityDecision(
            raw_document_id=raw_document_id,
            group_name=group_name,
            visible_search=visible_search,
            visible_get=visible_get,
            reason=reason,
            run_id=run_id,
            model=model,
            meta=meta or {},
        )
        session.add(decision)
        session.flush()  # assigns decision.id / decision.seq via the DB sequence

        upsert = _build_visibility_current_upsert(
            raw_document_id=raw_document_id,
            group_name=group_name,
            visible_search=visible_search,
            visible_get=visible_get,
            reason=reason,
            decision_id=decision.id,
            decision_seq=decision.seq,
        )
        result = session.execute(upsert)

        return {
            "decision_id": decision.id,
            "seq": decision.seq,
            "applied": result.rowcount > 0,
        }


SPREADSHEET_SOURCE_TYPES = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-excel",
    "application/csv",
    "text/csv",
)


def _rule_oversized_spreadsheet(
    session,
    *,
    source_id: Optional[str] = None,
    max_chars: int = 500_000,
    hide_get: bool = False,
) -> List[Dict[str, Any]]:
    """Spreadsheet raw documents whose longest parsed text exceeds max_chars.

    The default matches the DocDB cron job's --max-embed-chars: these are
    the financial spreadsheets (up to ~13M chars) it never chunks, which
    otherwise reach search through their summary chunk alone. Limited to
    spreadsheet source types on purpose -- the long PDFs above the same
    size are real reports. Hidden from search; kb_get can still fetch them
    unless hide_get.
    """
    from sqlalchemy import func

    longest = func.max(func.length(Document.text)).label("chars")
    query = (
        session.query(Document.raw_document_id, Document.source_id, Document.source_type, longest)
        .filter(
            Document.raw_document_id.isnot(None),
            Document.source_type.in_(SPREADSHEET_SOURCE_TYPES),
        )
        .group_by(Document.raw_document_id, Document.source_id, Document.source_type)
        .having(longest > max_chars)
    )
    if source_id:
        query = query.filter(Document.source_id == source_id)

    return [
        {
            "raw_document_id": raw_id,
            "visible_search": False,
            "visible_get": not hide_get,
            "reason": f"oversized spreadsheet: {chars:,} chars > {max_chars:,}",
            "meta": {"rule": "oversized-spreadsheet", "chars": chars, "max_chars": max_chars,
                     "source_type": source_type},
        }
        for raw_id, _source, source_type, chars in query.all()
    ]


# Built-in rules. The name-based ones (e.g. Mu2e's `cost-report`) are
# configured per deployment in a TOML file: see kb.visibility_rules.
VISIBILITY_RULES = {
    "oversized-spreadsheet": _rule_oversized_spreadsheet,
}


def available_visibility_rules() -> Dict[str, Any]:
    """Every rule a sweep can run: the built-in ones plus the configured ones.

    A configured rule must not shadow a built-in one; the built-in wins and a
    warning is logged.
    """
    from .visibility_rules import load_rules

    rules: Dict[str, Any] = dict(VISIBILITY_RULES)
    for name, rule in load_rules().items():
        if name in rules:
            logger.warning(f"visibility rule {name!r} is built in; the configured one is ignored")
            continue
        rules[name] = rule.select
    return rules


def _already_decided(session, raw_document_ids, group_name: str) -> set:
    """Raw documents with any decision for this group, either polarity.

    A sweep never re-litigates a document once someone (or an earlier sweep)
    has decided -- including an explicit `show`, which is how a reviewed
    document stays visible.
    """
    if not raw_document_ids:
        return set()
    rows = (
        session.query(DocumentVisibilityDecision.raw_document_id, DocumentVisibilityDecision.meta)
        .filter(
            DocumentVisibilityDecision.raw_document_id.in_(list(raw_document_ids)),
            DocumentVisibilityDecision.group_name == group_name,
        )
        .all()
    )
    # The privacy pipeline's provisional decisions are not a review.
    return {raw for raw, meta in rows if (meta or {}).get("origin") not in AUTO_VISIBILITY_ORIGINS}


def visibility_sweep(
    rule: str,
    *,
    apply: bool = False,
    source_id: Optional[str] = None,
    limit: Optional[int] = None,
    group_name: str = DOCUMENT_VISIBILITY_DEFAULT_GROUP,
    rule_options: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run one visibility rule over the corpus; write its decisions only if `apply`.

    Without `apply` nothing is written -- not even a run row -- and the
    result lists what would change. With it, a DocumentVisibilityRun row
    records the run (status, counts, trigger, log path) and every decision
    points back to it through run_id.

    Returns a dict with `rule`, `applied`, `matched` (raw documents the rule
    selected), `already_decided` (skipped: they have a decision already),
    `decisions` (the ones written, or that would be), `errors`, `run_id`.
    """
    import os
    import socket
    from .db_models import DocumentVisibilityRun

    rules = available_visibility_rules()
    if rule not in rules:
        raise ValueError(f"unknown rule {rule!r}; available: {', '.join(sorted(rules))}")
    rule_options = rule_options or {}

    with get_db_session() as session:
        matched = rules[rule](session, source_id=source_id, **rule_options)
        decided = _already_decided(session, {m["raw_document_id"] for m in matched}, group_name)
    pending = [m for m in matched if m["raw_document_id"] not in decided]
    if limit is not None:
        pending = pending[:limit]

    result: Dict[str, Any] = {
        "rule": rule,
        "applied": apply,
        "matched": len(matched),
        "already_decided": len(decided),
        "decisions": pending,
        "errors": [],
        "run_id": None,
    }
    if not apply:
        return result

    args = {"rule": rule, "source_id": source_id, "limit": limit, "group_name": group_name, **rule_options}
    with get_db_session() as session:
        run = DocumentVisibilityRun(
            hostname=socket.gethostname(),
            pid=os.getpid(),
            trigger=os.getenv("KB_RUN_TRIGGER") or "manual",
            log_path=os.getenv("KB_RUN_LOG"),
            args=args,
            documents_scanned=len(matched),
            already_decided_skipped=len(decided),
        )
        session.add(run)
        session.flush()
        run_id = run.id
    result["run_id"] = run_id

    hidden = visible = 0
    status = "success"
    try:
        # One transaction per decision: a failure loses that document only.
        for d in pending:
            try:
                record_visibility_decision(
                    d["raw_document_id"],
                    visible_search=d["visible_search"],
                    visible_get=d["visible_get"],
                    reason=d["reason"],
                    group_name=group_name,
                    run_id=run_id,
                    meta=d["meta"],
                )
            except Exception as e:  # noqa: BLE001 - recorded on the run, sweep continues
                logger.error(f"visibility sweep: {d['raw_document_id']}: {e}")
                result["errors"].append({"raw_document_id": d["raw_document_id"], "error": str(e)})
                continue
            if d["visible_search"] and d["visible_get"]:
                visible += 1
            else:
                hidden += 1
        if result["errors"]:
            status = "partial"
    except BaseException as e:
        status = "failed"
        with get_db_session() as session:
            session.query(DocumentVisibilityRun).filter_by(id=run_id).update({"error": str(e)})
        raise
    finally:
        from sqlalchemy import func
        with get_db_session() as session:
            session.query(DocumentVisibilityRun).filter_by(id=run_id).update({
                "status": status,
                "finished_time": func.now(),
                "newly_hidden": hidden,
                "newly_visible": visible,
                "errors": len(result["errors"]),
                "failures": result["errors"],
            })
    return result


def sensitivity_candidates(
    session,
    *,
    prompt_version: str,
    source_id: Optional[str] = None,
    max_chars: int = 500_000,
    document_ids: Optional[List[str]] = None,
    rescan: bool = False,
    only_unscanned: bool = False,
) -> Dict[str, Any]:
    """Text documents a sensitivity scan should read, without their text.

    Only doc_type "text": image descriptions and tables are already inline
    in their parent's text. Documents over `max_chars` (the giant
    spreadsheets, decided separately) and empty ones are left out, as are
    those already scanned successfully under `prompt_version` unless
    `rescan`. With `only_unscanned`, a successful scan under any prompt
    version counts (the import job's mode: new documents only). Returns {"candidates": [{"document_id", "raw_document_id",
    "chars"}], "already_scanned": int, "too_large": int}.
    """
    from sqlalchemy import func
    from .db_models import DocumentSensitivityScan

    chars = func.length(Document.text)
    query = session.query(Document.id, Document.raw_document_id, chars).filter(
        Document.doc_type == "text",
        Document.text.isnot(None),
        chars > 0,
    )
    if source_id:
        query = query.filter(Document.source_id == source_id)
    if document_ids:
        query = query.filter(Document.id.in_(list(document_ids)))
    rows = query.all()

    scanned = set()
    if not rescan:
        done = session.query(DocumentSensitivityScan.document_id).filter(DocumentSensitivityScan.status == "ok")
        if not only_unscanned:
            done = done.filter(DocumentSensitivityScan.prompt_version == prompt_version)
        scanned = {r[0] for r in done.distinct()}
    candidates, too_large, already = [], 0, 0
    for doc_id, raw_id, n in rows:
        if doc_id in scanned:
            already += 1
        elif n > max_chars:
            too_large += 1
        else:
            candidates.append({"document_id": doc_id, "raw_document_id": raw_id, "chars": n})
    return {"candidates": candidates, "already_scanned": already, "too_large": too_large}


def _scanned_text(title: Optional[str], summary: Optional[str], text: Optional[str]) -> str:
    """The text the privacy scan reads for a document: title, AI summary, then the text.

    Title and summary are shown to users (search results lead with the
    summary), and a summary paraphrases rather than quotes, so a span
    redaction of the text would not catch it: they are scanned with the text,
    and a finding's span is checked against this same composition.
    """
    header = [f"[Title] {title}"] if title else []
    if summary:
        header.append(f"[AI-generated summary] {summary}")
    return ("\n".join(header) + "\n\n[Document text]\n" if header else "") + (text or "")


def _scan_one_document(client, model: str, candidate: Dict[str, Any], run_id: str, scan_options: Dict[str, Any]):
    """Scan one document and write its DocumentSensitivityScan row (ok or error)."""
    from .db_models import DocumentSensitivityScan
    from ..privacy import sensitivity

    with get_db_session() as session:
        doc = session.get(Document, candidate["document_id"])
        title = doc.title or doc.title_gen
        text = _scanned_text(title, doc.summary, doc.text)
        label = f"{doc.source_id}/{doc.doc_id}"
        source_type = doc.source_type

    row = {
        "document_id": candidate["document_id"],
        "raw_document_id": candidate["raw_document_id"],
        "run_id": run_id,
        "prompt_version": sensitivity.PROMPT_VERSION,
        "model": model,
        "text_chars": len(text),
    }
    try:
        result = sensitivity.scan_text(
            client, model, text,
            title=title, source=label, source_type=source_type,
            document_id=candidate["document_id"],
            raw_document_id=candidate["raw_document_id"],
            **scan_options,
        )
        row.update(
            status="ok",
            windows=result["windows"],
            n_findings=len(result["findings"]),
            max_severity=sensitivity.max_severity(result["findings"]),
            findings=result["findings"],
            prompt_tokens=result["prompt_tokens"],
            completion_tokens=result["completion_tokens"],
            seconds=result["seconds"],
        )
    except Exception as e:  # noqa: BLE001 - recorded on the row, the scan continues
        logger.error(f"sensitivity scan: {label} ({candidate['document_id']}): {e}")
        row.update(status="error", error=f"{type(e).__name__}: {e}"[:2000], n_findings=0, findings=[])

    with get_db_session() as session:
        if row["status"] == "ok":
            # A success replaces earlier failed attempts for this version.
            session.query(DocumentSensitivityScan).filter_by(
                document_id=row["document_id"], prompt_version=row["prompt_version"], status="error",
            ).delete(synchronize_session=False)
        session.add(DocumentSensitivityScan(**row))
    row["label"] = label
    return row


def sensitivity_scan(
    *,
    model: Optional[str] = None,
    source_id: Optional[str] = None,
    document_ids: Optional[List[str]] = None,
    sample: Optional[int] = None,
    seed: int = 0,
    limit: Optional[int] = None,
    max_minutes: Optional[float] = None,
    concurrency: int = 8,
    max_chars: int = 500_000,
    window_chars: int = 24000,
    overlap_chars: int = 800,
    reasoning_effort: Optional[str] = "low",
    rescan: bool = False,
    only_unscanned: bool = False,
    allowed_hosts=None,
    progress=None,
) -> Dict[str, Any]:
    """Run the LLM sensitivity scan over text documents; findings go to review.

    Writes one DocumentSensitivityScan row per document and a
    DocumentVisibilityRun row for the run (args, status, counts, tokens).
    Hides nothing. Resumable: documents already scanned under the current
    prompt version are skipped, so a run stopped by `max_minutes`, `limit`
    or Ctrl-C continues where it left off next time.

    Args:
        model: LLM (default: PRIVACY_FILTER_MODEL, i.e. DEFAULT_LLM_MODEL).
        source_id / document_ids: Restrict the candidates.
        sample: Scan a random sample of this many candidates (`seed` fixes it).
        limit: Stop submitting after this many documents.
        max_minutes: Stop submitting after this long; documents in flight finish.
        concurrency: Parallel documents (each sends its windows in sequence).
        max_chars: Skip documents with more text than this.
        window_chars / overlap_chars / reasoning_effort: See sensitivity.scan_text.
        rescan: Scan documents again even if already scanned at this version.
        only_unscanned: Skip documents scanned under any prompt version.
        allowed_hosts: Endpoints document text may go to (default:
            sensitivity.DEFAULT_ALLOWED_HOSTS).
        progress: Optional callable(dict) called after every document.

    Returns:
        Dict with run_id, status, endpoint, model, selected, already_scanned,
        too_large, scanned, errors, by_severity, prompt_tokens,
        completion_tokens, seconds, stopped (why it stopped early, or None).
    """
    import os
    import random
    import socket
    import time
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
    from sqlalchemy import func
    from .db_models import DocumentVisibilityRun
    from ..config import get_llm_config
    from ..llm import get_openai_client
    from ..privacy import sensitivity

    from .database import init_db

    model = model or get_llm_config()["privacy_filter_model"]
    client = get_openai_client(model)
    endpoint = sensitivity.check_endpoint(
        client.base_url, allowed_hosts or sensitivity.DEFAULT_ALLOWED_HOSTS
    )

    init_db(create_tables=True)  # creates document_sensitivity_scans on first use
    with get_db_session() as session:
        selection = sensitivity_candidates(
            session,
            prompt_version=sensitivity.PROMPT_VERSION,
            source_id=source_id,
            max_chars=max_chars,
            document_ids=document_ids,
            rescan=rescan,
            only_unscanned=only_unscanned,
        )
    candidates = selection["candidates"]
    if sample is not None and sample < len(candidates):
        candidates = random.Random(seed).sample(candidates, sample)
    if limit is not None:
        candidates = candidates[:limit]

    args = {
        "rule": "sensitivity-scan", "model": model, "endpoint": endpoint,
        "prompt_version": sensitivity.PROMPT_VERSION, "source_id": source_id,
        "document_ids": document_ids, "sample": sample, "seed": seed, "limit": limit,
        "max_minutes": max_minutes, "concurrency": concurrency, "max_chars": max_chars,
        "window_chars": window_chars, "overlap_chars": overlap_chars,
        "reasoning_effort": reasoning_effort, "rescan": rescan, "only_unscanned": only_unscanned,
    }
    with get_db_session() as session:
        run = DocumentVisibilityRun(
            hostname=socket.gethostname(),
            pid=os.getpid(),
            trigger=os.getenv("KB_RUN_TRIGGER") or "manual",
            log_path=os.getenv("KB_RUN_LOG"),
            args=args,
            already_decided_skipped=selection["already_scanned"],
            meta={"kind": "sensitivity-scan"},
        )
        session.add(run)
        session.flush()
        run_id = run.id

    result: Dict[str, Any] = {
        "run_id": run_id, "status": "running", "endpoint": endpoint, "model": model,
        "prompt_version": sensitivity.PROMPT_VERSION,
        "selected": len(candidates), "already_scanned": selection["already_scanned"],
        "too_large": selection["too_large"], "scanned": 0, "errors": 0,
        "by_severity": {s: 0 for s in sensitivity.SEVERITIES},
        "prompt_tokens": 0, "completion_tokens": 0, "seconds": 0.0, "stopped": None,
    }
    scan_options = {
        "window_chars": window_chars, "overlap_chars": overlap_chars,
        "reasoning_effort": reasoning_effort,
    }
    start = time.time()
    deadline = start + max_minutes * 60 if max_minutes else None
    failures: List[Dict[str, str]] = []

    def collect(row):
        if row["status"] == "ok":
            result["scanned"] += 1
            result["prompt_tokens"] += row["prompt_tokens"] or 0
            result["completion_tokens"] += row["completion_tokens"] or 0
            if row["max_severity"]:
                result["by_severity"][row["max_severity"]] += 1
        else:
            result["errors"] += 1
            failures.append({"document_id": row["document_id"], "error": row["error"]})
        result["seconds"] = time.time() - start
        if progress:
            progress(dict(result, last=row))

    executor = ThreadPoolExecutor(max_workers=concurrency)
    pending = set()
    submitted: Dict[Any, str] = {}
    queue = iter(candidates)
    status = "failed"
    try:
        exhausted = False
        while True:
            while not exhausted and len(pending) < concurrency:
                if deadline and time.time() >= deadline:
                    result["stopped"] = f"time budget of {max_minutes} min reached"
                    exhausted = True
                    break
                candidate = next(queue, None)
                if candidate is None:
                    exhausted = True
                    break
                future = executor.submit(_scan_one_document, client, model, candidate, run_id, scan_options)
                submitted[future] = candidate["document_id"]
                pending.add(future)
            if not pending:
                break
            done, pending = wait(pending, timeout=30, return_when=FIRST_COMPLETED)
            for future in done:
                try:
                    row = future.result()
                except Exception as e:  # noqa: BLE001 - e.g. the DB write failed; counted, scan continues
                    logger.error(f"sensitivity scan: {submitted[future]}: {e}")
                    row = {"status": "error", "document_id": submitted[future],
                           "error": f"{type(e).__name__}: {e}"[:2000]}
                collect(row)
        status = "partial" if (result["errors"] or result["stopped"]) else "success"
    except KeyboardInterrupt:
        result["stopped"] = "interrupted"
        status = "partial"
        raise
    except BaseException as e:
        result["stopped"] = f"{type(e).__name__}: {e}"
        raise
    finally:
        # Documents in flight finish and write their rows; queued ones are dropped.
        executor.shutdown(wait=False, cancel_futures=True)
        result["status"] = status
        result["seconds"] = time.time() - start
        with get_db_session() as session:
            session.query(DocumentVisibilityRun).filter_by(id=run_id).update({
                "status": status,
                "finished_time": func.now(),
                "documents_scanned": result["scanned"],
                "newly_hidden": 0,
                "newly_visible": 0,
                "errors": result["errors"],
                "error": result["stopped"] if status == "failed" else None,
                "failures": failures,
                "meta": {
                    "kind": "sensitivity-scan",
                    "selected": result["selected"],
                    "too_large": result["too_large"],
                    "by_severity": result["by_severity"],
                    "prompt_tokens": result["prompt_tokens"],
                    "completion_tokens": result["completion_tokens"],
                    "seconds": round(result["seconds"], 1),
                    "stopped": result["stopped"],
                },
            })
    return result


REDACTION_LABELS = {
    "credentials": "credential",
    "personal_data": "personal data",
    "personnel": "personnel matter",
    "individual_assessment": "assessment of a person",
    "security": "security detail",
    "other": "sensitive detail",
}


def add_redaction(
    span: str,
    *,
    raw_document_id: Optional[str],
    label: str,
    reason: Optional[str] = None,
    origin: str = "cli",
    scan_id: Optional[str] = None,
    created_by: Optional[str] = None,
    session=None,
) -> Dict[str, Any]:
    """Store a span to redact from MCP output, for one raw document or (None) all.

    Refuses spans too short to be specific (under 4 characters, or 6 for a
    global span), which would redact unrelated text, and skips a span that
    an active rule for the same scope already covers.

    Returns {"id", "added"} -- added False when an identical active rule exists.
    """
    from sqlalchemy import func
    from .db_models import DocumentRedaction
    from ..privacy.redaction import clear_cache, span_regex

    span = " ".join((span or "").split())
    minimum = 4 if raw_document_id else 6
    if len(span) < minimum:
        raise ValueError(f"span {span!r} is too short to redact safely (minimum {minimum} characters)")
    span_regex(span)

    with get_db_session(session) as s:
        existing = s.query(DocumentRedaction).filter(
            DocumentRedaction.active.is_(True),
            DocumentRedaction.raw_document_id.is_(None) if raw_document_id is None
            else DocumentRedaction.raw_document_id == raw_document_id,
            func.lower(DocumentRedaction.span) == span.lower(),
        ).first()
        if existing:
            return {"id": existing.id, "added": False}
        row = DocumentRedaction(
            raw_document_id=raw_document_id, span=span, label=label, reason=reason,
            origin=origin, scan_id=scan_id, created_by=created_by, active=True,
        )
        s.add(row)
        s.flush()
        rule_id = row.id
    clear_cache()
    return {"id": rule_id, "added": True}


def redaction_candidates_from_findings(
    session,
    raw_document_id: str,
    *,
    prompt_version: str,
    min_severity: str = "medium",
    categories: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Spans from the latest scans of a raw document's text that a redaction would cover.

    Skips restriction notices (category "restricted": the notice is not the
    secret; hide such documents instead), spans the global patterns already
    redact, and spans that do not occur in the document text (the model
    paraphrased). Returns [{"span", "label", "category", "severity", "scan_id", "reason"}].
    """
    from .db_models import DocumentSensitivityScan
    from ..privacy import sensitivity
    from ..privacy.redaction import redact, span_regex

    rank = sensitivity.SEVERITY_RANK
    scans = (
        session.query(DocumentSensitivityScan, Document.title, Document.title_gen, Document.summary, Document.text)
        .join(Document, Document.id == DocumentSensitivityScan.document_id)
        .filter(
            DocumentSensitivityScan.raw_document_id == raw_document_id,
            DocumentSensitivityScan.prompt_version == prompt_version,
            DocumentSensitivityScan.status == "ok",
        )
        .all()
    )
    out, seen = [], set()
    for scan, title, title_gen, summary, doc_text in scans:
        text = _scanned_text(title or title_gen, summary, doc_text)
        for f in scan.findings or []:
            category = f.get("category")
            if category == "restricted" or (categories and category not in categories):
                continue
            if rank.get(f.get("severity"), 1) < rank[min_severity]:
                continue
            span = " ".join((f.get("span") or "").split())
            if len(span) < 4 or span.lower() in seen:
                continue
            if redact(span) != span:  # a global pattern already covers it
                continue
            if not span_regex(span).search(text or ""):
                continue
            seen.add(span.lower())
            out.append({
                "span": span,
                "label": REDACTION_LABELS.get(category, "sensitive detail"),
                "category": category,
                "severity": f.get("severity"),
                "scan_id": scan.id,
                "reason": f.get("reason") or "",
            })
    return out


# Origins of visibility decisions made by the privacy pipeline rather than a
# person. They are provisional: the policy may change or lift them on a later
# run, a human `hide`/`show` (any other origin) always wins over them, and the
# rule sweeps do not count them as "already decided".
PRIVACY_HOLD_ORIGIN = "privacy-hold"
PRIVACY_POLICY_ORIGIN = "privacy-policy"
AUTO_VISIBILITY_ORIGINS = (PRIVACY_HOLD_ORIGIN, PRIVACY_POLICY_ORIGIN)

# A "restricted" finding hides its document only when the quote is an actual
# notice; the model also files shared-drive links and the like under it.
_NOTICE_WORDS = __import__("re").compile(
    r"proprietar|confidential|vertraulich|internal|distribut|export|\bitar\b|\bear\b"
    r"|official\s+use|\bouo\b|\bcui\b|\bnda\b|non-disclosure|forbidden|embargo|reproduc|restricted",
    __import__("re").IGNORECASE,
)


# Scans from this prompt version on feed the policy (earlier ones had other
# categories and no exact spans).
POLICY_MIN_PROMPT_VERSION = 3


def _prompt_version_number(version: Optional[str]) -> int:
    try:
        return int(str(version).lstrip("v"))
    except ValueError:
        return 0


def privacy_policy_actions(findings: List[Dict[str, Any]], text: str, replacements) -> Dict[str, Any]:
    """What the privacy policy does about one document's findings. Pure; no database.

    `text` is the scanned document text and `replacements` its
    find_replacements() with the current rules, so findings a redaction
    already covers are ignored. The rules (docs/guides/privacy.md):

    - restriction notice (proprietary, confidential, internal, export
      control, ...): hide from search and get
    - credential, high (a real password): redact the exact span and flag
      for review (the scan may not quote every password a document holds);
      without an exact span, hide from search and get
    - credential, medium: redact the exact span; without one, flag
    - personal data / personnel / assessment, high (health, HR action):
      redact the span if exact, and hide from search
    - personal data, medium: redact the exact span
    - anything else at medium or high: flag for review; low: nothing

    Returns {"hide_search", "hide_get", "redact": [{"span", "label", "reason"}],
    "flag": [str], "reasons": [str]}.
    """
    from ..privacy.redaction import covered_by_redaction, span_regex

    out: Dict[str, Any] = {"hide_search": False, "hide_get": False, "redact": [], "flag": [], "reasons": []}
    seen_spans = set()

    def exact(span: str) -> bool:
        if len(span) < 4 or not any(c.isalnum() for c in span):
            return False
        try:
            return bool(span_regex(span).search(text or ""))
        except ValueError:
            return False

    def redact(f, span):
        if span.lower() not in seen_spans:
            seen_spans.add(span.lower())
            out["redact"].append({
                "span": span,
                "label": REDACTION_LABELS.get(f.get("category"), "sensitive detail"),
                "reason": f"{f.get('severity')} {f.get('category')}: {f.get('reason') or ''}".strip(),
            })

    for f in findings:
        category, severity = f.get("category"), f.get("severity")
        # A finding a redaction already covers is handled -- but only if its
        # rule is to redact. A rule that hides must keep hiding: the policy
        # redacts the span of a hidden document too, so treating that as
        # covered lifted the hide again on the next run (MB-409: a resignation
        # letter hidden on 2026-10-09, lifted by the next run because its
        # 12-character span was redacted by then).
        hides = category == "restricted" or (
            severity == "high" and category in ("personal_data", "personnel", "individual_assessment"))
        if not hides and covered_by_redaction(f, text, replacements):
            continue
        span = " ".join((f.get("span") or "").split())
        quote = (span or f.get("evidence") or "")[:80]
        if severity not in ("medium", "high"):
            continue
        if category == "restricted":
            if f.get("source") == "marker" or _NOTICE_WORDS.search(f"{span} {f.get('evidence', '')}"):
                out["hide_search"] = out["hide_get"] = True
                out["reasons"].append(f"restriction notice: {quote}")
            else:
                out["flag"].append(f"restricted? {quote}")
        elif category == "credentials" and severity == "high":
            # Redact the password and keep the document (a UPS manual's
            # default password, a review's access code); hide it only when
            # the password cannot be redacted because the span is not exact.
            if exact(span):
                redact(f, span)
                out["flag"].append(f"password redacted, check for others: {quote}")
            else:
                out["hide_search"] = out["hide_get"] = True
                out["reasons"].append(f"password or secret without an exact span: {quote}")
        elif category == "credentials":
            if exact(span):
                redact(f, span)
            else:
                out["flag"].append(f"credential without an exact span: {quote}")
        elif category in ("personal_data", "personnel", "individual_assessment") and severity == "high":
            out["hide_search"] = True
            out["reasons"].append(f"{category}: {quote}")
            if exact(span):
                redact(f, span)
        elif category == "personal_data" and exact(span):
            redact(f, span)
        else:
            out["flag"].append(f"{category}: {quote}")
    return out


def apply_privacy_policy(
    *,
    apply: bool = False,
    raw_document_ids: Optional[List[str]] = None,
    group_name: str = DOCUMENT_VISIBILITY_DEFAULT_GROUP,
    max_chars: int = 500_000,
) -> Dict[str, Any]:
    """Turn the latest sensitivity scans into visibility decisions and redactions.

    Considers raw documents whose scans have findings, and those on a
    privacy hold. For each it computes `privacy_policy_actions` over the
    latest scan per prompt version (from POLICY_MIN_PROMPT_VERSION on) of
    each of its text documents -- a finding in any of them counts -- then:

    - records a provisional hide (origin "privacy-policy") when the policy
      hides more than the current state;
    - lifts a privacy hold, or an earlier provisional hide, when the policy
      no longer hides; a hold stays while any scannable text document
      (non-empty, at most `max_chars`, the scan's own limit) is unscanned;
    - turns a hold on a file the scan cannot read -- no text document, empty
      text, or text over `max_chars` -- into a hide from search only, flagged
      for review (kb_get still works, as with the oversized-spreadsheet rule);
    - never changes a decision a person made (any other origin) -- the
      redactions still apply;
    - adds the redactions (they are idempotent).

    Without `apply` nothing is written and the result lists the plan.
    Returns {"applied", "documents", "hidden", "lifted", "redactions",
    "flagged", "held", "skipped_human", "changes": [...], "run_id"}.
    """
    import os
    import socket
    from sqlalchemy import func
    from .database import init_db
    from .db_models import (
        DocumentSensitivityScan, DocumentVisibilityRun, RawDocument,
    )
    from ..privacy.redaction import find_replacements, rules_for

    # Runs as the schema owner (import job, CLI): create document_redactions
    # on first use. Not in add_redaction, which the web server also calls as
    # a role without CREATE rights.
    if apply:
        init_db(create_tables=True)

    with get_db_session() as session:
        # The latest scan per document *and prompt version*: the model varies
        # between runs (v3 and v4 disagreed on ~15% of flagged documents), so
        # a finding in any recent version counts. Versions before
        # POLICY_MIN_PROMPT_VERSION used other categories and are ignored.
        latest = (
            session.query(
                DocumentSensitivityScan.document_id,
                DocumentSensitivityScan.prompt_version,
                func.max(DocumentSensitivityScan.created_time).label("t"),
            )
            .filter(DocumentSensitivityScan.status == "ok")
            .group_by(DocumentSensitivityScan.document_id, DocumentSensitivityScan.prompt_version)
            .subquery()
        )
        scan_rows = (
            session.query(DocumentSensitivityScan.raw_document_id, DocumentSensitivityScan.document_id,
                          DocumentSensitivityScan.findings, DocumentSensitivityScan.prompt_version)
            .join(latest, (DocumentSensitivityScan.document_id == latest.c.document_id)
                  & (DocumentSensitivityScan.prompt_version == latest.c.prompt_version)
                  & (DocumentSensitivityScan.created_time == latest.c.t))
            .filter(DocumentSensitivityScan.status == "ok", DocumentSensitivityScan.raw_document_id.isnot(None))
        )
        if raw_document_ids:
            scan_rows = scan_rows.filter(DocumentSensitivityScan.raw_document_id.in_(raw_document_ids))
        scans = [(raw, did, f) for raw, did, f, version in scan_rows.all()
                 if _prompt_version_number(version) >= POLICY_MIN_PROMPT_VERSION]
        scanned_docs = {did for _, did, _ in scans}

        # Plain columns, not the entity plus a JSONB dict: SQLAlchemy de-duplicates
        # entity rows by hashing them, and a dict is unhashable.
        current_rows = (
            session.query(
                DocumentVisibilityCurrent.raw_document_id,
                DocumentVisibilityCurrent.visible_search,
                DocumentVisibilityCurrent.visible_get,
                DocumentVisibilityDecision.meta["origin"].astext,
            )
            .outerjoin(DocumentVisibilityDecision, DocumentVisibilityDecision.id == DocumentVisibilityCurrent.decision_id)
            .filter(DocumentVisibilityCurrent.group_name == group_name)
        )
        if raw_document_ids:
            current_rows = current_rows.filter(DocumentVisibilityCurrent.raw_document_id.in_(raw_document_ids))
        current = {
            raw: {"search": vs, "get": vg, "origin": origin}
            for raw, vs, vg, origin in current_rows.all()
        }

        with_findings = {raw for raw, _, f in scans if f}
        held = {raw for raw, cur in current.items() if cur["origin"] == PRIVACY_HOLD_ORIGIN}
        auto_hidden = {raw for raw, cur in current.items()
                       if cur["origin"] == PRIVACY_POLICY_ORIGIN and not (cur["search"] and cur["get"])}
        todo = with_findings | held | auto_hidden

        # Lengths first: only text the scan could read is loaded (the giant
        # spreadsheets run to 13M characters and are never scanned).
        text_docs: Dict[str, List[Any]] = {}
        if todo:
            lengths = session.query(
                Document.id, Document.raw_document_id, func.coalesce(func.length(Document.text), 0),
            ).filter(Document.raw_document_id.in_(list(todo)), Document.doc_type == "text").all()
            readable = [did for did, _, n in lengths if 0 < n <= max_chars and did in scanned_docs]
            # The same text the scan read, so a span found only in the
            # title or summary is still matched and redacted.
            texts = {
                did: _scanned_text(title or title_gen, summary, text)
                for did, title, title_gen, summary, text in session.query(
                    Document.id, Document.title, Document.title_gen, Document.summary, Document.text,
                ).filter(Document.id.in_(readable)).all()
            } if readable else {}
            for did, raw, n in lengths:
                text_docs.setdefault(raw, []).append((did, n, texts.get(did) or ""))
        labels = dict(
            (r.id, f"{r.source_id}/{r.doc_id}")
            for r in session.query(RawDocument.id, RawDocument.source_id, RawDocument.doc_id)
            .filter(RawDocument.id.in_(list(todo))).all()
        ) if todo else {}

    findings_by_doc: Dict[str, List[Dict[str, Any]]] = {}
    for _, did, f in scans:
        findings_by_doc.setdefault(did, []).extend(f or [])
    result: Dict[str, Any] = {
        "applied": apply, "documents": len(todo), "hidden": 0, "lifted": 0, "redactions": 0,
        "flagged": 0, "held": 0, "skipped_human": 0, "changes": [], "run_id": None,
    }
    plans = []
    for raw in sorted(todo, key=lambda r: labels.get(r, r)):
        docs = text_docs.get(raw, [])
        actions = {"hide_search": False, "hide_get": False, "redact": [], "flag": [], "reasons": []}
        rules = rules_for(raw)
        for did, _, text in docs:
            if did not in scanned_docs:
                continue
            a = privacy_policy_actions(findings_by_doc.get(did, []), text, find_replacements(text, rules))
            actions["hide_search"] |= a["hide_search"]
            actions["hide_get"] |= a["hide_get"]
            known = {x["span"].lower() for x in actions["redact"]}
            actions["redact"] += [x for x in a["redact"] if x["span"].lower() not in known]
            actions["flag"] += [x for x in a["flag"] if x not in actions["flag"]]
            actions["reasons"] += [x for x in a["reasons"] if x not in actions["reasons"]]
        scannable = [did for did, n, _ in docs if 0 < n <= max_chars]
        unscanned = any(did not in scanned_docs for did in scannable)
        unreadable = [did for did, n, _ in docs if not 0 < n <= max_chars and did not in scanned_docs]
        if not docs or (unreadable and not unscanned):
            # Nothing (more) the scan can read: keep it out of search, flag it.
            actions["hide_search"] = True
            reason = ("no text document to scan" if not docs
                      else f"text empty or over {max_chars:,} characters, not scanned")
            actions["reasons"].append(reason)
            actions["flag"].append(f"not scannable: {reason}")
        cur = current.get(raw)
        change = {"raw_document_id": raw, "label": labels.get(raw, raw), "visibility": None,
                  "redact": actions["redact"], "flag": actions["flag"], "reasons": actions["reasons"]}

        human = cur is not None and cur["origin"] not in AUTO_VISIBILITY_ORIGINS
        if human:
            result["skipped_human"] += bool(actions["hide_search"] or actions["hide_get"])
        elif unscanned and cur is not None and cur["origin"] == PRIVACY_HOLD_ORIGIN:
            result["held"] += 1  # stays held until every scannable text document is scanned
        else:
            want_search = not actions["hide_search"]
            want_get = not actions["hide_get"]
            have_search = cur["search"] if cur else True
            have_get = cur["get"] if cur else True
            if (want_search, want_get) != (have_search, have_get):
                change["visibility"] = {"search": want_search, "get": want_get}
                if want_search and want_get:
                    result["lifted"] += 1
                else:
                    result["hidden"] += 1
        result["redactions"] += len(actions["redact"])
        result["flagged"] += bool(actions["flag"])
        if change["visibility"] or change["redact"] or change["flag"]:
            result["changes"].append(change)
        plans.append(change)

    if not apply:
        return result

    with get_db_session() as session:
        run = DocumentVisibilityRun(
            hostname=socket.gethostname(), pid=os.getpid(),
            trigger=os.getenv("KB_RUN_TRIGGER") or "manual", log_path=os.getenv("KB_RUN_LOG"),
            args={"rule": "privacy-policy", "raw_document_ids": raw_document_ids, "group_name": group_name},
            documents_scanned=len(todo), meta={"kind": "privacy-policy"},
        )
        session.add(run)
        session.flush()
        run_id = run.id
    result["run_id"] = run_id

    errors: List[Dict[str, str]] = []
    added = 0
    for change in plans:
        raw = change["raw_document_id"]
        try:
            if change["visibility"]:
                lifting = change["visibility"]["search"] and change["visibility"]["get"]
                record_visibility_decision(
                    raw,
                    visible_search=change["visibility"]["search"],
                    visible_get=change["visibility"]["get"],
                    reason=("privacy scan clean" if lifting
                            else "; ".join(change["reasons"])[:1000] or "privacy policy"),
                    group_name=group_name,
                    run_id=run_id,
                    meta={"origin": PRIVACY_POLICY_ORIGIN, "provisional": True,
                          "reasons": change["reasons"][:20], "flags": change["flag"][:20]},
                )
            for r in change["redact"]:
                if add_redaction(r["span"], raw_document_id=raw, label=r["label"], reason=r["reason"],
                                 origin=PRIVACY_POLICY_ORIGIN, created_by="privacy-policy")["added"]:
                    added += 1
        except Exception as e:  # noqa: BLE001 - recorded on the run, the rest continues
            logger.error(f"privacy policy: {change['label']}: {e}")
            errors.append({"raw_document_id": raw, "error": str(e)[:500]})

    with get_db_session() as session:
        session.query(DocumentVisibilityRun).filter_by(id=run_id).update({
            "status": "partial" if errors else "success",
            "finished_time": func.now(),
            "newly_hidden": result["hidden"],
            "newly_visible": result["lifted"],
            "errors": len(errors),
            "failures": errors,
            "meta": {"kind": "privacy-policy", "redactions_added": added, "flagged": result["flagged"],
                     "held": result["held"], "skipped_human": result["skipped_human"]},
        })
    result["redactions_added"] = added
    result["errors"] = errors
    return result


# Origin of decisions a reviewer makes from the review queue (CLI or web).
# Like any non-automatic origin it is final: the policy never changes it.
PRIVACY_REVIEW_ORIGIN = "review"


def _latest_policy_findings(session, raw_document_ids) -> Dict[str, List[Dict[str, Any]]]:
    """Findings of the latest scan per (text document, prompt version >= v3), by raw document.

    Each finding gets "document_id". Duplicates across versions (same
    category and span) are kept once.
    """
    from sqlalchemy import func
    from .db_models import DocumentSensitivityScan

    if not raw_document_ids:
        return {}
    latest = (
        session.query(
            DocumentSensitivityScan.document_id,
            DocumentSensitivityScan.prompt_version,
            func.max(DocumentSensitivityScan.created_time).label("t"),
        )
        .filter(DocumentSensitivityScan.status == "ok",
                DocumentSensitivityScan.raw_document_id.in_(list(raw_document_ids)))
        .group_by(DocumentSensitivityScan.document_id, DocumentSensitivityScan.prompt_version)
        .subquery()
    )
    rows = (
        session.query(DocumentSensitivityScan.raw_document_id, DocumentSensitivityScan.document_id,
                      DocumentSensitivityScan.prompt_version, DocumentSensitivityScan.findings)
        .join(latest, (DocumentSensitivityScan.document_id == latest.c.document_id)
              & (DocumentSensitivityScan.prompt_version == latest.c.prompt_version)
              & (DocumentSensitivityScan.created_time == latest.c.t))
        .all()
    )
    out: Dict[str, List[Dict[str, Any]]] = {}
    seen = set()
    for raw, did, version, findings in rows:
        if _prompt_version_number(version) < POLICY_MIN_PROMPT_VERSION:
            continue
        for f in findings or []:
            key = (raw, f.get("category"), " ".join((f.get("span") or f.get("evidence") or "").split()).lower())
            if key in seen:
                continue
            seen.add(key)
            out.setdefault(raw, []).append({**f, "document_id": did})
    return out


# Which findings of a raw document its redactions cover, by raw document:
# raw_document_id -> (key, [covered, ...] in finding order). The key is the
# document's medium/high findings and the ids of the redaction rules that apply
# to it, so a new scan, a reparse (new document_id in the findings) or a new or
# removed redaction recomputes just that document. Telling coverage needs the
# document text and a pass of every rule over it -- 512 of the 541 documents
# the queue looked at on 2026-11-19 were fully covered and never shown, and
# they cost 13 s per load of /web/privacy. In-process: the web server keeps it,
# a CLI run starts empty.
_REVIEW_COVERED: Dict[str, Any] = {}
_REVIEW_COVERED_LOCK = threading.Lock()


def _review_findings_key(findings, rules) -> tuple:
    return (json.dumps(findings, sort_keys=True, default=str), tuple(sorted(r.id for r in rules)))


def privacy_review_queue(group_name: str = DOCUMENT_VISIBILITY_DEFAULT_GROUP) -> Dict[str, Any]:
    """What a person still has to look at, for `kb tools visibility review` and /web/privacy.

    Sections (each a list of documents, oldest first within "held"):

    - "held": on the privacy hold, i.e. waiting for the import job's scan
    - "provisional": hidden by the privacy policy, not yet confirmed by a person
    - "flagged": visible, with medium/high findings no redaction covers yet

    A document leaves the queue once a person decides about it (any
    non-automatic decision: review, hide/show on the CLI), and a flagged
    one also once redactions cover all its findings.

    Each document: raw_document_id, label, title, document_id (a text
    document to link to), state {search, get, origin, reason, since},
    findings (medium/high, each with "covered"), redactions (active rules).
    """
    from sqlalchemy import func
    from .db_models import DocumentRedaction, DocumentSensitivityScan, RawDocument
    from ..privacy.redaction import covered_by_redaction, find_replacements, rules_for
    from ..privacy.sensitivity import SEVERITY_RANK

    with get_db_session() as session:
        states = {
            raw: {"search": vs, "get": vg, "origin": origin, "reason": reason,
                  "since": str(updated)[:16] if updated else None}
            for raw, vs, vg, origin, reason, updated in session.query(
                DocumentVisibilityCurrent.raw_document_id,
                DocumentVisibilityCurrent.visible_search,
                DocumentVisibilityCurrent.visible_get,
                DocumentVisibilityDecision.meta["origin"].astext,
                DocumentVisibilityCurrent.reason,
                DocumentVisibilityCurrent.updated_time,
            )
            .outerjoin(DocumentVisibilityDecision, DocumentVisibilityDecision.id == DocumentVisibilityCurrent.decision_id)
            .filter(DocumentVisibilityCurrent.group_name == group_name)
            .all()
        }
        held = [r for r, s in states.items() if s["origin"] == PRIVACY_HOLD_ORIGIN and not s["get"]]
        provisional = [r for r, s in states.items()
                       if s["origin"] == PRIVACY_POLICY_ORIGIN and not (s["search"] and s["get"])]
        decided = {r for r, s in states.items() if s["origin"] not in AUTO_VISIBILITY_ORIGINS}

        # Flag candidates: anything with a medium/high finding, minus the above.
        candidates = set()
        with_findings = {
            r for (r,) in session.query(DocumentSensitivityScan.raw_document_id)
            .filter(DocumentSensitivityScan.status == "ok",
                    DocumentSensitivityScan.max_severity.in_(["medium", "high"]))
            .distinct()
        }
        all_findings = _latest_policy_findings(session, with_findings | set(held) | set(provisional))
        for raw, findings in all_findings.items():
            if raw in decided or raw in held or raw in provisional:
                continue
            if any(SEVERITY_RANK.get(f.get("severity"), 0) >= 1 for f in findings):
                candidates.add(raw)

        def relevant(raw):
            return [f for f in all_findings.get(raw, []) if SEVERITY_RANK.get(f.get("severity"), 0) >= 1]

        keys = {raw: _review_findings_key(relevant(raw), rules_for(raw))
                for raw in set(held) | set(provisional) | candidates}
        with _REVIEW_COVERED_LOCK:
            known = {raw: hit[1] for raw, hit in ((r, _REVIEW_COVERED.get(r)) for r in keys)
                     if hit and hit[0] == keys[raw]}
        # A candidate whose findings are all known to be covered is not
        # flagged: no text, title or count needed for it.
        candidates = {r for r in candidates if not (r in known and all(known[r]))}

        wanted = set(held) | set(provisional) | candidates
        texts = {}
        doc_of_raw = {}
        if wanted:
            for did, raw in session.query(Document.id, Document.raw_document_id).filter(
                Document.raw_document_id.in_(list(wanted)), Document.doc_type == "text"
            ).all():
                doc_of_raw.setdefault(raw, did)
            # Text is only needed to tell which findings a redaction covers;
            # the giant spreadsheets are never scanned, so never needed, and
            # neither are documents whose coverage is already known. Their
            # length is not asked for either: length() unpacks the whole text
            # (4.5 s for 29 documents, the spreadsheets among them).
            unknown = [r for r in wanted if r not in known]
            lengths = session.query(Document.id, func.length(Document.text)).filter(
                Document.raw_document_id.in_(unknown), Document.doc_type == "text"
            ).all() if unknown else []
            readable = [did for did, n in lengths if n and n <= 2_000_000]
            texts = dict(session.query(Document.id, Document.text).filter(Document.id.in_(readable)).all()) if readable else {}
        info = {
            r.id: (f"{r.source_id}/{r.doc_id}", (r.meta or {}).get("title") or "")
            for r in session.query(RawDocument).filter(RawDocument.id.in_(list(wanted))).all()
        } if wanted else {}
        titles = dict(
            session.query(Document.raw_document_id, func.max(func.coalesce(Document.title, Document.title_gen)))
            .filter(Document.raw_document_id.in_(list(wanted)), Document.doc_type == "text")
            .group_by(Document.raw_document_id).all()
        ) if wanted else {}
        redaction_counts = dict(
            session.query(DocumentRedaction.raw_document_id, func.count())
            .filter(DocumentRedaction.raw_document_id.in_(list(wanted)), DocumentRedaction.active.is_(True))
            .group_by(DocumentRedaction.raw_document_id).all()
        ) if wanted else {}

    def entry(raw):
        found = relevant(raw)
        covered = known.get(raw)
        if covered is None or len(covered) != len(found):
            rules = rules_for(raw)
            replacements = {}   # per text document: one pass of the rules, not one per finding
            covered = []
            for f in found:
                text = texts.get(f["document_id"], "")
                if text and f["document_id"] not in replacements:
                    replacements[f["document_id"]] = find_replacements(text, rules)
                covered.append(covered_by_redaction(f, text, replacements[f["document_id"]]) if text else False)
            # Only a result computed from the text is worth keeping: without
            # it (too long to load, no text document) "not covered" is a guess.
            if all(texts.get(f["document_id"]) for f in found):
                with _REVIEW_COVERED_LOCK:
                    _REVIEW_COVERED[raw] = (keys[raw], covered)
        findings = [{**f, "covered": c} for f, c in zip(found, covered)]
        label, title = info.get(raw, (raw, ""))
        return {
            "raw_document_id": raw, "label": label, "title": titles.get(raw) or title,
            "document_id": doc_of_raw.get(raw), "state": states.get(raw),
            "findings": findings, "redactions": redaction_counts.get(raw, 0),
        }

    flagged = []
    for raw in candidates:
        e = entry(raw)
        if any(not f["covered"] for f in e["findings"]):
            flagged.append(e)
    return {
        "held": sorted((entry(r) for r in held), key=lambda e: e["state"]["since"] or ""),
        "provisional": sorted((entry(r) for r in provisional), key=lambda e: e["label"]),
        "flagged": sorted(flagged, key=lambda e: e["label"]),
    }


REVIEW_ACTIONS = ("confirm", "show", "hide", "hide-search", "redact", "unredact")


def _current_visibility(raw_document_id: str, group_name: str) -> Optional[Dict[str, Any]]:
    """The current visibility of a raw document and the origin of the decision behind it."""
    with get_db_session() as session:
        row = (
            session.query(
                DocumentVisibilityCurrent.visible_search,
                DocumentVisibilityCurrent.visible_get,
                DocumentVisibilityDecision.meta["origin"].astext,
            )
            .outerjoin(DocumentVisibilityDecision,
                       DocumentVisibilityDecision.id == DocumentVisibilityCurrent.decision_id)
            .filter(DocumentVisibilityCurrent.raw_document_id == raw_document_id,
                    DocumentVisibilityCurrent.group_name == group_name)
            .first()
        )
    return {"search": row[0], "get": row[1], "origin": row[2]} if row else None


def privacy_review_action(
    raw_document_id: str,
    action: str,
    *,
    user: str,
    reason: Optional[str] = None,
    span: Optional[str] = None,
    label: Optional[str] = None,
    rule_id: Optional[str] = None,
    group_name: str = DOCUMENT_VISIBILITY_DEFAULT_GROUP,
) -> str:
    """Apply one reviewer decision; returns a one-line description of what changed.

    confirm      keep the current (provisional) visibility, now as a reviewed decision
    show         visible in search and get
    hide         hidden from search and get
    hide-search  hidden from search, kb_get still works
    redact       redact `span` (label `label`) in this document's MCP output
    unredact     deactivate redaction rule `rule_id`

    Visibility decisions get origin "review", so the policy never changes them.
    """
    from sqlalchemy import func
    from .db_models import DocumentRedaction

    if action not in REVIEW_ACTIONS:
        raise ValueError(f"unknown action {action!r}; one of {', '.join(REVIEW_ACTIONS)}")
    reason = (reason or "").strip() or f"reviewed by {user}"
    meta = {"origin": PRIVACY_REVIEW_ORIGIN, "user": user}

    if action == "redact":
        if not span:
            raise ValueError("redact needs the text to redact")
        r = add_redaction(span, raw_document_id=raw_document_id, label=label or "private detail",
                          reason=reason, origin=PRIVACY_REVIEW_ORIGIN, created_by=user)
        return f"redacted {span!r}" if r["added"] else f"{span!r} was already redacted"
    if action == "unredact":
        from ..privacy.redaction import clear_cache
        with get_db_session() as session:
            rule = session.get(DocumentRedaction, rule_id) if rule_id else None
            if rule is None or rule.raw_document_id != raw_document_id:
                raise ValueError(f"no redaction rule {rule_id} for this document")
            rule.active = False
            rule.deactivated_time = func.now()
            span = rule.span
        clear_cache()
        return f"no longer redacting {span!r}"

    if action == "confirm":
        # Only a provisional policy decision can be confirmed. Confirming a
        # hold would turn "not scanned yet" into a final hidden decision that
        # no later scan could lift; anything else already is final.
        cur = _current_visibility(raw_document_id, group_name)
        if cur is None or cur["origin"] != PRIVACY_POLICY_ORIGIN:
            origin = cur["origin"] if cur else "none"
            raise ValueError(f"nothing to confirm: the current decision is not a provisional "
                             f"privacy-policy one (origin {origin}); use show, hide or hide-search")
        visible = (cur["search"], cur["get"])
    else:
        visible = {"show": (True, True), "hide": (False, False), "hide-search": (False, True)}[action]
    record_visibility_decision(
        raw_document_id, visible_search=visible[0], visible_get=visible[1],
        reason=reason, group_name=group_name, meta=meta,
    )
    state = ("visible" if all(visible) else "hidden from search and get" if not visible[1]
             else "hidden from search")
    return f"{'confirmed' if action == 'confirm' else 'set'}: {state}"


def filter_all(
    source_id: Optional[str] = None,
    parser_name: str = "marker",
    model: Optional[str] = None,
    batch_size: int = 10,
    limit: Optional[int] = None,
    delay: float = 0.0,
) -> Dict[str, Any]:
    """Run the LLM privacy filter over all raw documents that haven't been classified yet.

    For each unfiltered RawDocument, finds the corresponding parsed Document (from
    `parser_name`, default 'marker') and sends its text to the privacy classifier.
    Results are stored in the `privacy_filters` table.

    Already-filtered documents (those with an existing PrivacyFilter row) are skipped.

    Supports parallel workers: each batch is locked with FOR UPDATE SKIP LOCKED so
    multiple `filter_all` processes can run concurrently without double-processing.

    Args:
        source_id: Optional source identifier. If None, processes all sources.
        parser_name: Parser whose text to use for classification (default: 'marker').
        model: LLM model to use (overrides PRIVACY_FILTER_MODEL env var).
        batch_size: Number of documents to lock and process per batch (default: 10).
        limit: Stop after classifying this many documents total (useful for testing).

    Returns:
        Dictionary with:
        - processed: Number of raw documents examined
        - filtered: Number that were successfully classified
        - skipped: Number skipped (no parsed text found)
        - errors: Number of failures
        - by_label: Dict mapping label → count for this run
    """
    from sqlalchemy import and_
    from .db_models import RawDocument
    from ..privacy import classify_privacy

    logger.info(
        f"Starting filter_all - source_id: {source_id or 'all'}, parser: {parser_name}, "
        f"batch_size: {batch_size}"
    )

    processed = 0
    filtered = 0
    skipped = 0
    errors = 0
    by_label: Dict[str, int] = {
        PrivacyFilter.LABEL_PUBLIC: 0,
        PrivacyFilter.LABEL_NEEDS_REVIEW: 0,
        PrivacyFilter.LABEL_PRIVATE: 0,
    }

    while True:
        with get_db_session(auto_expunge=False) as session:
            # Find RawDocuments without a PrivacyFilter row using NOT EXISTS
            already_filtered = session.query(PrivacyFilter.raw_document_id).filter(
                PrivacyFilter.raw_document_id == RawDocument.id
            ).exists()

            query = session.query(RawDocument).filter(~already_filtered)
            if source_id:
                query = query.filter(RawDocument.source_id == source_id)

            effective_batch = batch_size
            if limit is not None:
                remaining = limit - (filtered + skipped + errors)
                if remaining <= 0:
                    break
                effective_batch = min(batch_size, remaining)

            # SKIP LOCKED: parallel workers each grab a different batch
            raw_docs = (
                query
                .order_by(RawDocument.source_id, RawDocument.doc_id)
                .limit(effective_batch)
                .with_for_update(skip_locked=True)
                .all()
            )

            if not raw_docs:
                break

            batch_num = (processed // batch_size) + 1
            for raw_doc in tqdm(raw_docs, desc=f"Privacy filtering (batch {batch_num})", unit="doc"):
                processed += 1
                try:
                    parsed_doc = session.query(Document).filter(
                        and_(
                            Document.raw_document_id == raw_doc.id,
                            Document.parser_id == parser_name,
                            Document.doc_type != "image",
                            Document.text.isnot(None),
                            Document.text != "",
                        )
                    ).first()

                    if parsed_doc is None:
                        logger.debug(
                            f"No parsed text found for raw_doc {raw_doc.id} "
                            f"(parser={parser_name}), skipping"
                        )
                        skipped += 1
                        # Insert a sentinel so parallel workers don't re-attempt this doc.
                        # Label needs_review means a human can decide later.
                        pf = PrivacyFilter(
                            raw_document_id=raw_doc.id,
                            document_id=None,
                            label=PrivacyFilter.LABEL_NEEDS_REVIEW,
                            reasoning="No parsed text available for this parser; requires manual review.",
                            model=None,
                            meta={"parser_name": parser_name, "skipped": True},
                        )
                        session.add(pf)
                        continue

                    result = classify_privacy(
                        parsed_doc.text,
                        model=model,
                        document_id=parsed_doc.id,
                        raw_document_id=raw_doc.id,
                    )

                    pf = PrivacyFilter(
                        raw_document_id=raw_doc.id,
                        document_id=parsed_doc.id,
                        label=result["label"],
                        reasoning=result["reasoning"],
                        model=result["model"],
                        meta={
                            "time_seconds": result["time_seconds"],
                            "parser_name": parser_name,
                        },
                    )
                    session.add(pf)
                    filtered += 1
                    by_label[result["label"]] = by_label.get(result["label"], 0) + 1

                except Exception as e:
                    errors += 1
                    logger.error(f"Error classifying raw_doc {raw_doc.id}: {e}", exc_info=True)
                    # Write a sentinel so this doc isn't re-attempted in the next batch loop.
                    # Without this, failed docs loop forever because no PrivacyFilter row exists.
                    try:
                        pf_err = PrivacyFilter(
                            raw_document_id=raw_doc.id,
                            document_id=parsed_doc.id if parsed_doc else None,
                            label=PrivacyFilter.LABEL_NEEDS_REVIEW,
                            reasoning=f"Classification failed with error: {type(e).__name__}: {e}",
                            model=model,
                            meta={"parser_name": parser_name, "error": True},
                        )
                        session.add(pf_err)
                    except Exception as inner_e:
                        logger.error(f"Failed to write error sentinel for {raw_doc.id}: {inner_e}")

            # Commit releases the FOR UPDATE locks, making results visible to other workers
            session.commit()

        if limit is not None and (filtered + skipped + errors) >= limit:
            break

        if delay > 0:
            import time
            logger.debug(f"Sleeping {delay}s between batches")
            time.sleep(delay)

    logger.info(
        f"Completed filter_all - processed: {processed}, filtered: {filtered}, "
        f"skipped: {skipped}, errors: {errors}, labels: {by_label}"
    )

    return {
        "processed": processed,
        "filtered": filtered,
        "skipped": skipped,
        "errors": errors,
        "by_label": by_label,
    }


def export_source(
    source_id: str,
    output_dir: Union[str, Path],
    parser_name: str = "marker",
    include_private: bool = False,
    include_needs_review: bool = False,
    private_subdir: str = "private",
    needs_review_subdir: str = "needs_review",
) -> Dict[str, Any]:
    """Export documents from a source into a folder hierarchy.

    For each raw document, creates a subfolder at:
        <output_dir>/<doc_id>/

    Folder contents (text only, no images):
        original.pdf          — copy of the raw file (if available and is a PDF)
        text_<parser>.md/txt  — extracted text for each available parser
        description.txt       — document description from parser comparison (if available)
        summary.txt           — LLM-generated summary (from the marker-parsed document)
        gist.txt              — LLM-generated gist
        title.txt             — extracted title and/or LLM-generated title
        metadata.json         — all metadata fields

    Privacy filtering controls which documents are exported:
        - public documents → <output_dir>/<doc_id>/
        - needs_review documents → <output_dir>/<needs_review_subdir>/<doc_id>/  (if include_needs_review)
        - private documents → <output_dir>/<private_subdir>/<doc_id>/  (if include_private)

    If a document has no PrivacyFilter entry it is treated as needs_review.

    Args:
        source_id: Source identifier to export.
        output_dir: Root directory to write export into (created if it doesn't exist).
        parser_name: Preferred parser for summary/gist/title (default: 'marker').
        include_private: If True, also export private documents into a separate subfolder.
        include_needs_review: If True, also export needs_review documents into a separate subfolder.
        private_subdir: Subfolder name for private documents (default: 'private').
        needs_review_subdir: Subfolder name for needs_review documents (default: 'needs_review').

    Returns:
        Dictionary with:
        - exported_public: Number of public documents exported
        - exported_needs_review: Number of needs_review documents exported (0 if include_needs_review=False)
        - exported_private: Number of private documents exported (0 if include_private=False)
        - skipped_private: Number of private documents skipped
        - skipped_needs_review: Number of needs_review documents skipped
        - errors: Number of documents that failed during export
    """
    from .db_models import RawDocument

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    exported_public = 0
    exported_needs_review = 0
    exported_private = 0
    skipped_private = 0
    skipped_needs_review = 0
    errors = 0

    with get_db_session() as session:
        raw_docs = (
            session.query(RawDocument)
            .filter(RawDocument.source_id == source_id)
            .order_by(RawDocument.doc_id)
            .all()
        )

        if not raw_docs:
            logger.info(f"No raw documents found for source_id: {source_id}")
            return {
                "exported_public": 0,
                "exported_needs_review": 0,
                "exported_private": 0,
                "skipped_private": 0,
                "skipped_needs_review": 0,
                "errors": 0,
            }

        logger.info(f"Exporting {len(raw_docs)} raw document(s) for source_id: {source_id}")

        for raw_doc in tqdm(raw_docs, desc="Exporting", unit="doc"):
            try:
                # Determine privacy label
                pf = (
                    session.query(PrivacyFilter)
                    .filter(PrivacyFilter.raw_document_id == raw_doc.id)
                    .order_by(PrivacyFilter.created_time.desc())
                    .first()
                )
                label = pf.label if pf else PrivacyFilter.LABEL_NEEDS_REVIEW

                # Parser comparison description (most recent)
                from .db_models import ParserComparison
                pc = (
                    session.query(ParserComparison)
                    .filter(
                        ParserComparison.raw_document_id == raw_doc.id,
                        ParserComparison.document_description.isnot(None),
                    )
                    .order_by(ParserComparison.created_time.desc())
                    .first()
                )
                document_description = pc.document_description if pc else None

                # Routing decision
                if label == PrivacyFilter.LABEL_PRIVATE:
                    if not include_private:
                        skipped_private += 1
                        continue
                    doc_root = output_dir / private_subdir
                elif label == PrivacyFilter.LABEL_NEEDS_REVIEW:
                    if not include_needs_review:
                        skipped_needs_review += 1
                        continue
                    doc_root = output_dir / needs_review_subdir
                else:
                    doc_root = output_dir

                # Sanitize doc_id for filesystem use
                safe_doc_id = (raw_doc.doc_id or raw_doc.id).replace("/", "_").replace("\\", "_")
                doc_dir = doc_root / safe_doc_id
                doc_dir.mkdir(parents=True, exist_ok=True)

                # 1. Copy original file if available and accessible
                if raw_doc.file_path:
                    src_path = Path(raw_doc.file_path)
                    if src_path.exists():
                        ext = src_path.suffix.lower()
                        dest_name = f"original{ext}" if ext else "original"
                        shutil.copy2(src_path, doc_dir / dest_name)

                # 2. Write extracted text for each available parser (text only, skip images)
                parsed_docs = (
                    session.query(Document)
                    .filter(
                        Document.raw_document_id == raw_doc.id,
                        Document.doc_type != "image",
                        Document.text.isnot(None),
                        Document.text != "",
                    )
                    .all()
                )

                preferred_doc = None
                for doc in parsed_docs:
                    p_name = doc.parser_id or "unknown"
                    ext = ".md" if p_name == "marker" else ".txt"
                    (doc_dir / f"text_{p_name}{ext}").write_text(doc.text, encoding="utf-8")
                    if p_name == parser_name:
                        preferred_doc = doc

                # Fall back to any doc if preferred parser not found
                if preferred_doc is None and parsed_docs:
                    preferred_doc = parsed_docs[0]

                # 3. Summary, gist, title from preferred doc
                if document_description:
                    (doc_dir / "description.txt").write_text(document_description, encoding="utf-8")

                if preferred_doc:
                    if preferred_doc.summary:
                        (doc_dir / "summary.txt").write_text(preferred_doc.summary, encoding="utf-8")
                    if preferred_doc.gist:
                        (doc_dir / "gist.txt").write_text(preferred_doc.gist, encoding="utf-8")

                    title_parts: List[str] = []
                    if preferred_doc.title:
                        title_parts.append(f"title: {preferred_doc.title}")
                    if preferred_doc.title_gen:
                        title_parts.append(f"title_gen: {preferred_doc.title_gen}")
                    if title_parts:
                        (doc_dir / "title.txt").write_text("\n".join(title_parts), encoding="utf-8")

                # 4. Metadata JSON
                raw_meta = raw_doc.meta or {}
                doc_meta = preferred_doc.meta or {} if preferred_doc else {}
                meta: Dict[str, Any] = {
                    "raw_document_id": raw_doc.id,
                    "source_id": raw_doc.source_id,
                    "doc_id": raw_doc.doc_id,
                    "source_type": raw_doc.source_type,
                    "file_size": raw_doc.file_size,
                    # fields from raw_meta / doc_meta worth surfacing
                    "filename": doc_meta.get("filename") or raw_meta.get("filename"),
                    "authors": doc_meta.get("authors") or raw_meta.get("authors"),
                    "publication_date": doc_meta.get("publication_date") or raw_meta.get("publication_date"),
                    "parsers_available": [d.parser_id for d in parsed_docs if d.parser_id],
                }
                # remove None-valued keys to keep the file clean
                meta = {k: v for k, v in meta.items() if v is not None}
                if document_description:
                    meta["description"] = document_description
                if preferred_doc:
                    meta["title"] = preferred_doc.title
                    meta["title_gen"] = preferred_doc.title_gen
                    meta["summary"] = preferred_doc.summary
                    meta["gist"] = preferred_doc.gist

                (doc_dir / "metadata.json").write_text(
                    json.dumps(meta, indent=2, ensure_ascii=False, default=str),
                    encoding="utf-8",
                )

                # Increment counters
                if label == PrivacyFilter.LABEL_PRIVATE:
                    exported_private += 1
                elif label == PrivacyFilter.LABEL_NEEDS_REVIEW:
                    exported_needs_review += 1
                else:
                    exported_public += 1

            except Exception as e:
                errors += 1
                logger.error(f"Error exporting raw_doc {raw_doc.id}: {e}", exc_info=True)
                continue

    logger.info(
        f"Export complete for source_id: {source_id}. "
        f"public={exported_public}, needs_review={exported_needs_review}, "
        f"private={exported_private}, skipped_private={skipped_private}, "
        f"skipped_needs_review={skipped_needs_review}, errors={errors}"
    )

    return {
        "exported_public": exported_public,
        "exported_needs_review": exported_needs_review,
        "exported_private": exported_private,
        "skipped_private": skipped_private,
        "skipped_needs_review": skipped_needs_review,
        "errors": errors,
    }
