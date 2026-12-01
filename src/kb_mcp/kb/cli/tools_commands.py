"""Tools and utility commands (stats, logs, drop_table, chunk_and_embed_all, deduplicate)."""

import time
import json
import sys

from .. import get, get_stats, deduplicate, delete_document
from ..documents import delete_raw_document, get_raw_document
from ..utils import find_all_duplicates
from ..database import get_db_session
from ..embedding import chunk_and_embed


def cmd_stats(args):
    """Show knowledge base statistics."""
    stats = get_stats()

    if args.json:
        print(json.dumps(stats, indent=2))
    else:
        print("Knowledge Base Statistics")
        print("=" * 40)
        spt = stats.get('documents_by_source_parser_type', [])
        total_text = sum(r['count'] for r in spt if r['doc_type'] == 'text')
        total_image = sum(r['count'] for r in spt if r['doc_type'] == 'image')
        doc_breakdown = f"  ({total_text}t / {total_image}i)" if total_image else ""
        print(f"Total raw documents: {stats['total_raw_documents']}")
        print(f"Total documents:     {stats['total_documents']}{doc_breakdown}")
        print(f"Total sources:       {stats['total_sources']}")
        print()
        if stats['raw_documents_by_source'] or stats['documents_by_source']:
            raw_map = {item['source_id']: item['count'] for item in stats['raw_documents_by_source']}
            sources = sorted(set(
                [item['source_id'] for item in stats['documents_by_source']] +
                [item['source_id'] for item in stats['raw_documents_by_source']]
            ))

            # Build (source_id, parser_id, doc_type) -> count lookup
            spt = stats.get('documents_by_source_parser_type', [])
            spt_map = {(r['source_id'], r['parser_id'], r['doc_type']): r['count'] for r in spt}
            parsers = sorted(set(r['parser_id'] for r in spt))
            doc_types = sorted(set(r['doc_type'] for r in spt))
            show_images = 'image' in doc_types

            # Column widths: 5 per doc_type per parser
            col_w = 5

            # Build header lines
            # Line 1: "Source", "Raw", then parser names spanning their doc_type sub-columns
            # Line 2: sub-column labels (t, i) under each parser
            src_w = max(28, max((len(s) for s in sources), default=0))
            raw_w = 6

            # Each parser occupies at least col_w chars per doc_type + 1 space between them,
            # but never less than the parser name length
            parser_span = max(
                col_w * len(doc_types) + (len(doc_types) - 1),
                max((len(p) for p in parsers), default=0),
            )

            header1 = f"  {'Source':<{src_w}}  {'Raw':>{raw_w}}"
            header2 = f"  {'':<{src_w}}  {'':{raw_w}}"
            sep_len = src_w + 2 + raw_w + 2

            for p in parsers:
                header1 += f"  {p[:parser_span]:>{parser_span}}"
                if show_images:
                    sub = f"{'t':>{col_w}} {'i':>{col_w}}"
                else:
                    sub = f"{'t':>{col_w}}"
                header2 += f"  {sub}"
                sep_len += 2 + parser_span

            print(header1)
            if show_images:
                print(header2)
            print("-" * sep_len)

            for source_id in sources:
                raw = raw_map.get(source_id, 0)
                row = f"  {source_id:<{src_w}}  {raw:>{raw_w}}"
                for p in parsers:
                    t = spt_map.get((source_id, p, 'text'), 0)
                    if show_images:
                        i = spt_map.get((source_id, p, 'image'), 0)
                        row += f"  {t:>{col_w}} {i:>{col_w}}"
                    else:
                        row += f"  {t:>{col_w}}"
                print(row)


def cmd_logs_chunking(args):
    """Show chunk_and_embed operation logs for a document."""
    from ..logs import get_chunking_logs

    logs = get_chunking_logs(args.document_id, limit=args.limit)

    if not logs:
        print(f"No chunk_and_embed logs found for document {args.document_id}")
        return

    if args.json:
        print(json.dumps(logs, indent=2))
    else:
        print(f"Chunk_and_Embed Logs for Document {args.document_id} ({len(logs)} log(s)):")
        print("=" * 80)

        for i, log in enumerate(logs, 1):
            print(f"\n  Log #{i}:")
            print(f"    ID: {log['id']}")
            print(f"    Insertion Time: {log['insertion_time']}")
            print(f"    Hostname: {log['hostname'] or 'N/A'}")
            print(f"    Timing:")
            print(f"      Chunking: {log['chunking_time_seconds']:.3f}s")
            print(f"      Embedding: {log['embedding_time_seconds']:.3f}s")
            print(f"      Total: {log['total_time_seconds']:.3f}s")
            print(f"    Counts:")
            print(f"      Chunks: {log['num_chunks']}")
            print(f"      Embeddings: {log['num_embeddings']}")
            print(f"    Configuration:")
            print(f"      Strategy: {log['chunk_strategy'] or 'N/A'}")
            print(f"      Embedding: {log['embedding_name'] or 'N/A'}")



def _run_is_dead(run) -> bool:
    """True if a "running" import run's process is known to be gone (same host, pid not alive)."""
    import os
    import socket
    if run["status"] != "running" or run["hostname"] != socket.gethostname() or not run["pid"]:
        return False
    try:
        os.kill(run["pid"], 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _fmt_local(iso):
    """'2026-09-19T18:35:58Z' -> '2026-09-19 13:35' in local time."""
    from datetime import datetime
    if not iso:
        return "-"
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")


def _fmt_duration(seconds):
    if seconds is None:
        return "-"
    minutes = int(seconds // 60)
    return f"{minutes // 60}h{minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m{int(seconds % 60):02d}s"


def cmd_logs_mcp(args):
    """Which MCP tools are used how often (from logs_mcp_calls)."""
    from ..logs import get_mcp_usage

    usage = get_mcp_usage(days=None if args.all else args.days)
    if args.json:
        print(json.dumps(usage, indent=2, default=str))
        return
    span = "all time" if args.all else f"last {args.days:g} days"
    totals = usage["totals"]
    by_transport = ", ".join(f"{k} {v}" for k, v in sorted(totals["by_transport"].items()))
    print(f"MCP tool calls, {span}: {totals['calls']} calls in {totals['sessions']} sessions"
          + (f" ({by_transport})" if by_transport else ""))
    if not usage["tools"]:
        print("No calls recorded.")
        return
    header = f"{'TOOL':28} {'CALLS':>7} {'SESSIONS':>8} {'ERRORS':>6} {'MEDIAN':>9} {'P95':>9}  LAST USED"
    print(header)
    print("-" * len(header))
    for t in usage["tools"]:
        ms = lambda v: "-" if v is None else (f"{v / 1000:.1f}s" if v >= 1000 else f"{v:.0f}ms")
        print(f"{t['tool']:28} {t['calls']:>7} {t['sessions']:>8} {t['errors']:>6} {ms(t['median_ms']):>9} "
              f"{ms(t['p95_ms']):>9}  {_fmt_local(t['last_used'])}")
    if args.sessions:
        print(f"\nSessions (newest first, {min(args.limit, len(usage['sessions']))} of {len(usage['sessions'])}):")
        for s in usage["sessions"][:args.limit]:
            tools = ", ".join(f"{k} {v}" for k, v in sorted(s["tools"].items(), key=lambda kv: -kv[1]))
            print(f"  {s['session_id'][:12]}  {_fmt_local(s['first'])} - {_fmt_local(s['last'])}  "
                  f"{s['calls']:>4} calls: {tools}")


def cmd_logs_imports(args):
    """Show import runs (cron or manual): when, how many found/parsed/failed, sweep results."""
    from ..logs import get_import_runs

    runs = get_import_runs(
        source_id=args.source,
        limit=None if args.run_id else args.limit,
        run_id=args.run_id,
    )
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    for run in runs:
        if _run_is_dead(run):
            run["status"] = "dead"  # process gone without closing its row (SIGKILL, OOM, ...)
        if run["duration_seconds"] is None and run["status"] == "running" and run["started_time"]:
            started = datetime.fromisoformat(run["started_time"].replace("Z", "+00:00"))
            run["duration_seconds"] = (now - started).total_seconds()  # elapsed so far
        peak = (run["meta"] or {}).get("peak_rss_mb")
        run["peak_memory"] = f"{peak / 1024:.1f}G" if peak else "-"

    if args.json:
        print(json.dumps(runs, indent=2, default=str))
        return

    if not runs:
        print("No import runs found" + (f" matching {args.run_id}" if args.run_id else ""))
        return

    if args.run_id:
        if len(runs) > 1:
            print(f"{len(runs)} runs match '{args.run_id}' — use a longer prefix:")
            for run in runs:
                print(f"  {run['id']}  {_fmt_local(run['started_time'])}  {run['source_id']}")
            return
        run = runs[0]
        print(f"Import run {run['id']}")
        print("=" * 80)
        print(f"  Source:    {run['source_id']}")
        print(f"  Status:    {run['status']}")
        print(f"  Started:   {_fmt_local(run['started_time'])}   Finished: {_fmt_local(run['finished_time'])}"
              f"   ({_fmt_duration(run['duration_seconds'])})")
        print(f"  Host/PID:  {run['hostname']} / {run['pid']}   Trigger: {run['trigger']}"
              f"   Peak memory: {run['peak_memory']}")
        if run["log_path"]:
            print(f"  Log file:  {run['log_path']}")
        argv = (run["args"] or {}).get("argv")
        if argv:
            print(f"  Command:   {' '.join(argv)}")
        if run["items_found"] is None:
            print("  Items:     not reached (the run ended before listing items)")
        else:
            print(f"  Items:     {run['items_found']} found, {run['items_processed']} processed, "
                  f"{run['items_skipped']} skipped, {run['items_failed']} failed "
                  f"({run['documents_created']} documents created)")
        if run["summarized"] is None:
            print("  Summarize: not run")
        else:
            print(f"  Summarize: {run['summarized']} summarized, {run['summarize_errors']} errors")
        if run["chunked"] is None:
            print("  Embed:     not run")
        else:
            print(f"  Embed:     {run['chunked']} chunked, {run['embed_errors']} errors, "
                  f"{run['embed_oversized']} left in backlog (too large)")
        extra = ((run["meta"] or {}).get("embed") or {})
        if extra:
            print(f"             " + ", ".join(f"{k}={v}" for k, v in sorted(extra.items())))
        privacy = run.get("privacy")
        if privacy:
            line = f"{privacy.get('scanned', 0)} scanned, {privacy.get('scan_errors', 0)} scan errors"
            if "hidden" in privacy:
                line += (f"; policy: {privacy['hidden']} hidden, {privacy['lifted']} cleared, "
                         f"{privacy['redactions']} redactions, {privacy.get('flagged') or 0} flagged, "
                         f"{privacy.get('held') or 0} still held")
            else:
                line += "; policy not run"
            print(f"  Privacy:   {line}")
        if run["error"]:
            print(f"  Error:     {run['error']}")
        failures = run["failures"] or []
        if failures:
            print(f"  Failures ({len(failures)}):")
            for f in failures:
                where = f.get("item_id") or f.get("step")
                print(f"    - {where}: {f.get('error')}")
        return

    def n(v):
        return "-" if v is None else str(v)

    header = (f"{'STARTED':16}  {'SOURCE':12}  {'HOST':12}  {'TRIGGER':11}  {'STATUS':11}  {'TIME':>7}  "
              f"{'FOUND':>5}  {'PARSED':>6}  {'NEW':>4}  {'SKIP':>5}  {'FAIL':>4}  {'SUMM':>4}  {'EMBED':>5}  {'ERR':>3}  {'HELD':>4}  {'PEAK':>5}  RUN")
    print(header)
    print("-" * len(header))
    for run in runs:
        errs = (run["summarize_errors"] or 0) + (run["embed_errors"] or 0)
        # short hostname: jupyter-scorrodi, mu2egpvm02, ... (drop the domain)
        host = (run["hostname"] or "-").split(".")[0]
        print(f"{_fmt_local(run['started_time']):16}  {run['source_id'][:12]:12}  {host[:12]:12}  "
              f"{(run['trigger'] or '-')[:11]:11}  "
              f"{run['status']:11}  {_fmt_duration(run['duration_seconds']):>7}  "
              f"{n(run['items_found']):>5}  {n(run['items_processed']):>6}  {n(run['documents_created']):>4}  "
              f"{n(run['items_skipped']):>5}  "
              f"{n(run['items_failed']):>4}  {n(run['summarized']):>4}  {n(run['chunked']):>5}  {errs:>3}  "
              f"{n((run.get('privacy') or {}).get('held')):>4}  "
              f"{run['peak_memory']:>5}  {run['id'][:8]}")
    print("\nHELD: documents still on privacy hold after the run's privacy step (- : no privacy step).")
    try:
        from ..logs import get_privacy_hold_summary
        hold = get_privacy_hold_summary()
        warn = f", {hold['stuck']} of them for more than a day -- the privacy step is not clearing them" if hold["stuck"] else ""
        print(f"On privacy hold now: {hold['held']}{warn}")
    except Exception as e:  # noqa: BLE001 - the run list is still useful
        print(f"On privacy hold now: unknown ({e})")
    print("Details (failures, privacy, log file, command): kb logs imports <RUN>")


def cmd_logs_parsing(args):
    """Show text extraction/parsing operation logs for a document."""
    from ..logs import get_parsing_logs

    logs = get_parsing_logs(args.document_id, limit=args.limit)

    if not logs:
        print(f"No parsing logs found for document {args.document_id}")
        return

    if args.json:
        print(json.dumps(logs, indent=2))
    else:
        print(f"Parsing/Extraction Logs for Document {args.document_id} ({len(logs)} log(s)):")
        print("=" * 80)

        for i, log in enumerate(logs, 1):
            print(f"\n  Log #{i}:")
            print(f"    ID: {log['id']}")
            print(f"    Insertion Time: {log['insertion_time']}")
            print(f"    Hostname: {log['hostname'] or 'N/A'}")
            print(f"    File Path: {log['file_path'] or 'N/A'}")
            print(f"    Source Type: {log['source_type'] or 'N/A'}")
            print(f"    Timing:")
            print(f"      Text Extraction: {log['text_extraction_time_seconds']:.3f}s")
            if log['image_description_time_seconds'] is not None:
                print(f"      Image Description: {log['image_description_time_seconds']:.3f}s")
            print(f"      Total: {log['total_time_seconds']:.3f}s")
            print(f"    Documents Extracted: {log['num_documents']}")
            print(f"    Text Length: {log['text_length'] or 0} characters")


def cmd_logs_tokens(args):
    """Report LLM token usage recorded while building the knowledge base."""
    from sqlalchemy import func as sa_func

    from ..database import get_db_session
    from ..db_models import LLMUsage

    with get_db_session() as session:
        query = session.query(
            LLMUsage.stage,
            LLMUsage.model,
            sa_func.count(LLMUsage.id).label("calls"),
            sa_func.sum(LLMUsage.prompt_tokens).label("input"),
            sa_func.sum(LLMUsage.completion_tokens).label("output"),
            sa_func.sum(LLMUsage.total_tokens).label("total"),
            sa_func.sum(LLMUsage.cached_prompt_tokens).label("cached"),
        )
        if args.document_id:
            query = query.filter(LLMUsage.document_id == args.document_id)
        if args.stage:
            query = query.filter(LLMUsage.stage == args.stage)
        rows = query.group_by(LLMUsage.stage, LLMUsage.model).order_by(
            sa_func.sum(LLMUsage.total_tokens).desc()
        ).all()

    if not rows:
        scope = f" for document {args.document_id}" if args.document_id else ""
        print(f"No token usage recorded{scope}.")
        print(
            "Usage is recorded per LLM call during parsing, summarization, "
            "graph extraction, embedding, and evaluation (eval_* stages)."
        )
        return

    records = [
        {
            "stage": r.stage,
            "model": r.model,
            "calls": int(r.calls or 0),
            "input_tokens": int(r.input or 0),
            "output_tokens": int(r.output or 0),
            "total_tokens": int(r.total or 0),
            "cached_tokens": int(r.cached or 0),
        }
        for r in rows
    ]

    if args.json:
        print(json.dumps(records, indent=2))
        return

    scope = f" for document {args.document_id}" if args.document_id else ""
    print(f"LLM token usage{scope}:")
    print("=" * 88)
    print(f"{'Stage':<22}{'Model':<26}{'Calls':>8}{'Input':>12}{'Output':>10}{'Total':>12}")
    print("-" * 88)
    for rec in records:
        model = (rec["model"] or "-")[:24]
        print(
            f"{rec['stage']:<22}{model:<26}{rec['calls']:>8}"
            f"{rec['input_tokens']:>12,}{rec['output_tokens']:>10,}{rec['total_tokens']:>12,}"
        )
    print("-" * 88)
    totals = {
        key: sum(r[key] for r in records)
        for key in ("calls", "input_tokens", "output_tokens", "total_tokens", "cached_tokens")
    }
    print(
        f"{'TOTAL':<48}{totals['calls']:>8}"
        f"{totals['input_tokens']:>12,}{totals['output_tokens']:>10,}{totals['total_tokens']:>12,}"
    )
    if totals["cached_tokens"]:
        print(f"\n  ({totals['cached_tokens']:,} input tokens served from the prompt cache)")

    # A stage that reports zero is ambiguous — it may simply be an endpoint
    # that omits `usage`. Say so rather than letting it read as free.
    silent = [r for r in records if r["total_tokens"] == 0]
    if silent:
        names = ", ".join(sorted({r["stage"] for r in silent}))
        print(
            f"\n  Note: {names} recorded calls but no tokens — that endpoint "
            f"likely omits the 'usage' field, so these are undercounted."
        )


def cmd_parse_all(args):
    """Parse (or reprocess/rebuild) raw documents for a source_id, in parallel-safe batches."""
    try:
        from ..tools import parse_all

        doc_ids = getattr(args, 'doc_ids', None)
        exclude_doc_ids = getattr(args, 'exclude_doc_ids', None)
        exclude_doc_ids_file = getattr(args, 'exclude_doc_ids_file', None)
        if exclude_doc_ids_file:
            from pathlib import Path
            file_ids = [
                line.split('#', 1)[0].strip()
                for line in Path(exclude_doc_ids_file).read_text().splitlines()
            ]
            file_ids = [doc_id for doc_id in file_ids if doc_id]
            exclude_doc_ids = (exclude_doc_ids or []) + file_ids
        from_stored = getattr(args, 'from_stored', False)
        empty_only = getattr(args, 'empty_only', False)
        dry_run = getattr(args, 'dry_run', False)

        if from_stored:
            print(f"Rebuilding documents from stored parser output for source_id: {args.source_id}")
        else:
            print(f"Parsing raw documents for source_id: {args.source_id}")
            if args.parser_name:
                print(f"Using parser: {args.parser_name}")
            if args.extract_images:
                print("Extracting images as separate documents")
            if args.describe_images:
                print("Generating LLM descriptions for images")
        if args.force_reparse:
            print("Force re-parsing enabled (also reprocesses documents that already exist)")
        if doc_ids:
            print(f"Restricted to doc_id(s): {', '.join(doc_ids)}")
        if exclude_doc_ids:
            print(f"Excluding doc_id(s): {', '.join(exclude_doc_ids)}")
        if empty_only:
            print("Restricted to documents with empty text")
        full_pipeline = getattr(args, 'full_pipeline', False)
        if full_pipeline:
            print("Full pipeline enabled (new documents also get summary/chunk/embed here)")
        max_file_size_mb = getattr(args, 'max_file_size_mb', None)
        if max_file_size_mb is not None:
            print(f"Skipping documents larger than {max_file_size_mb} MB")

        result = parse_all(
            source_id=args.source_id,
            parser_name=args.parser_name,
            extract_images=args.extract_images,
            describe_images=args.describe_images,
            force_reparse=args.force_reparse,
            batch_size=getattr(args, 'batch_size', None),
            limit=getattr(args, 'limit', None),
            from_stored=from_stored,
            doc_ids=doc_ids,
            exclude_doc_ids=exclude_doc_ids,
            empty_only=empty_only,
            dry_run=dry_run,
            generate_summary=not getattr(args, 'no_summary', False),
            chunk_and_embed=not getattr(args, 'no_embed', False),
            full_pipeline=full_pipeline,
            max_file_size_mb=max_file_size_mb,
        )

        if result.get("dry_run"):
            print(f"\n  {result['total']} document(s) to process:")
            for t in result["targets"]:
                print(f"  {t.get('source_id')}/{t.get('doc_id')}  <- {t.get('file_path')}")
            print("  (dry run — nothing changed)")
            return

        print(f"\n  Completed:")
        print(f"  Total raw documents: {result['total_raw']}")
        print(f"  Parsed: {result['parsed']} document(s)")
        print(f"  Skipped: {result['skipped']} document(s) (file not found)")
        if result['errors'] > 0:
            print(f"  Errors: {result['errors']} document(s)")
    except Exception as e:
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


def cmd_chunk_and_embed_all(args):
    """Chunk and embed all documents for a source_id that don't have chunks yet."""
    try:
        from ..tools import chunk_and_embed_all

        print(f"Chunking and embedding all documents for source_id: {args.source_id}")
        if args.parser_name:
            print(f"Filtering by parser: {args.parser_name}")
        if args.strategy:
            print(f"Using chunking strategy: {args.strategy}")
        if args.no_gist:
            print("Gist prepending disabled (will create _no_gist strategy)")
        if args.no_section_path:
            print("Section path prepending disabled (will create _no_section strategy)")
        if args.embedding_name:
            print(f"Using embedding: {args.embedding_name}")
        elif args.provider or args.model:
            print(f"Using embedding: {args.provider or 'default'}/{args.model or 'default'}")

        # Build chunk_config if any prepending flags are set
        chunk_config = None
        if args.no_gist or args.no_section_path:
            chunk_config = {}
            if args.no_gist:
                chunk_config["prepend_gist"] = False
            if args.no_section_path:
                chunk_config["prepend_section_path"] = False

        result = chunk_and_embed_all(
            source_id=args.source_id,
            chunk_strategy=args.strategy,
            chunk_config=chunk_config,
            include_images=not args.no_images,
            embedding_name=args.embedding_name,
            provider=args.provider,
            model=args.model,
            parser_name=args.parser_name,
            force=args.force,
        )

        print(f"\n  Completed:")
        print(f"  Processed: {result['processed']} document(s)")
        print(f"  Chunked: {result['chunked']} document(s)")
        print(f"  Skipped: {result['skipped']} document(s)")
        if result['errors'] > 0:
            print(f"  Errors: {result['errors']} document(s)")
    except Exception as e:
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


def cmd_list_tables(args):
    """List all database tables."""
    try:
        from sqlalchemy import inspect
        from ..database import get_db_session

        with get_db_session() as session:
            inspector = inspect(session.bind)
            tables = sorted(inspector.get_table_names())

            if args.json:
                import json
                print(json.dumps({"tables": tables}, indent=2))
            else:
                print(f"Database Tables ({len(tables)}):")
                print()
                for table in tables:
                    print(f"  {table}")
    except Exception as e:
        print(f"Error listing tables: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


def cmd_summarize_all(args):
    """Generate summaries for all documents from a source that don't have them yet."""
    try:
        from ..tools import summarize_all

        print(f"Generating summaries for all documents from source_id: {args.source_id}")
        if args.parser_name:
            print(f"Filtering by parser: {args.parser_name}")
        if args.model:
            print(f"Using model: {args.model}")
        if not args.no_summary_chunk:
            print("Will create summary chunks")
        if args.embed_summary_chunk:
            print("Will embed summary chunks")

        result = summarize_all(
            source_id=args.source_id,
            model=args.model,
            create_summary_chunk=not args.no_summary_chunk,
            embed_summary_chunk=args.embed_summary_chunk,
            embedding_name=args.embedding_name,
            embedding_provider=args.provider,
            embedding_model=args.embedding_model,
            parser_name=args.parser_name,
            batch_size=args.batch_size,
            doc_types=args.doc_types,
        )

        print(f"\n  Completed:")
        print(f"  Processed: {result['processed']} document(s)")
        print(f"  Summarized: {result['summarized']} document(s)")
        if not args.no_summary_chunk:
            print(f"  Summary chunks created: {result.get('chunked', 0)}")
        if args.embed_summary_chunk:
            print(f"  Summary chunks embedded: {result.get('embedded', 0)}")
        print(f"  Skipped: {result['skipped']} document(s)")
        if result['errors'] > 0:
            print(f"  Errors: {result['errors']} document(s)")
    except Exception as e:
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


def cmd_drop_table(args):
    """Drop a database table by name."""
    table_name = args.table_name

    # Get confirmation unless --yes is specified
    if not args.yes:
        confirmation = input(f"Drop table '{table_name}'? This action cannot be undone. [y/N]: ")
        if confirmation.lower() not in ['y', 'yes']:
            print("Cancelled.")
            return

    try:
        from sqlalchemy import text
        from ..database import get_db_session, get_database_url

        with get_db_session() as session:
            # Check if table exists
            from sqlalchemy import inspect
            inspector = inspect(session.bind)
            existing_tables = inspector.get_table_names()

            if table_name not in existing_tables:
                print(f"Error: Table '{table_name}' does not exist.")
                print(f"Available tables: {', '.join(sorted(existing_tables))}")
                sys.exit(1)

            # Determine database type and use appropriate DROP TABLE syntax
            database_url = get_database_url()
            if database_url.startswith("sqlite"):
                # SQLite doesn't support CASCADE
                drop_sql = f'DROP TABLE IF EXISTS "{table_name}"'
            else:
                # PostgreSQL supports CASCADE
                drop_sql = f'DROP TABLE IF EXISTS "{table_name}" CASCADE'

            # Drop the table
            session.execute(text(drop_sql))
            session.commit()

            print(f"✓ Dropped table '{table_name}'")
    except Exception as e:
        print(f"Error dropping table: {e}")
        sys.exit(1)


def cmd_deduplicate(args):
    """Deduplicate the entire database."""
    print("Scanning database for duplicates...")

    duplicates = find_all_duplicates()

    if not duplicates:
        print(" No duplicates found.")
        return

    print(f"\nFound {len(duplicates)} duplicate group(s):")

    total_by_id = sum(len(by_id_dups) for _, by_id_dups, _ in duplicates)
    total_by_hash = sum(len(by_hash_dups) for _, _, by_hash_dups in duplicates)

    def _doc_label(doc):
        parser = f"/{doc.parser_id}" if doc.parser_id else ""
        return f"{doc.source_id}/{doc.doc_id}{parser}"

    if total_by_id > 0:
        print(f"\n  {total_by_id} duplicate(s) by source_id+doc_id+parser_id:")
        count = 0
        for keep_id, by_id_dups, _ in duplicates:
            if by_id_dups:
                keep_doc = get(uid=keep_id)
                for dup_id in by_id_dups[:10 - count]:  # Show up to 10 total
                    dup_doc = get(uid=dup_id)
                    if keep_doc and dup_doc:
                        print(f"    • Keep: {keep_id[:8]}... ({_doc_label(keep_doc)})")
                        print(f"      Duplicate: {dup_id[:8]}... ({_doc_label(dup_doc)})")
                    count += 1
                    if count >= 10:
                        break
                if count >= 10:
                    break
        if total_by_id > 10:
            print(f"    ... and {total_by_id - 10} more")

    if total_by_hash > 0:
        print(f"\n  {total_by_hash} duplicate(s) by content_hash+parser_id:")
        count = 0
        for keep_id, _, by_hash_dups in duplicates:
            if by_hash_dups:
                keep_doc = get(uid=keep_id)
                for dup_id in by_hash_dups[:10 - count]:
                    dup_doc = get(uid=dup_id)
                    if keep_doc and dup_doc:
                        hash_preview = keep_doc.content_hash[:16] if keep_doc.content_hash else 'N/A'
                        print(f"    • Keep: {keep_id[:8]}... ({_doc_label(keep_doc)}, hash: {hash_preview}...)")
                        print(f"      Duplicate: {dup_id[:8]}... ({_doc_label(dup_doc)})")
                    count += 1
                    if count >= 10:
                        break
                if count >= 10:
                    break
        if total_by_hash > 10:
            print(f"    ... and {total_by_hash - 10} more")

    if args.dry_run:
        print("\n[DRY RUN] No changes made. Use --apply to perform deduplication.")
        return

    if not args.apply:
        print("\nUse --apply to perform deduplication, or --dry-run to see what would happen.")
        return

    # Apply deduplication
    print(f"\nApplying deduplication...")
    print("  (Keeping oldest document in each duplicate group, deleting others)")

    result = deduplicate(by_hash=True, by_id=True)

    print(f" Deduplication complete:")
    print(f"  Deleted: {result['deleted']} duplicate document(s)")


def cmd_check(args):
    """Scan documents for known consistency issues (see kb_mcp.kb.checks)."""
    from ..checks import CHECKS, run_checks

    if args.list_checks:
        for name, fn in sorted(CHECKS.items()):
            summary = (fn.__doc__ or "").strip().splitlines()[0] if fn.__doc__ else ""
            print(f"  {name:<16} {summary}")
        return

    try:
        issues = run_checks(
            checks=args.check or None,
            doc_type=args.doc_type,
            doc_id=args.doc_id,
            source_id=args.source_id,
            document_id=args.document_id,
        )
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)

    if args.json:
        print(json.dumps([vars(i) for i in issues], indent=2))
        return

    if not issues:
        print("No issues found.")
        return

    print(f"Found {len(issues)} issue(s):")
    by_check = {}
    for issue in issues:
        by_check.setdefault(issue.check, []).append(issue)
    for check, group in sorted(by_check.items()):
        by_doc_type = {}
        for issue in group:
            by_doc_type.setdefault(issue.doc_type, []).append(issue)
        type_counts = ", ".join(
            f"{dt}: {len(g)}" for dt, g in sorted(by_doc_type.items())
        )
        print(f"\n  {check} ({len(group)}) [{type_counts}]:")
        for doc_type, dt_group in sorted(by_doc_type.items()):
            print(f"    {doc_type} ({len(dt_group)}):")
            for issue in dt_group[:20]:
                print(f"      {issue.source_id}/{issue.doc_id}  ({issue.document_id[:8]}...)  {issue.detail}")
            if len(dt_group) > 20:
                print(f"      ... and {len(dt_group) - 20} more")


def cmd_drop_parser(args):
    """Bulk-delete all documents for a given parser (and optionally source)."""
    from ..database import get_db_session
    from ..db_models import Document

    with get_db_session(auto_expunge=False) as session:
        query = session.query(Document).filter(Document.parser_id == args.parser_id)
        if args.source_id:
            query = query.filter(Document.source_id == args.source_id)
        count = query.count()

    if count == 0:
        scope = f"source '{args.source_id}', " if args.source_id else ""
        print(f"No documents found for {scope}parser '{args.parser_id}'.")
        return

    scope = f"source '{args.source_id}', " if args.source_id else "all sources, "
    if not args.yes:
        confirmation = input(
            f"Delete {count} document(s) ({scope}parser='{args.parser_id}') "
            f"and all their chunks/embeddings? [y/N]: "
        )
        if confirmation.lower() not in ["y", "yes"]:
            print("Cancelled.")
            return

    with get_db_session(auto_expunge=False) as session:
        query = session.query(Document).filter(Document.parser_id == args.parser_id)
        if args.source_id:
            query = query.filter(Document.source_id == args.source_id)
        deleted = query.delete(synchronize_session=False)

    print(f"Deleted {deleted} document(s) (chunks/embeddings removed via cascade).")


def cmd_drop(args):
    """Delete a document (top-level command)."""
    try:
        # Get confirmation unless --yes is specified
        if not args.yes:
            confirmation = input(f"Delete document {args.document_id} and all its chunks/embeddings? [y/N]: ")
            if confirmation.lower() not in ['y', 'yes']:
                print("Cancelled.")
                return

        result = delete_document(args.document_id)

        print(f" Deleted document {args.document_id}")
        if result.get("chunk_count", 0) > 0:
            print(f"  (Also deleted {result['chunk_count']} chunk(s) and their embeddings)")
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)
    except Exception as e:
        print(f"Error deleting document: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


def cmd_list_raw(args):
    """List raw documents, optionally filtered by source_id."""
    from ..database import get_db_session
    from ..db_models import RawDocument

    with get_db_session() as session:
        query = session.query(RawDocument)
        if args.source_id:
            query = query.filter(RawDocument.source_id == args.source_id)
        query = query.order_by(RawDocument.source_id, RawDocument.doc_id)
        if args.limit:
            query = query.limit(args.limit)
        rows = query.all()

    if not rows:
        print("No raw documents found.")
        return

    print(f"{'UUID':<36}  {'Source':<20}  Doc ID")
    print("-" * 80)
    for r in rows:
        print(f"{r.id:<36}  {(r.source_id or ''):<20}  {r.doc_id or ''}")


def cmd_get_raw(args):
    """Get a raw document by raw document UUID or parsed document UUID."""
    try:
        from ..database import get_db_session
        from ..db_models import RawDocument

        # Try direct raw document UUID lookup first
        raw_doc = None
        with get_db_session() as session:
            raw_doc = session.query(RawDocument).filter(RawDocument.id == args.document_id).first()
            if raw_doc:
                # Detach from session by accessing all fields
                _ = raw_doc.id, raw_doc.source_id, raw_doc.doc_id, raw_doc.file_path
                _ = raw_doc.hostname, raw_doc.uri, raw_doc.source_type
                _ = raw_doc.file_size, raw_doc.content_hash, raw_doc.created_time, raw_doc.updated_time

        # Fall back to lookup via parsed Document UUID
        if not raw_doc:
            raw_doc = get_raw_document(args.document_id)

        if not raw_doc:
            print(f"No raw document found for {args.document_id}")
            print("  (Pass either a raw document UUID or a parsed document UUID)")
            sys.exit(1)
        
        print(f"Raw Document: {raw_doc.id}")
        print(f"  Source ID: {raw_doc.source_id}")
        if raw_doc.doc_id:
            print(f"  Doc ID: {raw_doc.doc_id}")
        if raw_doc.file_path:
            print(f"  File Path: {raw_doc.file_path}")
        if raw_doc.hostname:
            print(f"  Hostname: {raw_doc.hostname}")
        if raw_doc.uri:
            print(f"  URI: {raw_doc.uri}")
        print(f"  Source Type: {raw_doc.source_type}")
        if raw_doc.file_size:
            print(f"  File Size: {raw_doc.file_size} bytes")
        if raw_doc.content_hash:
            print(f"  Content Hash: {raw_doc.content_hash}")
        if raw_doc.created_time:
            print(f"  Created: {raw_doc.created_time}")
        if raw_doc.updated_time:
            print(f"  Updated: {raw_doc.updated_time}")
        if raw_doc.meta:
            print(f"  Meta: {json.dumps(raw_doc.meta, indent=2)}")
            
    except Exception as e:
        print(f"Error getting raw document: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


def cmd_drop_raw(args):
    """Delete raw document(s) by ID or source_id."""
    from ..db_models import RawDocument
    from ..database import get_db_session

    source_id = getattr(args, "source_id", None)
    raw_document_id = getattr(args, "raw_document_id", None)

    if not source_id and not raw_document_id:
        print("Error: provide either a raw_document_id or --source-id")
        sys.exit(1)

    try:
        if source_id:
            # Bulk delete by source_id
            with get_db_session() as session:
                raw_docs = session.query(RawDocument).filter(
                    RawDocument.source_id == source_id
                ).all()

            if not raw_docs:
                print(f"No raw documents found for source_id '{source_id}'")
                return

            if not args.yes:
                linked_note = " and all linked documents/chunks/embeddings" if args.delete_linked else ""
                confirmation = input(
                    f"Delete {len(raw_docs)} raw document(s) for source '{source_id}'{linked_note}? [y/N]: "
                )
                if confirmation.lower() not in ['y', 'yes']:
                    print("Cancelled.")
                    return

            total_deleted_docs = 0
            for raw_doc in raw_docs:
                result = delete_raw_document(raw_doc.id, delete_linked_documents=args.delete_linked)
                total_deleted_docs += result.get("deleted_documents", 0)

            print(f"Deleted {len(raw_docs)} raw document(s) for source '{source_id}'")
            if args.delete_linked and total_deleted_docs > 0:
                print(f"  (Also deleted {total_deleted_docs} linked document(s) and their chunks/embeddings)")

        else:
            # Single delete by UUID
            if not args.yes:
                message = f"Delete raw document {raw_document_id}?"
                if args.delete_linked:
                    message += " (This will also delete all linked documents and their chunks/embeddings)"
                message += " [y/N]: "
                confirmation = input(message)
                if confirmation.lower() not in ['y', 'yes']:
                    print("Cancelled.")
                    return

            result = delete_raw_document(raw_document_id, delete_linked_documents=args.delete_linked)
            print(f"Deleted raw document {raw_document_id}")
            if args.delete_linked:
                if result.get("deleted_documents", 0) > 0:
                    print(f"  (Also deleted {result['deleted_documents']} linked document(s) and their chunks/embeddings)")
            else:
                if result.get("document_count", 0) > 0:
                    print(f"  (Set raw_document_id to NULL in {result['document_count']} related document(s))")

    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)
    except Exception as e:
        print(f"Error deleting raw document: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


def cmd_db_sessions(args):
    """List PostgreSQL sessions that are idle in transaction."""
    from ..database import get_db_session
    from sqlalchemy import text

    with get_db_session() as session:
        rows = session.execute(text("""
            SELECT pid,
                   state,
                   now() - state_change  AS idle_duration,
                   now() - query_start   AS query_duration,
                   left(query, 60)       AS query
            FROM pg_stat_activity
            WHERE state = 'idle in transaction'
            ORDER BY state_change
        """)).fetchall()

    if not rows:
        print("No sessions idle in transaction.")
        return

    print(f"{'PID':<8} {'Idle for':<20} {'Query ran for':<20} Last query")
    print("-" * 100)
    for pid, state, idle_dur, query_dur, query in rows:
        print(f"{pid:<8} {str(idle_dur).split('.')[0]:<20} {str(query_dur).split('.')[0]:<20} {query}")


def cmd_db_kill_idle(args):
    """Terminate PostgreSQL sessions that are idle in transaction."""
    from ..database import get_db_session
    from sqlalchemy import text

    with get_db_session() as session:
        rows = session.execute(text("""
            SELECT pid, now() - query_start AS duration
            FROM pg_stat_activity
            WHERE state = 'idle in transaction'
            ORDER BY query_start
        """)).fetchall()

    if not rows:
        print("No sessions idle in transaction.")
        return

    print(f"Found {len(rows)} session(s) idle in transaction:")
    for pid, duration in rows:
        print(f"  PID {pid} (idle for {duration})")

    if not args.yes:
        confirm = input("Terminate all? [y/N]: ")
        if confirm.lower() not in ['y', 'yes']:
            print("Cancelled.")
            return

    with get_db_session() as session:
        result = session.execute(text("""
            SELECT pg_terminate_backend(pid)
            FROM pg_stat_activity
            WHERE state = 'idle in transaction'
        """)).fetchall()

    terminated = sum(1 for (ok,) in result if ok)
    print(f"Terminated {terminated} session(s).")


def _prewarm_vector_indexes(engine, tables):
    """Load the vector index each search walks into shared buffers (pg_prewarm).

    A large write -- an import, a backfill, VACUUM -- pushes the index out of
    the server's 4 GB of shared buffers, and every search then reads it back
    from disk page by page: plain DocDB searches took 40-240 s and timed out
    after a 700k-row backfill (2026-11-27), against ~6 s once the index was
    loaded again (1.8 GB, 3.5-7 s with pg_prewarm). The index used is the
    half-precision one when it is valid, as in search_pgvector, else the
    full-precision one. Best-effort: a missing extension or index is reported,
    never fatal.
    """
    from sqlalchemy import text
    from ..embedding.embedding import hnsw_index_name

    with engine.connect() as conn:
        conn = conn.execution_options(isolation_level="AUTOCOMMIT")
        for table in tables:
            name = None
            for half in (True, False):
                candidate = hnsw_index_name(table, half=half)
                valid = conn.execute(
                    text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:n)"),
                    {"n": f'"{candidate}"'},
                ).scalar()
                if valid:
                    name = candidate
                    break
            if name is None:
                print(f"  {table}: no valid HNSW index, nothing to prewarm")
                continue
            t0 = time.time()
            try:
                blocks = conn.execute(text("SELECT pg_prewarm(CAST(:n AS regclass), 'buffer')"),
                                      {"n": f'"{name}"'}).scalar()
            except Exception as e:  # noqa: BLE001 - extension missing, no privilege
                print(f"  {name}: not prewarmed ({str(e).strip().splitlines()[0][:150]})")
                continue
            print(f"  {name}: {blocks:,} blocks loaded in {time.time() - t0:.1f}s")


def cmd_db_maintain(args):
    """db-maintain's steps, then --prewarm last: after any rebuild that could evict the index again."""
    _db_maintain_steps(args)
    if getattr(args, "prewarm", False):
        from ..database import get_engine
        from sqlalchemy import text
        engine = get_engine()
        with engine.connect() as conn:
            tables = [r[0] for r in conn.execute(text(
                "SELECT tablename FROM pg_tables WHERE schemaname = current_schema() "
                "AND tablename LIKE 'embeddings\\_%' ORDER BY 1"))]
        print("Prewarming vector indexes...")
        _prewarm_vector_indexes(engine, tables)


def _db_maintain_steps(args):
    """Post-bulk-load Postgres bookkeeping: refresh planner statistics
    (ANALYZE), reclaim dead tuple space (VACUUM), and rebuild the pgvector
    IVFFlat indexes with a `lists` value sized to each table's current row
    count.

    IVFFlat index quality is fixed at build time by its `lists` parameter -
    a table that grew substantially since its index was first created (e.g.
    right after a schema was bootstrapped and started empty) keeps whatever
    value it started with unless explicitly rebuilt, which can hurt search
    recall as more rows accumulate. Follows pgvector's own sizing guidance:
    `lists = rows / 1000` for under a million rows, `lists = sqrt(rows)`
    above that.

    Scoped to only the tables this app owns (not a database-wide VACUUM/
    ANALYZE), since a shared Postgres server may host other schemas/tenants
    that this command has no business touching.

    Defaults to just --analyze (safe, fast, doesn't require the exclusive
    locks VACUUM/REINDEX briefly take) if no flags are given.
    """
    from ..database import get_engine
    from ..embedding.db_models import get_embedding_table_name
    from sqlalchemy import text, inspect as sqlalchemy_inspect

    # Same import trick as init_db() (database.py) - forces every model
    # module to register its tables on the shared Base.metadata, so this
    # command sees the app's full static table list without hardcoding it.
    from ..embedding.db_models import Chunk, EmbeddingConfig  # noqa: F401
    from ..search.db_models import SearchLog  # noqa: F401
    from ..eval.db_models import (  # noqa: F401
        EvalGeneration, EvalDataset, EvalAudit, EvalRun, EvalResult, EvalRetrievedDocument,
    )
    from ..graph.db_models import (  # noqa: F401
        GraphNodeType, GraphVerb, GraphNode, GraphRelation, GraphRelationEvidence,
        GraphNodeMap, GraphExtractionLog,
    )
    from ..db_models import Base, ParserComparison, ParserCategories, LLMUsage, ImportRun  # noqa: F401

    do_analyze = args.analyze or not (args.vacuum or args.reindex_vectors or getattr(args, "prewarm", False))
    engine = get_engine()
    inspector = sqlalchemy_inspect(engine)
    existing = set(inspector.get_table_names())

    static_tables = sorted(t for t in Base.metadata.tables if t in existing)

    with engine.connect() as conn:
        embedding_configs = conn.execute(text("SELECT short_name, dimension FROM embedding_configs")).fetchall()
    embedding_tables = [
        (get_embedding_table_name(short_name), dim)
        for short_name, dim in embedding_configs
        if get_embedding_table_name(short_name) in existing
    ]
    all_tables = static_tables + [t for t, _dim in embedding_tables]

    # Summary views for the web UI (document counts, metadata keys): created
    # on first use, refreshed on every run. The import job runs this command
    # after each import, which is what keeps them current.
    from ..database import ensure_summary_views, refresh_summary_views, summary_views_available
    with engine.connect() as conn:
        conn = conn.execution_options(isolation_level="AUTOCOMMIT")
        created = ensure_summary_views(conn)
        if created:
            print(f"Created summary views: {', '.join(created)}")
        if summary_views_available(conn):
            print("Refreshing summary views...")
            refresh_summary_views(conn)
            print("  done.")

    # Indexes the search needs that create_all() cannot add to an existing
    # table (database.SEARCH_INDEXES). Built CONCURRENTLY, so writes go on;
    # only the first run builds anything, later runs just check.
    from ..database import ensure_search_indexes
    with engine.connect() as conn:
        conn = conn.execution_options(isolation_level="AUTOCOMMIT")
        conn.execute(text(f"SET maintenance_work_mem = '{args.maintenance_work_mem}'"))
        conn.execute(text("SET statement_timeout = 0"))
        built = ensure_search_indexes(conn)
        if built:
            print(f"Built search indexes: {', '.join(built)}")

    # The vector index SEARCH_VECTOR_INDEX names (default HNSW), on every
    # embedding table that lacks it. Built CONCURRENTLY; the other kind is
    # never dropped here (kb embedding hnsw-index --drop ivfflat does that).
    # Once the HNSW index is valid the planner uses it. Roll back with
    # SEARCH_VECTOR_INDEX=ivfflat and `kb embedding hnsw-index --drop hnsw`.
    from ...config import get_search_config
    # hnsw-half: the half-precision HNSW index (see hnsw_index_name); a
    # full-precision one next to it is left alone, like the IVFFlat index.
    vector_index = get_search_config()["vector_index"]
    if vector_index in ("hnsw", "hnsw-half"):
        from ..embedding.embedding import _build_hnsw_index, hnsw_index_name
        half = vector_index == "hnsw-half"
        for table, dim in embedding_tables:
            print(f"Checking HNSW index on {table}...")
            if _build_hnsw_index(engine, table, hnsw_index_name(table, half=half),
                                 maintenance_work_mem=args.hnsw_maintenance_work_mem,
                                 parallel_workers=args.parallel_workers,
                                 halfvec_dim=int(dim) if half else None):
                print(f"  built {hnsw_index_name(table, half=half)}.")
            else:
                print("  present.")

    # Guard rail: a document with thousands of chunks crowds every search
    # (the bulk parse once let 103 spreadsheets take 32% of all embeddings,
    # 2026-11-15). EMBED_MAX_TEXT_CHARS prevents it; this shows a slip.
    with engine.connect() as conn:
        big = conn.execute(text(
            "SELECT d.id, d.source_id, d.doc_id, count(*) AS n FROM chunks c "
            "JOIN documents d ON d.id = c.document_id "
            "GROUP BY d.id, d.source_id, d.doc_id HAVING count(*) > :n ORDER BY n DESC LIMIT 20"
        ), {"n": getattr(args, "chunk_warn", 2000)}).fetchall()
    if big:
        print(f"WARNING: {len(big)}{'+' if len(big) == 20 else ''} document(s) with more than "
              f"{getattr(args, 'chunk_warn', 2000):,} chunks (check EMBED_MAX_TEXT_CHARS):")
        for _id, source_id, doc_id, n in big:
            print(f"  {n:7,}  {source_id}/{doc_id}")

    if do_analyze:
        print(f"Running ANALYZE on {len(all_tables)} table(s)...")
        with engine.connect() as conn:
            conn = conn.execution_options(isolation_level="AUTOCOMMIT")
            for table in all_tables:
                conn.execute(text(f'ANALYZE "{table}"'))
        print("  done.")

    if args.vacuum:
        print(f"Running VACUUM on {len(all_tables)} table(s)...")
        with engine.connect() as conn:
            conn = conn.execution_options(isolation_level="AUTOCOMMIT")
            for table in all_tables:
                conn.execute(text(f'VACUUM "{table}"'))
        print("  done.")

    if args.reindex_vectors:
        from ..embedding.embedding import IVFFLAT_NOT_IN_USE
        if get_search_config()["vector_index"] != "ivfflat":
            print(f"--reindex-vectors skipped: {IVFFLAT_NOT_IN_USE}")
            return
        if not embedding_tables:
            print("No embeddings_* tables found, nothing to reindex.")
            return
        print("Rebuilding IVFFlat indexes with a lists value sized to each table's row count...")
        with engine.connect() as conn:
            conn = conn.execution_options(isolation_level="AUTOCOMMIT")
            # IVFFlat's build-time memory need grows with lists (and vector
            # dimension); a properly-sized lists value for a large table
            # routinely exceeds Postgres's default maintenance_work_mem
            # (64MB) - confirmed against prod, 2026-09-20: lists=451 needed
            # 75MB. This is session-scoped and doesn't require superuser,
            # so just raise it for the duration of this connection rather
            # than requiring a server-wide config change.
            conn.execute(text(f"SET maintenance_work_mem = '{args.maintenance_work_mem}'"))
            for table, _dim in embedding_tables:
                count = conn.execute(text(f'SELECT COUNT(*) FROM "{table}"')).scalar()
                if count == 0:
                    print(f"  {table}: 0 rows, skipping")
                    continue
                # pgvector's own guidance: rows/1000 below 1M rows, sqrt(rows) above.
                lists = max(int(count / 1000), 1) if count < 1_000_000 else int(count ** 0.5)
                index_name = f"{table}_vector_idx"
                print(f"  {table}: {count} rows -> lists={lists}")
                conn.execute(text(f'DROP INDEX IF EXISTS "{index_name}"'))
                conn.execute(text(f"""
                    CREATE INDEX "{index_name}"
                    ON "{table}"
                    USING ivfflat (embedding vector_cosine_ops)
                    WITH (lists = {lists})
                """))
        print("  done.")


def cmd_filter_all(args):
    """Run the LLM privacy filter over all unclassified raw documents."""
    try:
        from ..tools import filter_all

        print(f"Running privacy filter for source_id: {args.source_id or 'all'}")
        if args.parser_name:
            print(f"  Using parser: {args.parser_name}")
        if args.model:
            print(f"  Using model: {args.model}")

        result = filter_all(
            source_id=args.source_id,
            parser_name=args.parser_name or "marker",
            model=args.model,
            batch_size=args.batch_size,
            limit=getattr(args, "limit", None),
            delay=args.delay,
        )

        print(f"\n  Completed:")
        print(f"  Processed:    {result['processed']}")
        print(f"  Classified:   {result['filtered']}")
        print(f"  Skipped:      {result['skipped']} (no parsed text or already classified)")
        if result['errors'] > 0:
            print(f"  Errors:       {result['errors']}")
        print(f"\n  Labels assigned in this run:")
        for label, count in result['by_label'].items():
            print(f"    {label:<16} {count}")
    except Exception as e:
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


def cmd_filter_list(args):
    """List documents by privacy label."""
    try:
        from ..database import get_db_session
        from ..db_models import PrivacyFilter, RawDocument
        from sqlalchemy import func

        # Determine which label to show
        if args.private:
            label = PrivacyFilter.LABEL_PRIVATE
        elif args.review:
            label = PrivacyFilter.LABEL_NEEDS_REVIEW
        else:
            label = PrivacyFilter.LABEL_PUBLIC

        with get_db_session() as session:
            query = (
                session.query(PrivacyFilter, RawDocument)
                .join(RawDocument, PrivacyFilter.raw_document_id == RawDocument.id)
                .filter(PrivacyFilter.label == label)
            )
            if args.source_id:
                query = query.filter(RawDocument.source_id == args.source_id)
            query = query.order_by(RawDocument.source_id, RawDocument.doc_id)
            if args.limit:
                query = query.limit(args.limit)
            rows = query.all()

        if not rows:
            print(f"No {label} documents found.")
            return

        if args.json:
            import json
            out = [
                {
                    "raw_document_id": pf.raw_document_id,
                    "source_id": rd.source_id,
                    "doc_id": rd.doc_id,
                    "label": pf.label,
                    "reasoning": pf.reasoning,
                    "model": pf.model,
                    "classified_time": str(pf.created_time)[:19] if pf.created_time else None,
                }
                for pf, rd in rows
            ]
            print(json.dumps(out, indent=2))
            return

        print(f"{'Source':<24}  {'Doc ID':<36}  {'Raw Document ID':<36}  Reasoning")
        print("-" * 140)
        for pf, rd in rows:
            reasoning = (pf.reasoning or "")[:60].replace("\n", " ")
            if pf.reasoning and len(pf.reasoning) > 60:
                reasoning += "…"
            print(f"{(rd.source_id or ''):<24}  {(rd.doc_id or ''):<36}  {rd.id:<36}  {reasoning}")

    except Exception as e:
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


def cmd_filter_stats(args):
    """Show privacy filter classification statistics."""
    try:
        from ..database import get_db_session
        from ..db_models import PrivacyFilter, RawDocument
        from sqlalchemy import func

        with get_db_session() as session:
            total_raw = session.query(func.count(RawDocument.id))
            if args.source_id:
                total_raw = total_raw.filter(RawDocument.source_id == args.source_id)
            total_raw = total_raw.scalar()

            pf_q = session.query(PrivacyFilter)
            if args.source_id:
                pf_q = pf_q.join(RawDocument, PrivacyFilter.raw_document_id == RawDocument.id)\
                            .filter(RawDocument.source_id == args.source_id)

            total_classified = pf_q.count()

            # Counts per label (exclude sentinel error/skipped rows from "classified" tally)
            label_counts = dict(
                session.query(PrivacyFilter.label, func.count(PrivacyFilter.id))
                .join(RawDocument, PrivacyFilter.raw_document_id == RawDocument.id)
                .filter(RawDocument.source_id == args.source_id if args.source_id else True)
                .group_by(PrivacyFilter.label)
                .all()
            )

            # Error sentinels (meta->error = true)
            from sqlalchemy import cast
            from sqlalchemy.dialects.postgresql import JSONB as PG_JSONB
            try:
                error_count = (
                    session.query(func.count(PrivacyFilter.id))
                    .join(RawDocument, PrivacyFilter.raw_document_id == RawDocument.id)
                    .filter(
                        RawDocument.source_id == args.source_id if args.source_id else True,
                        PrivacyFilter.meta["error"].astext == "true",
                    )
                    .scalar() or 0
                )
            except Exception:
                error_count = 0

            # Per-source breakdown
            by_source = (
                session.query(
                    RawDocument.source_id,
                    PrivacyFilter.label,
                    func.count(PrivacyFilter.id),
                )
                .join(RawDocument, PrivacyFilter.raw_document_id == RawDocument.id)
                .filter(RawDocument.source_id == args.source_id if args.source_id else True)
                .group_by(RawDocument.source_id, PrivacyFilter.label)
                .order_by(RawDocument.source_id, PrivacyFilter.label)
                .all()
            )

        unclassified = total_raw - total_classified

        if args.json:
            import json
            print(json.dumps({
                "total_raw": total_raw,
                "total_classified": total_classified,
                "unclassified": unclassified,
                "label_counts": label_counts,
                "error_sentinels": error_count,
            }, indent=2))
            return

        scope = f" (source: {args.source_id})" if args.source_id else " (all sources)"
        print(f"Privacy Filter Statistics{scope}")
        print("=" * 42)
        print(f"  Total raw documents:  {total_raw}")
        print(f"  Classified:           {total_classified}")
        print(f"  Unclassified:         {unclassified}")
        if error_count:
            print(f"  Error sentinels:      {error_count}  (needs_review, error=True in meta)")
        print()

        labels = [PrivacyFilter.LABEL_PUBLIC, PrivacyFilter.LABEL_NEEDS_REVIEW, PrivacyFilter.LABEL_PRIVATE]
        for label in labels:
            count = label_counts.get(label, 0)
            pct = f"{count / total_classified * 100:.1f}%" if total_classified else "-"
            print(f"  {label:<16} {count:>6}  ({pct})")

        if not args.source_id and by_source:
            # Pivot by source
            from collections import defaultdict
            src_data = defaultdict(dict)
            for src, label, cnt in by_source:
                src_data[src][label] = cnt

            print()
            print(f"  {'Source':<28}  {'public':>8}  {'needs_review':>12}  {'private':>8}  {'total':>6}")
            print("  " + "-" * 68)
            for src in sorted(src_data):
                pub = src_data[src].get(PrivacyFilter.LABEL_PUBLIC, 0)
                nr  = src_data[src].get(PrivacyFilter.LABEL_NEEDS_REVIEW, 0)
                prv = src_data[src].get(PrivacyFilter.LABEL_PRIVATE, 0)
                tot = pub + nr + prv
                print(f"  {src:<28}  {pub:>8}  {nr:>12}  {prv:>8}  {tot:>6}")

    except Exception as e:
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


def _resolve_raw_document(session, identifier):
    """The one RawDocument an identifier names: a raw document UUID, a parsed
    document UUID, "source_id/doc_id", or a bare doc_id.

    Visibility is decided per raw file, so a parsed document resolves to its
    raw document. Raises ValueError when nothing matches, or when a doc_id
    matches several raw documents (it is not unique across sources, and a
    re-staged file can leave duplicates) -- pass the raw UUID then.
    """
    from ..db_models import Document, RawDocument

    raw = session.get(RawDocument, identifier)
    if raw is not None:
        return raw
    doc = session.get(Document, identifier)
    if doc is not None:
        if not doc.raw_document_id:
            raise ValueError(
                f"document {identifier} has no raw document; visibility is decided per raw file"
            )
        return session.get(RawDocument, doc.raw_document_id)

    query = session.query(RawDocument)
    if "/" in identifier:
        source_id, doc_id = identifier.split("/", 1)
        query = query.filter(RawDocument.source_id == source_id, RawDocument.doc_id == doc_id)
    else:
        query = query.filter(RawDocument.doc_id == identifier)
    matches = query.limit(11).all()
    if not matches:
        raise ValueError(f"no raw document matches {identifier!r}")
    if len(matches) > 1:
        listing = "\n".join(f"  {r.id}  {r.source_id}/{r.doc_id}" for r in matches[:10])
        raise ValueError(
            f"{identifier!r} matches several raw documents; pass one raw document UUID:\n{listing}"
        )
    return matches[0]


def cmd_visibility_set(args):
    """Record an explicit hide/show decision for one raw document."""
    import getpass
    from ..tools import record_visibility_decision

    if args.visibility_command == "hide":
        visible_search, visible_get = False, args.search_only
    else:
        visible_search, visible_get = True, True

    try:
        with get_db_session() as session:
            raw = _resolve_raw_document(session, args.identifier)
            result = record_visibility_decision(
                raw.id,
                visible_search=visible_search,
                visible_get=visible_get,
                reason=args.reason,
                group_name=args.group,
                meta={"origin": "cli", "user": getpass.getuser()},
                session=session,
            )
            label = f"{raw.source_id}/{raw.doc_id}"
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)

    print(
        f"{label} ({raw.id}): search={'visible' if visible_search else 'hidden'}, "
        f"get={'visible' if visible_get else 'hidden'}, group={args.group}"
    )
    if not result["applied"]:
        print("  note: a newer decision already holds this document; recorded in history only")


def cmd_visibility_list(args):
    """List the current visibility exceptions."""
    from ..db_models import DocumentVisibilityCurrent, RawDocument

    with get_db_session() as session:
        query = (
            session.query(DocumentVisibilityCurrent, RawDocument)
            .join(RawDocument, DocumentVisibilityCurrent.raw_document_id == RawDocument.id)
            .filter(DocumentVisibilityCurrent.group_name == args.group)
        )
        if args.hidden:
            query = query.filter(
                (DocumentVisibilityCurrent.visible_search.is_(False))
                | (DocumentVisibilityCurrent.visible_get.is_(False))
            )
        if args.source_id:
            query = query.filter(RawDocument.source_id == args.source_id)
        query = query.order_by(RawDocument.source_id, RawDocument.doc_id)
        if args.limit:
            query = query.limit(args.limit)
        rows = [
            {
                "raw_document_id": cur.raw_document_id,
                "source_id": raw.source_id,
                "doc_id": raw.doc_id,
                "visible_search": cur.visible_search,
                "visible_get": cur.visible_get,
                "reason": cur.reason,
                "updated_time": str(cur.updated_time)[:19] if cur.updated_time else None,
            }
            for cur, raw in query.all()
        ]

    if args.json:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print("No visibility exceptions.")
        return
    print(f"{'Search':<7} {'Get':<7} {'Source/Doc ID':<60} Reason")
    print("-" * 120)
    for r in rows:
        print(
            f"{'yes' if r['visible_search'] else 'HIDDEN':<7} {'yes' if r['visible_get'] else 'HIDDEN':<7} "
            f"{(r['source_id'] or '') + '/' + (r['doc_id'] or ''):<60} {(r['reason'] or '')[:60]}"
        )


def cmd_visibility_history(args):
    """Show every recorded decision for one raw document, oldest first."""
    from ..db_models import DocumentVisibilityDecision

    try:
        with get_db_session() as session:
            raw = _resolve_raw_document(session, args.identifier)
            decisions = (
                session.query(DocumentVisibilityDecision)
                .filter(DocumentVisibilityDecision.raw_document_id == raw.id)
                .order_by(DocumentVisibilityDecision.seq)
                .all()
            )
            label = f"{raw.source_id}/{raw.doc_id} ({raw.id})"
            rows = [
                {
                    "seq": d.seq,
                    "group_name": d.group_name,
                    "visible_search": d.visible_search,
                    "visible_get": d.visible_get,
                    "reason": d.reason,
                    "run_id": d.run_id,
                    "model": d.model,
                    "meta": d.meta,
                    "created_time": str(d.created_time)[:19] if d.created_time else None,
                }
                for d in decisions
            ]
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)

    if args.json:
        print(json.dumps(rows, indent=2))
        return
    print(label)
    if not rows:
        print("  no decisions recorded (visible)")
        return
    for r in rows:
        origin = (r["meta"] or {}).get("origin") or ("sweep" if r["run_id"] else "")
        print(
            f"  #{r['seq']:<5} {r['created_time']}  group={r['group_name']}  "
            f"search={'yes' if r['visible_search'] else 'HIDDEN'}  get={'yes' if r['visible_get'] else 'HIDDEN'}  "
            f"{origin:<6} {r['reason'] or ''}"
        )


def cmd_visibility_sweep(args):
    """Run a visibility rule; dry run unless --apply."""
    from ..tools import visibility_sweep

    rule_options = {}
    if args.rule == "oversized-spreadsheet":
        rule_options = {"max_chars": args.max_chars, "hide_get": args.hide_get}
    else:
        rule_options = {"hide_get": args.hide_get}

    try:
        result = visibility_sweep(
            args.rule,
            apply=args.apply,
            source_id=args.source_id,
            limit=args.limit,
            group_name=args.group,
            rule_options=rule_options,
        )
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)

    if args.json:
        print(json.dumps(result, indent=2, default=str))
        return

    with get_db_session() as session:
        from ..db_models import RawDocument
        ids = [d["raw_document_id"] for d in result["decisions"]]
        labels = {
            r.id: f"{r.source_id}/{r.doc_id}"
            for r in session.query(RawDocument).filter(RawDocument.id.in_(ids)).all()
        } if ids else {}

    verb = "Recorded" if result["applied"] else "Would record (dry run, nothing written)"
    print(f"Rule {result['rule']}: {result['matched']} matched, "
          f"{result['already_decided']} already decided (skipped)")
    print(f"{verb}: {len(result['decisions'])} decision(s)")
    for d in result["decisions"]:
        search = "visible" if d["visible_search"] else "HIDDEN"
        get_ = "visible" if d["visible_get"] else "HIDDEN"
        print(f"  search={search:<7} get={get_:<7} {labels.get(d['raw_document_id'], d['raw_document_id'])}"
              f"  -- {d['reason']}")
    if result["errors"]:
        print(f"{len(result['errors'])} error(s):")
        for e in result["errors"]:
            print(f"  {e['raw_document_id']}: {e['error']}")
    if result["run_id"]:
        print(f"Run: {result['run_id']}")
    elif not result["applied"] and result["decisions"]:
        print("Re-run with --apply to write these decisions.")


def _text_document_ids(session, identifiers):
    """Text document IDs for --document arguments (each resolved to its raw file)."""
    from ..db_models import Document

    ids = []
    for identifier in identifiers:
        raw = _resolve_raw_document(session, identifier)
        ids += [
            r[0] for r in session.query(Document.id).filter(
                Document.raw_document_id == raw.id, Document.doc_type == "text"
            )
        ]
    return ids


def cmd_visibility_scan(args):
    """Run the LLM sensitivity scan; findings go to review, nothing is hidden."""
    import signal
    import time
    from ..tools import sensitivity_scan
    from ...privacy import sensitivity

    # `timeout` and service stops send SIGTERM: finish like Ctrl-C, so the
    # run row is closed as partial instead of left "running".
    signal.signal(signal.SIGTERM, signal.default_int_handler)

    document_ids = None
    if args.document:
        try:
            with get_db_session() as session:
                document_ids = _text_document_ids(session, args.document)
        except ValueError as e:
            print(f"Error: {e}")
            sys.exit(1)

    last_summary = [time.time()]

    def progress(p):
        row = p["last"]
        done = p["scanned"] + p["errors"]
        if row["status"] == "ok":
            sev = row["max_severity"] or "-"
            print(f"[{done}/{p['selected']}] {sev:<6} {row.get('label', row['document_id'])} "
                  f"({row['windows']} win, {row['seconds']:.0f}s)", flush=True)
        else:
            print(f"[{done}/{p['selected']}] ERROR  {row.get('label', row['document_id'])}: {row['error']}", flush=True)
        if time.time() - last_summary[0] >= 60 or done == p["selected"]:
            last_summary[0] = time.time()
            rate = p["prompt_tokens"] / p["seconds"] if p["seconds"] else 0
            left = p["selected"] - done
            eta = p["seconds"] / done * left / 60 if done else 0
            print(f"  -- {done}/{p['selected']} docs in {p['seconds'] / 60:.1f} min, "
                  f"{rate:,.0f} prompt tok/s, flagged high/medium/low "
                  f"{p['by_severity']['high']}/{p['by_severity']['medium']}/{p['by_severity']['low']}, "
                  f"errors {p['errors']}, ~{eta:.0f} min left", flush=True)

    allowed = tuple(sensitivity.DEFAULT_ALLOWED_HOSTS) + tuple(args.allow_endpoint or ())
    print(f"Sensitivity scan, prompt {sensitivity.PROMPT_VERSION} (findings for review; nothing is hidden)", flush=True)
    try:
        result = sensitivity_scan(
            model=args.model,
            source_id=args.source_id,
            document_ids=document_ids,
            sample=args.sample,
            seed=args.seed,
            limit=args.limit,
            max_minutes=args.max_minutes,
            concurrency=args.concurrency,
            max_chars=args.max_chars,
            window_chars=args.window_chars,
            reasoning_effort=None if args.reasoning_effort == "none" else args.reasoning_effort,
            rescan=args.rescan,
            only_unscanned=args.only_unscanned,
            allowed_hosts=allowed,
            progress=progress,
        )
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nInterrupted: documents in flight finish and are saved; the next run resumes.", flush=True)
        sys.exit(130)

    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        _print_scan_result(result)
    # Documents that failed to scan stay held; a nonzero exit lets the import
    # job report it (PRIVACY FAILED) instead of "privacy scan done".
    if result["errors"]:
        sys.exit(2)


def _print_scan_result(result):
    print()
    print(f"Run {result['run_id']}: {result['status']}"
          + (f" ({result['stopped']})" if result["stopped"] else ""))
    print(f"  Model {result['model']} at {result['endpoint']}")
    print(f"  Selected {result['selected']}, scanned {result['scanned']}, errors {result['errors']}; "
          f"skipped {result['already_scanned']} already scanned, {result['too_large']} over --max-chars")
    print(f"  Documents by highest severity: high {result['by_severity']['high']}, "
          f"medium {result['by_severity']['medium']}, low {result['by_severity']['low']}")
    print(f"  Tokens: {result['prompt_tokens']:,} in, {result['completion_tokens']:,} out, "
          f"{result['seconds'] / 60:.1f} min")
    print("Review with: kb tools visibility findings")


def cmd_visibility_findings(args):
    """List documents the sensitivity scan flagged, with the quoted evidence."""
    from sqlalchemy import func
    from ..db_models import Document, DocumentSensitivityScan, DocumentVisibilityCurrent, RawDocument
    from ...privacy import sensitivity
    from ...privacy.redaction import covered_by_redaction, find_replacements, rules_for

    version = args.prompt_version
    min_rank = sensitivity.SEVERITY_RANK[args.min_severity]
    wanted = [s for s in sensitivity.SEVERITIES if sensitivity.SEVERITY_RANK[s] >= min_rank]

    with get_db_session() as session:
        # Each document's latest scan (of that prompt version, if one is given).
        latest = session.query(
            DocumentSensitivityScan.document_id,
            func.max(DocumentSensitivityScan.created_time).label("t"),
        )
        if version:
            latest = latest.filter(DocumentSensitivityScan.prompt_version == version)
        if args.run:
            latest = latest.filter(DocumentSensitivityScan.run_id == args.run)
        latest = latest.group_by(DocumentSensitivityScan.document_id).subquery()
        base = session.query(DocumentSensitivityScan).join(
            latest,
            (DocumentSensitivityScan.document_id == latest.c.document_id)
            & (DocumentSensitivityScan.created_time == latest.c.t),
        )
        outcome = func.coalesce(DocumentSensitivityScan.max_severity, DocumentSensitivityScan.status)
        counts = dict(base.with_entities(outcome, func.count()).group_by(outcome).all())
        query = (
            base.filter(DocumentSensitivityScan.status == "ok",
                        DocumentSensitivityScan.max_severity.in_(wanted))
            .join(Document, Document.id == DocumentSensitivityScan.document_id)
            .outerjoin(RawDocument, RawDocument.id == DocumentSensitivityScan.raw_document_id)
            .outerjoin(DocumentVisibilityCurrent,
                       (DocumentVisibilityCurrent.raw_document_id == DocumentSensitivityScan.raw_document_id)
                       & (DocumentVisibilityCurrent.group_name == "*"))
            .with_entities(DocumentSensitivityScan, Document.source_id, Document.doc_id,
                           Document.title, Document.title_gen, DocumentVisibilityCurrent)
        )
        rows = []
        covered = 0
        for scan, source_id, doc_id, title, title_gen, current in query.all():
            findings = [f for f in scan.findings or []
                        if sensitivity.SEVERITY_RANK.get(f.get("severity"), 1) >= min_rank
                        and (not args.category or f.get("category") == args.category)]
            if not args.include_covered:
                text = session.query(Document.text).filter(Document.id == scan.document_id).scalar() or ""
                replacements = find_replacements(text, rules_for(scan.raw_document_id))
                kept = [f for f in findings if not covered_by_redaction(f, text, replacements)]
                covered += len(findings) - len(kept)
                findings = kept
            if not findings:
                continue
            rows.append({
                "document_id": scan.document_id,
                "raw_document_id": scan.raw_document_id,
                "label": f"{source_id}/{doc_id}",
                "title": title or title_gen or "",
                "max_severity": scan.max_severity,
                "visibility": None if current is None else
                    {"search": current.visible_search, "get": current.visible_get},
                "findings": findings,
                "run_id": scan.run_id,
                "created_time": str(scan.created_time)[:19],
            })
    rows.sort(key=lambda r: (-sensitivity.SEVERITY_RANK[r["max_severity"]], r["label"]))
    if args.limit:
        rows = rows[:args.limit]

    if args.json:
        print(json.dumps({"prompt_version": version or "latest", "counts": counts, "documents": rows}, indent=2))
        return

    print(f"Latest sensitivity scan per document" + (f", prompt {version}" if version else "")
          + (f", run {args.run}" if args.run else "") + ": "
          + ", ".join(f"{k} {counts.get(k, 0)}" for k in ("high", "medium", "low", "ok", "error")
                      if counts.get(k)) + ("" if counts else "none yet"))
    print("(ok = scanned, nothing found; error = scan failed, retried on the next run)")
    if covered:
        print(f"{covered} finding(s) not shown: a redaction already covers them (--include-covered shows them)")
    print()
    for r in rows:
        vis = ""
        if r["visibility"]:
            vis = (f"  [already decided: search={'yes' if r['visibility']['search'] else 'HIDDEN'}, "
                   f"get={'yes' if r['visibility']['get'] else 'HIDDEN'}]")
        print(f"{r['max_severity'].upper():<6} {r['label']}  {r['title'][:80]}{vis}")
        print(f"       raw document {r['raw_document_id']}")
        for f in r["findings"]:
            mark = "" if f.get("evidence_found") else "  (quote NOT found in text)"
            origin = "  [pattern]" if f.get("source") == "marker" else ""
            print(f"   - {f['severity']:<6} {f['category']}: {f.get('subject', '')}{origin}{mark}")
            print(f"       \"{f.get('evidence', '')[:300]}\"")
            if f.get("span") and f["span"] != f.get("evidence"):
                print(f"       remove: \"{f['span'][:200]}\"")
            if f.get("reason"):
                print(f"       {f['reason']}")
        print()
    if rows:
        print("Decide with: kb tools visibility hide <raw document> --reason ... [--search-only]"
              " or show <raw document> --reason ...")


def cmd_visibility_redact(args):
    """Add spans to redact from MCP output: given with --span, or approved from scan findings."""
    import getpass
    from ..tools import add_redaction, redaction_candidates_from_findings
    from ...privacy import sensitivity

    if not args.span and not args.from_findings:
        print("Error: give --span TEXT (repeatable) and/or --from-findings")
        sys.exit(1)
    if not args.dry_run:
        from ..database import init_db
        init_db(create_tables=True)  # creates document_redactions on first use
    user = getpass.getuser()
    try:
        with get_db_session() as session:
            raw = None if args.all_documents else _resolve_raw_document(session, args.identifier)
            raw_id = raw.id if raw else None
            label = f"{raw.source_id}/{raw.doc_id}" if raw else "every document"
            todo = [
                {"span": s, "label": args.label, "scan_id": None, "origin": "cli", "reason": args.reason}
                for s in (args.span or [])
            ]
            if args.from_findings:
                if raw is None:
                    print("Error: --from-findings needs a document, not --all-documents")
                    sys.exit(1)
                for c in redaction_candidates_from_findings(
                    session, raw_id, prompt_version=sensitivity.PROMPT_VERSION,
                    min_severity=args.min_severity, categories=args.category,
                ):
                    todo.append({
                        "span": c["span"], "label": c["label"], "scan_id": c["scan_id"], "origin": "finding",
                        "reason": args.reason or f"{c['severity']} {c['category']}: {c['reason']}",
                    })
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)

    if not todo:
        print(f"{label}: nothing to redact (findings are restriction notices, already covered by "
              f"a pattern, or not found verbatim in the text)")
        return
    print(f"{label}:")
    for t in todo:
        if args.dry_run:
            print(f"  would redact  [{t['label']}]  {t['span']!r}")
            continue
        try:
            r = add_redaction(
                t["span"], raw_document_id=raw_id, label=t["label"], reason=t["reason"],
                origin=t["origin"], scan_id=t["scan_id"], created_by=user,
            )
        except ValueError as e:
            print(f"  skipped       {t['span']!r}: {e}")
            continue
        state = "redacted     " if r["added"] else "already rule "
        print(f"  {state} [{t['label']}]  {t['span']!r}  (rule {r['id']})")
    if args.dry_run:
        print("Dry run: nothing written.")
    else:
        print("Running servers pick the rules up within a minute.")


def cmd_visibility_unredact(args):
    """Deactivate a redaction rule (kept in history)."""
    from sqlalchemy import func
    from ..db_models import DocumentRedaction
    from ...privacy.redaction import clear_cache

    with get_db_session() as session:
        rule = session.get(DocumentRedaction, args.rule_id)
        if rule is None:
            print(f"Error: no redaction rule {args.rule_id}")
            sys.exit(1)
        if not rule.active:
            print(f"Rule {rule.id} is already inactive")
            return
        rule.active = False
        rule.deactivated_time = func.now()
        span = rule.span
    clear_cache()
    print(f"Deactivated rule {args.rule_id} ({span!r}); servers stop applying it within a minute.")


def cmd_visibility_redactions(args):
    """List redaction rules."""
    from ..db_models import DocumentRedaction, RawDocument

    with get_db_session() as session:
        query = (
            session.query(DocumentRedaction, RawDocument.source_id, RawDocument.doc_id)
            .outerjoin(RawDocument, RawDocument.id == DocumentRedaction.raw_document_id)
        )
        if not args.include_inactive:
            query = query.filter(DocumentRedaction.active.is_(True))
        if args.identifier:
            try:
                raw = _resolve_raw_document(session, args.identifier)
            except ValueError as e:
                print(f"Error: {e}")
                sys.exit(1)
            query = query.filter(DocumentRedaction.raw_document_id == raw.id)
        rows = [
            {
                "id": r.id, "document": f"{src}/{doc}" if src else "* (every document)",
                "raw_document_id": r.raw_document_id, "span": r.span, "label": r.label,
                "active": r.active, "origin": r.origin, "reason": r.reason,
                "created_by": r.created_by, "created_time": str(r.created_time)[:19],
            }
            for r, src, doc in query.order_by(DocumentRedaction.created_time).all()
        ]
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    from ...privacy.redaction import GLOBAL_PATTERNS
    print("Global patterns (always on): " + ", ".join(f"{p.name} [{p.label}]" for p in GLOBAL_PATTERNS))
    print(f"{len(rows)} span rule(s):")
    for r in rows:
        state = "" if r["active"] else "  (inactive)"
        print(f"  {r['id']}  {r['document'][:55]:<55} [{r['label']}] {r['span']!r}{state}")


def cmd_visibility_preview(args):
    """Show what the MCP tools redact or withhold for one document."""
    import re as _re
    from ..db_models import Document
    from ...privacy.redaction import clear_cache, find_replacements, rules_for

    clear_cache()
    try:
        with get_db_session() as session:
            raw = _resolve_raw_document(session, args.identifier)
            docs = session.query(Document.doc_type, Document.doc_id, Document.text).filter(
                Document.raw_document_id == raw.id).all()
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)
    rules = rules_for(raw.id)
    print(f"{raw.source_id}/{raw.doc_id}: {len([r for r in rules if r.raw_document_id])} document rule(s), "
          f"{len([r for r in rules if not r.raw_document_id])} global span rule(s), plus the global patterns")
    withheld = 0
    for doc_type, doc_id, text in docs:
        reps = find_replacements(text or "", rules)
        if doc_type == "image":
            withheld += bool(reps)
            continue
        if not reps:
            continue
        print(f"\n{doc_type} {doc_id}: {len(reps)} redaction(s)")
        for start, end, placeholder in reps[:args.limit]:
            before = _re.sub(r"\s+", " ", text[max(0, start - 60):start])
            after = _re.sub(r"\s+", " ", text[end:end + 40])
            print(f"  ...{before}{placeholder}{after}...")
            print(f"       was: {text[start:end]!r}")
        if len(reps) > args.limit:
            print(f"  ... and {len(reps) - args.limit} more")
    print(f"\nImages withheld from kb_get_image: {withheld} of {sum(1 for d in docs if d[0] == 'image')}")


def cmd_visibility_apply_policy(args):
    """Turn the latest privacy scans into provisional hides and redactions; dry run unless --apply."""
    from ..tools import apply_privacy_policy

    raw_ids = None
    if args.document:
        try:
            with get_db_session() as session:
                raw_ids = [_resolve_raw_document(session, d).id for d in args.document]
        except ValueError as e:
            print(f"Error: {e}")
            sys.exit(1)
    result = apply_privacy_policy(apply=args.apply, raw_document_ids=raw_ids)
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        _print_policy_result(result, verbose=args.verbose)
    # A write that failed leaves its document as it was; exit nonzero so the
    # import job reports PRIVACY FAILED instead of "privacy policy applied".
    if result["applied"] and result.get("errors"):
        sys.exit(2)


def _print_policy_result(result, verbose=False):
    verb = "Applied" if result["applied"] else "Would apply (dry run, nothing written)"
    print(f"{verb}: {result['documents']} document(s) considered")
    print(f"  hide {result['hidden']}, lift {result['lifted']}, redact {result['redactions']} span(s), "
          f"flag {result['flagged']} for review; {result['held']} still held (not fully scanned), "
          f"{result['skipped_human']} left to their manual decision")
    if result.get("errors"):
        print(f"  {len(result['errors'])} error(s): " + "; ".join(e["error"] for e in result["errors"][:3]))
    if not verbose:
        changes = [c for c in result["changes"] if c["visibility"]]
        if changes:
            print("Visibility changes:")
        for c in changes:
            v = c["visibility"]
            state = ("visible (lift)" if v["search"] and v["get"]
                     else "hide search+get" if not v["get"] else "hide search")
            print(f"  {state:<15} {c['label'][:60]:<60} {(c['reasons'] or [''])[0][:70]}")
    else:
        for c in result["changes"]:
            print(f"\n{c['label']}")
            if c["visibility"]:
                print(f"  visibility -> search={'yes' if c['visibility']['search'] else 'HIDDEN'} "
                      f"get={'yes' if c['visibility']['get'] else 'HIDDEN'}")
            for reason in c["reasons"]:
                print(f"  because: {reason}")
            for r in c["redact"]:
                print(f"  redact [{r['label']}] {r['span']!r}")
            for f in c["flag"]:
                print(f"  review: {f}")
    if result["run_id"]:
        print(f"Run: {result['run_id']}")
    elif result["changes"]:
        print("Re-run with --apply to write these (--verbose lists redactions and flags).")


def cmd_visibility_review(args):
    """The privacy review queue: held, provisional and flagged documents."""
    from ..tools import privacy_review_queue

    queue = privacy_review_queue()
    if args.json:
        print(json.dumps(queue, indent=2, default=str))
        return
    sections = [
        ("held", "On hold (waiting for the import job's privacy scan)"),
        ("provisional", "Hidden by the privacy policy, not yet confirmed"),
        ("flagged", "Visible, with findings no redaction covers yet"),
    ]
    for key, heading in sections:
        if args.section and args.section != key:
            continue
        docs = queue[key]
        print(f"\n== {heading}: {len(docs)}")
        for d in docs[:args.limit]:
            s = d["state"] or {}
            state = ("visible" if not s or (s["search"] and s["get"])
                     else "hidden search+get" if not s["get"] else "hidden search")
            since = f" since {s['since']}" if s.get("since") else ""
            print(f"  {d['label'][:70]}  [{state}{since}]  {d['title'][:50]}")
            if s.get("reason") and key != "flagged":
                print(f"     why: {s['reason'][:110]}")
            for f in d["findings"][:args.findings]:
                mark = "redacted" if f["covered"] else f"{f['severity']}"
                print(f"     - [{mark}] {f['category']}: {(f.get('span') or f.get('evidence') or '')[:90]!r}")
            if len(d["findings"]) > args.findings:
                print(f"     ... {len(d['findings']) - args.findings} more")
        if len(docs) > args.limit:
            print(f"  ... {len(docs) - args.limit} more (--limit)")
    print("\nDecide with: confirm / show / hide [--search-only] / redact <doc> --span ...  (or the web page /web/privacy)")


def cmd_visibility_confirm(args):
    """Confirm a provisional (policy) decision as reviewed, keeping its visibility."""
    import getpass
    from ..tools import privacy_review_action

    try:
        with get_db_session() as session:
            raw = _resolve_raw_document(session, args.identifier)
            raw_id, label = raw.id, f"{raw.source_id}/{raw.doc_id}"
        message = privacy_review_action(raw_id, "confirm", user=getpass.getuser(), reason=args.reason)
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)
    print(f"{label}: {message}")


def cmd_export(args):
    """Export documents from a source into a folder hierarchy."""
    try:
        from ..tools import export_source

        print(f"Exporting source_id: {args.source_id} → {args.output_dir}")
        if args.include_private:
            print(f"  Including private documents (→ {args.private_subdir}/)")
        if args.include_needs_review:
            print(f"  Including needs_review documents (→ {args.needs_review_subdir}/)")
        if args.parser_name:
            print(f"  Preferred parser for summaries: {args.parser_name}")

        result = export_source(
            source_id=args.source_id,
            output_dir=args.output_dir,
            parser_name=args.parser_name or "marker",
            include_private=args.include_private,
            include_needs_review=args.include_needs_review,
            private_subdir=args.private_subdir,
            needs_review_subdir=args.needs_review_subdir,
        )

        total = result['exported_public'] + result['exported_needs_review'] + result['exported_private']
        print(f"\n  Completed ({total} document(s) exported):")
        print(f"  Public:             {result['exported_public']}")
        print(f"  Needs review:       {result['exported_needs_review']}"
              + (" (exported)" if args.include_needs_review else " (skipped)"))
        print(f"  Private:            {result['exported_private']}"
              + (" (exported)" if args.include_private else " (skipped)"))
        if result['errors'] > 0:
            print(f"  Errors:             {result['errors']}")
    except Exception as e:
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


def cmd_extract_all(args):
    """Extract knowledge graph relations from all documents matching filters."""
    from ..graph import extract_all

    try:
        print(f"Extracting graph relations from documents...")
        if args.source_id:
            print(f"  Source ID: {args.source_id}")
        if args.parser_id:
            print(f"  Parser ID: {args.parser_id}")
        if args.force:
            print(f"  Force: Re-processing documents with existing relations")
        if args.limit:
            print(f"  Limit: {args.limit} documents")

        result = extract_all(
            source_id=args.source_id,
            parser_id=args.parser_id,
            force=args.force,
            limit=args.limit,
        )

        print(f"\nBatch extraction complete:")
        print(f"  Total documents: {result['total_documents']}")
        print(f"  Processed: {result['processed']}")
        print(f"  Errors: {result['errors']}")
        print(f"  Total relations extracted: {result['total_relations_extracted']}")
        print(f"  Total relations created: {result['total_relations_created']}")
        print(f"  Total relations updated: {result['total_relations_updated']}")
        print(f"  Total relation errors: {result['total_relations_errors']}")

        if result['error_details']:
            print(f"\nError Details:")
            for i, error in enumerate(result['error_details'][:5], 1):
                print(f"  {i}. Document {error.get('document_id', 'unknown')}: {error.get('error', 'Unknown error')}")
            if len(result['error_details']) > 5:
                print(f"  ... and {len(result['error_details']) - 5} more")

    except Exception as e:
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


def cmd_count_tokens(args):
    """Count tokens across all text documents matching the given filters."""
    try:
        from ..db_models import Document
        from ..database import get_db_session
        from ...chunking.chunking import count_tokens

        with get_db_session() as session:
            query = session.query(Document).filter(
                Document.text.isnot(None),
                Document.text != "",
                Document.doc_type != "image",
            )
            if args.source_id:
                query = query.filter(Document.source_id == args.source_id)
            if args.parser_name:
                query = query.filter(Document.parser_id == args.parser_name)

            documents = query.all()

        if not documents:
            print("No documents found matching the given filters.")
            return

        print(f"Counting tokens for {len(documents)} document(s)...")
        token_counts = [count_tokens(doc.text) for doc in documents]
        char_counts = [len(doc.text) for doc in documents]

        def stats(counts):
            total = sum(counts)
            mean = total / len(counts)
            s = sorted(counts)
            n = len(s)
            median = s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2
            std = (sum((c - mean) ** 2 for c in counts) / len(counts)) ** 0.5
            return total, mean, std, median, s[0], s[-1]

        tt, tm, ts, tmed, tmin, tmax = stats(token_counts)
        ct, cm, cs, cmed, cmin, cmax = stats(char_counts)

        print(f"\n  {'':14}  {'Tokens':>14}  {'Chars':>14}")
        print(f"  {'Documents':<14}  {len(documents):>14,}  {len(documents):>14,}")
        print(f"  {'Total':<14}  {tt:>14,}  {ct:>14,}")
        print(f"  {'Mean':<14}  {tm:>14,.1f}  {cm:>14,.1f}")
        print(f"  {'Std':<14}  {ts:>14,.1f}  {cs:>14,.1f}")
        print(f"  {'Median':<14}  {tmed:>14,.1f}  {cmed:>14,.1f}")
        print(f"  {'Min':<14}  {tmin:>14,}  {cmin:>14,}")
        print(f"  {'Max':<14}  {tmax:>14,}  {cmax:>14,}")

    except Exception as e:
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


def _image_row(r) -> str:
    decision = {True: "decorative", False: "content", None: "undecided"}[r["decorative"]]
    by = f" ({r['decided_by']})" if r.get("decided_by") else ""
    what = f" {r['label']}" if r.get("label") else ""
    desc = " ".join((r.get("description") or "").split())[:110]
    return (f"{r['image_hash'][:12]}  {r['copies'] or 0:>5}x {r['documents'] or 0:>4} docs "
            f"{r['entries'] or 0:>4} entries {(r['bytes'] or 0) / 1024:>7.1f} kB  "
            f"{decision}{by}{what}\n    {desc}")


def cmd_images_refresh(args):
    """Hash every image record and count its copies into image_hashes."""
    from ..database import init_db
    from ..images import refresh_registry

    init_db(create_tables=True)
    result = refresh_registry()
    print(f"Hashed {result['hashed']} image record(s); {result['distinct']} distinct images "
          f"({result['added']} new in the registry, {result['updated']} updated).")


def cmd_images_shrink(args):
    """Replace stored image originals by their scaled copy."""
    from ..images import shrink_stored_images

    gb = 2 ** 30

    def progress(r):
        if r["done"] % 500 < 50 or r["done"] == r["candidates"]:
            rate = r["done"] / max(r["elapsed"], 1)
            print(f"  {r['done']}/{r['candidates']}: {r['shrunk']} {'shrunk' if r['applied'] else 'would shrink'}, "
                  f"{r['bytes_before'] / gb:.2f} -> {r['bytes_after'] / gb:.2f} GB, "
                  f"~{(r['candidates'] - r['done']) / rate / 60:.0f} min to go", flush=True)

    print(f"{'Shrinking' if args.apply else 'Dry run (nothing written)'}: images over {args.min_bytes} bytes "
          f"not scaled yet. Selecting candidates (one scan of the image records)...", flush=True)
    try:
        r = shrink_stored_images(min_bytes=args.min_bytes, apply=args.apply, limit=args.limit,
                                 max_minutes=args.max_minutes, pause=args.pause, progress=progress)
    except RuntimeError as e:
        print(f"Error: {e}")
        sys.exit(1)
    verb = "shrunk" if args.apply else "would shrink"
    print(f"{r['checked']} of {r['candidates']} checked: {r['shrunk']} {verb}, "
          f"{r['bytes_before'] / gb:.2f} -> {r['bytes_after'] / gb:.2f} GB "
          f"(saves {(r['bytes_before'] - r['bytes_after']) / gb:.2f} GB), {r['left']} left as they are"
          f"{' (marked, skipped next time)' if args.apply else ''}; {r['elapsed'] / 60:.0f} min.")
    if r["stopped"]:
        print(f"Stopped: {r['stopped']}. Run again to continue.")
    if args.apply and r["shrunk"]:
        print("The space is free inside the database; the files shrink only after VACUUM FULL "
              "(or pg_repack) on documents.")


def cmd_images_classify(args):
    """Ask an LLM which repeated images are decorative (registry only; documents untouched)."""
    from ..images import classify_candidates, classify_images

    if args.dry_run:
        rows = classify_candidates(min_copies=args.min_copies, limit=args.limit,
                                   include_decided=args.include_decided)
        print(f"{len(rows)} image(s) would be classified (>= {args.min_copies} copies).")
        return

    def progress(row, answer):
        if args.verbose:
            mark = "DECORATIVE" if answer["decorative"] else "content   "
            print(f"{mark} {row['image_hash'][:12]} {row['copies']:>5}x  {answer['what']}")

    result = classify_images(min_copies=args.min_copies, limit=args.limit, model=args.model,
                             concurrency=args.concurrency, include_decided=args.include_decided,
                             progress=progress)
    print(f"Classified {result['candidates']} image(s) with {result['model']}: "
          f"{result['decorative']} decorative, {result['content']} content, {result['errors']} error(s).")
    tokens = (result.get("tokens") or {}).get("totals") or {}
    if tokens:
        print(f"Tokens: {tokens.get('prompt_tokens', 0):,} prompt, {tokens.get('completion_tokens', 0):,} "
              f"completion (recorded in llm_usage, stage image_classification).")
    if result.get("first_error"):
        print(f"First error: {result['first_error']}")
    if result["decorative"]:
        print("Review with `kb tools images list --decorative yes`, then `kb tools images apply`.")
    if result["errors"]:
        sys.exit(1)


def cmd_images_list(args):
    """List registry rows for review."""
    from ..images import list_images

    rows = list_images(decorative=args.decorative, min_copies=args.min_copies,
                       decided_by=args.decided_by, limit=args.limit)
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    for r in rows:
        print(_image_row(r))
    print(f"({len(rows)} shown)")


def cmd_images_decide(args):
    """Record a reviewer's decision (final; the classifier never overrides it)."""
    import getpass
    from ..images import decide_images

    try:
        changed = decide_images(args.hashes, decorative=args.decision == "decorative", what=args.what,
                                user=getpass.getuser())
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)
    print(f"Marked {changed} image(s) as {args.decision}. Run `kb tools images apply` to update the documents.")


def cmd_images_apply(args):
    """Demote/restore image records (and, with --parents, their parents' inlined descriptions)."""
    from ..images import apply_image_decisions

    result = apply_image_decisions(apply=args.apply, hashes=args.hash or None, parents=args.parents,
                                   rechunk=not args.no_rechunk, limit_parents=args.limit_parents)
    verb = "Demoted" if args.apply else "Would demote"
    print(f"{verb} {result['demote_images']} image record(s), restore {result['restore_images']}"
          + (f"; {result['parents']} parent document(s), {result['chars_saved']:,} characters of descriptions "
             f"removed" + ("" if args.apply else " (counted over up to 2000 parents)") if args.parents
             else "; parent texts left as they are (--parents to rewrite and re-chunk them)") + ".")
    if result["restore_missing"]:
        print(f"{result['restore_missing']} image(s) marked as content were demoted at parse time and have no "
              f"description to restore; re-parse their documents.")
    for ex in result["examples"]:
        print(f"  e.g. {ex['action']} {ex['image']}: {ex['alt']}")
    if args.apply:
        print(f"Dropped {result['chunks_dropped']} chunk(s)"
              + (f"; re-chunked {result['rechunked']} parent(s)" if args.parents else "")
              + (f", {result['rechunk_errors']} failed (the next embedding sweep retries)"
                 if result["rechunk_errors"] else "") + ".")
    else:
        print("Dry run. Add --apply to change the documents.")


def cmd_check_connections(args):
    """Check that every configured endpoint actually answers."""
    from ...health import run_and_report

    sys.exit(
        run_and_report(
            timeout=args.timeout,
            include_sources=not args.no_sources,
            include_vision=not args.no_vision,
        )
    )


def setup_commands(subparsers):
    """Set up tools and utility commands."""
    # Drop command (top-level, for documents)
    drop_parser = subparsers.add_parser("drop", help="Delete a document (and all its chunks and embeddings)")
    drop_parser.add_argument("document_id", help="Document ID (UUID)")
    drop_parser.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    drop_parser.set_defaults(func=cmd_drop)

    # Logs command with subcommands
    logs_parser = subparsers.add_parser("logs", help="View operation logs")
    logs_subparsers = logs_parser.add_subparsers(dest="logs_command", help="Log types")

    # Search logs subcommand (handled in search_commands.py)
    from .search_commands import cmd_search_logs
    logs_search_parser = logs_subparsers.add_parser("search", help="List recent search logs")
    logs_search_parser.add_argument("--limit", type=int, default=10, help="Maximum number of logs to show (default: 10)")
    logs_search_parser.add_argument("--offset", type=int, default=0, help="Number of logs to skip (default: 0)")
    logs_search_parser.add_argument("--query", help="Filter by query text (partial match)")
    logs_search_parser.add_argument("--embedding-name", help="Filter by embedding name")
    logs_search_parser.add_argument("--json", action="store_true", help="Output as JSON")
    logs_search_parser.add_argument("--verbose", "-v", action="store_true", help="Show detailed information including document IDs")
    logs_search_parser.set_defaults(func=cmd_search_logs)

    # Chunking logs subcommand
    logs_chunking_parser = logs_subparsers.add_parser("chunking", help="Show chunk_and_embed operation logs for a document")
    logs_chunking_parser.add_argument("document_id", help="Document ID to show logs for")
    logs_chunking_parser.add_argument("--json", action="store_true", help="Output as JSON")
    logs_chunking_parser.add_argument("--limit", type=int, help="Maximum number of logs to show (default: all)")
    logs_chunking_parser.set_defaults(func=cmd_logs_chunking)

    # Parsing logs subcommand
    logs_parsing_parser = logs_subparsers.add_parser("parsing", help="Show text extraction/parsing logs for a document")
    logs_parsing_parser.add_argument("document_id", help="Document ID to show logs for")
    logs_parsing_parser.add_argument("--json", action="store_true", help="Output as JSON")
    logs_parsing_parser.add_argument("--limit", type=int, help="Maximum number of logs to show (default: all)")
    logs_parsing_parser.set_defaults(func=cmd_logs_parsing)

    # logs imports
    logs_imports_parser = logs_subparsers.add_parser(
        "imports", help="Show import runs (cron or manual): found/parsed/failed counts, sweep results, errors"
    )
    logs_imports_parser.add_argument("run_id", nargs="?", help="Show details for one run (ID or unique prefix)")
    logs_imports_parser.add_argument("--source", help="Restrict to one source_id (e.g. mu2e-docdb)")
    logs_imports_parser.add_argument("--limit", type=int, default=20, help="Maximum number of runs to list (default: 20)")
    logs_imports_parser.add_argument("--json", action="store_true", help="Output as JSON")
    logs_imports_parser.set_defaults(func=cmd_logs_imports)

    # logs mcp
    logs_mcp_parser = logs_subparsers.add_parser(
        "mcp", help="Show which MCP tools are used how often (calls, sessions, errors, durations)"
    )
    logs_mcp_parser.add_argument("--days", type=float, default=30, help="Look back this many days (default: 30)")
    logs_mcp_parser.add_argument("--all", action="store_true", help="All recorded calls")
    logs_mcp_parser.add_argument("--sessions", action="store_true", help="Also list sessions with their tool counts")
    logs_mcp_parser.add_argument("--limit", type=int, default=30, help="Sessions to list (default: 30)")
    logs_mcp_parser.add_argument("--json", action="store_true", help="Output as JSON")
    logs_mcp_parser.set_defaults(func=cmd_logs_mcp)

    # logs tokens
    logs_tokens_parser = logs_subparsers.add_parser("tokens", help="Show LLM token usage for the knowledge base")
    logs_tokens_parser.add_argument("--document-id", help="Restrict to one document")
    logs_tokens_parser.add_argument("--stage", help="Restrict to one pipeline stage (e.g. image_description)")
    logs_tokens_parser.add_argument("--json", action="store_true", help="Output as JSON")
    logs_tokens_parser.set_defaults(func=cmd_logs_tokens)

    # Tools command (renamed from db-admin)
    tools_parser = subparsers.add_parser("tools", help="Utility tools and functions")
    tools_subparsers = tools_parser.add_subparsers(dest="tools_command", help="Tools commands")

    dedup_parser = tools_subparsers.add_parser("deduplicate", help="Find and remove duplicate documents")
    dedup_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show duplicates without making changes"
    )
    dedup_parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply deduplication (required to make changes)"
    )
    dedup_parser.set_defaults(func=cmd_deduplicate)

    check_parser = tools_subparsers.add_parser(
        "check",
        help="Scan documents for known consistency issues (leaked parser placeholders, etc.)"
    )
    check_parser.add_argument(
        "--check",
        action="append",
        metavar="NAME",
        help="Run only this check (repeatable). Default: run all. See --list-checks."
    )
    check_parser.add_argument(
        "--list-checks",
        action="store_true",
        help="List available check names and exit"
    )
    check_parser.add_argument("--doc-type", help="Restrict to one doc_type (e.g. text, image)")
    check_parser.add_argument("--doc-id", help="Restrict to one doc_id")
    check_parser.add_argument("--source-id", help="Restrict to one source_id")
    check_parser.add_argument("--document-id", help="Restrict to one Document UUID")
    check_parser.add_argument("--json", action="store_true", help="Output issues as JSON")
    check_parser.set_defaults(func=cmd_check)

    parse_all_parser = tools_subparsers.add_parser(
        "parse-all",
        help="Parse, reprocess, or rebuild raw documents for a source_id, in parallel-safe batches"
    )
    parse_all_parser.add_argument("source_id", help="Source identifier to process raw documents for")
    parse_all_parser.add_argument(
        "--parser-name",
        help="Parser to use (default: uses KB_PARSER env var or 'kb-mcp')"
    )
    parse_all_parser.add_argument(
        "--extract-images",
        action="store_true",
        help="Create separate Document objects for extracted images"
    )
    parse_all_parser.add_argument(
        "--describe-images",
        action="store_true",
        help="Generate LLM descriptions for images using vision model"
    )
    parse_all_parser.add_argument(
        "--force-reparse",
        action="store_true",
        help="Also reprocess raw documents that already have a Document, running the "
             "full parse+summary+chunk/embed pipeline (not just parse) and resolving "
             "the existing Document by (source_id, doc_id) so timestamps and chunks "
             "carry over correctly. Without this, only raw documents missing a "
             "Document are processed."
    )
    parse_all_parser.add_argument(
        "--from-stored",
        action="store_true",
        help="Rebuild document text from stored DoclingDocument parser output instead "
             "of re-running the parser (no GPU, no re-fetch), then regenerate summary "
             "and chunks. Reaches documents whose raw file is gone, unlike every other mode."
    )
    parse_all_parser.add_argument(
        "--doc-id",
        action="append",
        dest="doc_ids",
        help="Restrict to specific doc_id(s); repeatable"
    )
    parse_all_parser.add_argument(
        "--exclude-doc-id",
        action="append",
        dest="exclude_doc_ids",
        help="Skip specific doc_id(s), e.g. one known to blow up memory while parsing; repeatable"
    )
    parse_all_parser.add_argument(
        "--exclude-doc-ids-file",
        metavar="PATH",
        help="Skip doc_id(s) listed in this file, one per line ('#'-prefixed lines and "
             "blank lines ignored). Combined with any --exclude-doc-id given. Growing this "
             "file is the preferred way to accumulate known-problematic documents across runs."
    )
    parse_all_parser.add_argument(
        "--empty-only",
        action="store_true",
        help="Only process documents whose existing text is empty. Requires "
             "--force-reparse or --from-stored."
    )
    parse_all_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List what would be processed and exit — no locks taken, no changes made"
    )
    parse_all_parser.add_argument(
        "--no-summary",
        action="store_true",
        help="Skip summary generation (only affects --force-reparse / --from-stored / --full-pipeline)"
    )
    parse_all_parser.add_argument(
        "--no-embed",
        action="store_true",
        help="Skip chunking and embedding (only affects --force-reparse / --from-stored / --full-pipeline)"
    )
    parse_all_parser.add_argument(
        "--full-pipeline",
        action="store_true",
        help="Also run summary/chunk/embed on brand-new documents in this same pass (via ingest()), "
             "instead of leaving that to separate summarize-all/chunk-and-embed-all runs. Useful when "
             "running multiple parse-all workers already, and describe-images makes each document slow "
             "enough that running summarize-all/chunk-and-embed-all as separate concurrent processes "
             "would just contend with these workers over the same document/chunk rows."
    )
    parse_all_parser.add_argument(
        "--batch-size",
        type=int,
        help="Batch size for parallel processing (default: from config, set to large value like 999999 to disable batching)"
    )
    parse_all_parser.add_argument(
        "--limit", "-N",
        type=int,
        metavar="N",
        help="Stop after processing N documents (useful for testing)"
    )
    parse_all_parser.add_argument(
        "--max-file-size-mb",
        type=float,
        metavar="MB",
        help="Skip raw documents larger than this many MB (deferred to a later run)"
    )
    parse_all_parser.set_defaults(func=cmd_parse_all)

    chunk_embed_all_parser = tools_subparsers.add_parser(
        "chunk-and-embed-all",
        help="Chunk and embed all documents for a source_id that don't have chunks yet"
    )
    chunk_embed_all_parser.add_argument("source_id", help="Source identifier to process documents for")
    chunk_embed_all_parser.add_argument(
        "--parser-name",
        help="Only process documents parsed by this parser (e.g., 'marker', 'nougat', 'docling', 'azure')"
    )
    chunk_embed_all_parser.add_argument(
        "--strategy",
        help="Chunking strategy (e.g., 'tokens' or 'slide'). If not specified, uses default."
    )
    chunk_embed_all_parser.add_argument(
        "--embedding-name",
        help="Embedding config short name (e.g., 'openai-small')"
    )
    chunk_embed_all_parser.add_argument(
        "--provider",
        help="Embedding provider (e.g., 'openai', 'voyage')"
    )
    chunk_embed_all_parser.add_argument(
        "--model",
        help="Embedding model name (e.g., 'text-embedding-3-small')"
    )
    chunk_embed_all_parser.add_argument(
        "--no-images",
        action="store_true",
        help="Skip processing image documents"
    )
    chunk_embed_all_parser.add_argument(
        "--no-gist",
        action="store_true",
        help="Don't prepend document gist to chunks (creates separate strategy with _no_gist suffix)"
    )
    chunk_embed_all_parser.add_argument(
        "--no-section-path",
        action="store_true",
        help="Don't prepend section path to chunks (creates separate strategy with _no_section suffix)"
    )
    chunk_embed_all_parser.add_argument(
        "--force",
        action="store_true",
        help="Re-chunk and re-embed documents that already have chunks (drops existing chunks first)"
    )
    chunk_embed_all_parser.set_defaults(func=cmd_chunk_and_embed_all)

    summarize_all_parser = tools_subparsers.add_parser(
        "summarize-all",
        help="Generate summaries for all documents from a source that don't have them yet"
    )
    summarize_all_parser.add_argument("source_id", help="Source identifier to process documents for")
    summarize_all_parser.add_argument(
        "--parser-name",
        help="Only process documents parsed by this parser (e.g., 'marker', 'nougat', 'docling', 'azure')"
    )
    summarize_all_parser.add_argument(
        "--model",
        help="Model name for summary generation (overrides SUMMARY_MODEL env var)"
    )
    summarize_all_parser.add_argument(
        "--no-summary-chunk",
        action="store_true",
        help="Skip creating summary chunks (default: creates summary chunks)"
    )
    summarize_all_parser.add_argument(
        "--embed-summary-chunk",
        action="store_true",
        help="Embed summary chunks after creating them (requires summary chunks to be created)"
    )
    summarize_all_parser.add_argument(
        "--embedding-name",
        help="Embedding config short name for summary chunks (e.g., 'openai-small')"
    )
    summarize_all_parser.add_argument(
        "--provider",
        help="Embedding provider for summary chunks (e.g., 'openai', 'voyage')"
    )
    summarize_all_parser.add_argument(
        "--embedding-model",
        help="Embedding model name for summary chunks (e.g., 'text-embedding-3-small')"
    )
    summarize_all_parser.add_argument(
        "--batch-size",
        type=int,
        default=10,
        help="Commit to DB every N successfully summarized documents (default: 10)"
    )
    summarize_all_parser.add_argument(
        "--doc-types",
        nargs="+",
        default=["text"],
        help="doc_types to summarise (default: text). Pass space-separated to include "
             "more, e.g. --doc-types text section table. Image records are always excluded."
    )
    summarize_all_parser.set_defaults(func=cmd_summarize_all)

    filter_all_parser = tools_subparsers.add_parser(
        "filter-all",
        help="Run the LLM privacy filter over all unclassified raw documents"
    )
    filter_all_parser.add_argument(
        "--source-id",
        help="Only process documents from this source (default: all sources)"
    )
    filter_all_parser.add_argument(
        "--parser-name",
        default="marker",
        help="Parser whose text to use for classification (default: marker)"
    )
    filter_all_parser.add_argument(
        "--model",
        help="LLM model for classification (overrides PRIVACY_FILTER_MODEL env var)"
    )
    filter_all_parser.add_argument(
        "--batch-size",
        type=int,
        default=10,
        help="Documents per batch; each batch is locked so parallel workers don't overlap (default: 10)"
    )
    filter_all_parser.add_argument(
        "--limit", "-N",
        type=int,
        metavar="N",
        help="Stop after processing N documents total (useful for testing)"
    )
    filter_all_parser.add_argument(
        "--delay",
        type=float,
        default=0.0,
        metavar="SECONDS",
        help="Seconds to sleep between batches to avoid rate limits (default: 0)"
    )
    filter_all_parser.set_defaults(func=cmd_filter_all)

    filter_list_parser = tools_subparsers.add_parser(
        "filter-list",
        help="List documents by privacy label"
    )
    label_group = filter_list_parser.add_mutually_exclusive_group()
    label_group.add_argument("--public", action="store_true", help="List public documents (default)")
    label_group.add_argument("--review", action="store_true", help="List needs_review documents")
    label_group.add_argument("--private", action="store_true", help="List private documents")
    filter_list_parser.add_argument("--source-id", help="Filter to a single source")
    filter_list_parser.add_argument("--limit", type=int, help="Maximum number of results")
    filter_list_parser.add_argument("--json", action="store_true", help="Output as JSON")
    filter_list_parser.set_defaults(func=cmd_filter_list)

    filter_stats_parser = tools_subparsers.add_parser(
        "filter-stats",
        help="Show privacy filter classification statistics"
    )
    filter_stats_parser.add_argument(
        "--source-id",
        help="Filter stats to a single source (default: all sources)"
    )
    filter_stats_parser.add_argument(
        "--json", action="store_true",
        help="Output as JSON"
    )
    filter_stats_parser.set_defaults(func=cmd_filter_stats)

    visibility_parser = tools_subparsers.add_parser(
        "visibility",
        help="Hide documents from, or explicitly keep them in, the agent-facing MCP tools",
        description=(
            "Explicit per-raw-document visibility decisions. No decision means visible. "
            "Only kb_search / kb_get (the MCP tools) apply them; the CLI and web UI "
            "always see everything."
        ),
    )
    visibility_subparsers = visibility_parser.add_subparsers(
        dest="visibility_command", help="Visibility commands"
    )
    for name, help_text in (
        ("hide", "Hide a document from kb_search and kb_get"),
        ("show", "Mark a document reviewed and visible (un-hides it, and keeps sweeps from re-flagging it)"),
    ):
        p = visibility_subparsers.add_parser(name, help=help_text)
        p.add_argument(
            "identifier",
            help="Raw document UUID, document UUID, source_id/doc_id, or doc_id",
        )
        p.add_argument("--reason", required=True, help="Why (stored with the decision)")
        p.add_argument("--group", default="*", help="Group the decision applies to (default: * = everyone)")
        if name == "hide":
            p.add_argument(
                "--search-only", action="store_true",
                help="Hide from kb_search only; kb_get can still fetch it",
            )
        p.set_defaults(func=cmd_visibility_set)

    vis_list_parser = visibility_subparsers.add_parser("list", help="List current visibility exceptions")
    vis_list_parser.add_argument("--hidden", action="store_true", help="Only documents hidden from search or get")
    vis_list_parser.add_argument("--source-id", help="Filter to a single source")
    vis_list_parser.add_argument("--group", default="*", help="Group (default: *)")
    vis_list_parser.add_argument("--limit", type=int, help="Maximum number of results")
    vis_list_parser.add_argument("--json", action="store_true", help="Output as JSON")
    vis_list_parser.set_defaults(func=cmd_visibility_list)

    vis_history_parser = visibility_subparsers.add_parser(
        "history", help="Show every decision recorded for one document"
    )
    vis_history_parser.add_argument(
        "identifier", help="Raw document UUID, document UUID, source_id/doc_id, or doc_id",
    )
    vis_history_parser.add_argument("--json", action="store_true", help="Output as JSON")
    vis_history_parser.set_defaults(func=cmd_visibility_history)

    vis_sweep_parser = visibility_subparsers.add_parser(
        "sweep",
        help="Apply a rule across the corpus (dry run unless --apply)",
        description=(
            "Select documents with a rule and record a visibility decision for each one "
            "that has no decision yet. Prints what it would do unless --apply is given."
        ),
    )
    vis_sweep_parser.add_argument(
        "--rule", required=True,
        help="oversized-spreadsheet (built in): spreadsheets over --max-chars, hidden from search; "
             "or a rule from the deployment's privacy configuration (PRIVACY_CONFIG_FILE, default "
             "<venv>/share/kb-mcp/privacy.toml; Mu2e's is cost-report). An unknown name lists them.",
    )
    vis_sweep_parser.add_argument("--apply", action="store_true", help="Write the decisions (default: dry run)")
    vis_sweep_parser.add_argument("--source-id", help="Restrict to a single source")
    vis_sweep_parser.add_argument("--limit", type=int, help="Record at most N decisions")
    vis_sweep_parser.add_argument("--group", default="*", help="Group (default: *)")
    vis_sweep_parser.add_argument(
        "--max-chars", type=int, default=500_000,
        help="oversized-spreadsheet threshold in characters (default: 500000, as the DocDB job's --max-embed-chars)",
    )
    vis_sweep_parser.add_argument(
        "--hide-get", action="store_true",
        help="Also hide from kb_get (default: search only)",
    )
    vis_sweep_parser.add_argument("--json", action="store_true", help="Output as JSON")
    vis_sweep_parser.set_defaults(func=cmd_visibility_sweep)

    vis_scan_parser = visibility_subparsers.add_parser(
        "scan",
        help="LLM scan for content agents should not surface; writes findings for review, hides nothing",
        description=(
            "Read every text document (image descriptions and tables are inline in it) in "
            "overlapping windows with an LLM, and record passages that an agent should not "
            "pass to an external LLM: personnel matters, assessments of people, personal "
            "data, credentials, security details, explicitly restricted material. "
            "Resumable: documents already scanned with the current prompt are skipped. "
            "Document text only goes to allowed endpoints (vllm.fnal.gov and ALCF by default)."
        ),
    )
    vis_scan_parser.add_argument("--model", help="LLM (default: PRIVACY_FILTER_MODEL / DEFAULT_LLM_MODEL)")
    vis_scan_parser.add_argument("--source-id", help="Restrict to a single source")
    vis_scan_parser.add_argument(
        "--document", action="append",
        help="Scan only this document (raw/document UUID, source_id/doc_id or doc_id); repeatable",
    )
    vis_scan_parser.add_argument("--sample", type=int, help="Scan a random sample of N documents")
    vis_scan_parser.add_argument("--seed", type=int, default=0, help="Seed for --sample (default: 0)")
    vis_scan_parser.add_argument("--limit", type=int, help="Scan at most N documents")
    vis_scan_parser.add_argument(
        "--max-minutes", type=float,
        help="Stop starting new documents after this many minutes (in-flight ones finish)",
    )
    vis_scan_parser.add_argument("--concurrency", type=int, default=8, help="Parallel documents (default: 8)")
    vis_scan_parser.add_argument(
        "--max-chars", type=int, default=500_000,
        help="Skip documents with more text than this (default: 500000; the giant spreadsheets)",
    )
    vis_scan_parser.add_argument(
        "--window-chars", type=int, default=24000,
        help="Characters per LLM call (default: 24000, about 6k tokens)",
    )
    vis_scan_parser.add_argument(
        "--reasoning-effort", choices=["low", "medium", "high", "none"], default="low",
        help="Reasoning effort for reasoning models (default: low; none = do not send)",
    )
    vis_scan_parser.add_argument("--rescan", action="store_true", help="Scan again documents already scanned")
    vis_scan_parser.add_argument(
        "--only-unscanned", action="store_true",
        help="Only documents never scanned under any prompt version (the import job's mode)",
    )
    vis_scan_parser.add_argument(
        "--allow-endpoint", action="append", metavar="HOST",
        help="Also allow sending document text to HOST (only for local/approved endpoints); repeatable",
    )
    vis_scan_parser.add_argument("--json", action="store_true", help="Output the summary as JSON")
    vis_scan_parser.set_defaults(func=cmd_visibility_scan)

    vis_findings_parser = visibility_subparsers.add_parser(
        "findings", help="List documents the sensitivity scan flagged, with quoted evidence",
    )
    vis_findings_parser.add_argument(
        "--min-severity", choices=["low", "medium", "high"], default="low",
        help="Lowest severity to show (default: low)",
    )
    vis_findings_parser.add_argument("--category", help="Only findings of this category")
    vis_findings_parser.add_argument("--run", help="Only scans from this run ID")
    vis_findings_parser.add_argument("--prompt-version", help="Only scans of this prompt version (default: each document's latest)")
    vis_findings_parser.add_argument("--limit", type=int, help="Maximum number of documents")
    vis_findings_parser.add_argument(
        "--include-covered", action="store_true",
        help="Also show findings a redaction already covers (global pattern or span rule)",
    )
    vis_findings_parser.add_argument("--json", action="store_true", help="Output as JSON")
    vis_findings_parser.set_defaults(func=cmd_visibility_findings)

    vis_policy_parser = visibility_subparsers.add_parser(
        "apply-policy",
        help="Turn the latest privacy scans into provisional hides and redactions (dry run unless --apply)",
        description=(
            "Applies the privacy policy (docs/guides/privacy.md) to each document's latest scan: "
            "restriction notices and real passwords hide the document, private details and "
            "credentials are redacted, the rest is flagged for review. Lifts the hold on new "
            "documents that scanned clean. Never changes a decision made with hide/show."
        ),
    )
    vis_policy_parser.add_argument("--apply", action="store_true", help="Write the decisions (default: dry run)")
    vis_policy_parser.add_argument("--document", action="append", help="Only this document; repeatable")
    vis_policy_parser.add_argument("--verbose", action="store_true", help="List every redaction and flag too")
    vis_policy_parser.add_argument("--json", action="store_true", help="Output as JSON")
    vis_policy_parser.set_defaults(func=cmd_visibility_apply_policy)

    vis_review_parser = visibility_subparsers.add_parser(
        "review", help="The privacy review queue: held, provisional and flagged documents",
    )
    vis_review_parser.add_argument("--section", choices=["held", "provisional", "flagged"], help="Only one section")
    vis_review_parser.add_argument("--limit", type=int, default=50, help="Documents per section (default: 50)")
    vis_review_parser.add_argument("--findings", type=int, default=3, help="Findings shown per document (default: 3)")
    vis_review_parser.add_argument("--json", action="store_true", help="Output as JSON")
    vis_review_parser.set_defaults(func=cmd_visibility_review)

    vis_confirm_parser = visibility_subparsers.add_parser(
        "confirm", help="Confirm a provisional privacy-policy decision as reviewed (keeps its visibility)",
    )
    vis_confirm_parser.add_argument("identifier", help="Raw document UUID, document UUID, source_id/doc_id, or doc_id")
    vis_confirm_parser.add_argument("--reason", help="Why (default: reviewed by <user>)")
    vis_confirm_parser.set_defaults(func=cmd_visibility_confirm)

    vis_redact_parser = visibility_subparsers.add_parser(
        "redact",
        help="Redact exact text from what the MCP tools return (stored data is unchanged)",
        description=(
            "Add spans to replace with '[redacted: <label>]' in kb_search/kb_get output. "
            "Meeting passcodes, pwd= links, purchase cards and keys are covered by built-in "
            "patterns already. --from-findings takes the spans of the document's latest "
            "sensitivity-scan findings (except restriction notices: hide those documents)."
        ),
    )
    vis_redact_parser.add_argument(
        "identifier", nargs="?",
        help="Raw document UUID, document UUID, source_id/doc_id, or doc_id",
    )
    vis_redact_parser.add_argument("--span", action="append", help="Exact text to redact; repeatable")
    vis_redact_parser.add_argument("--from-findings", action="store_true", help="Redact the spans of the scan findings")
    vis_redact_parser.add_argument(
        "--min-severity", choices=["low", "medium", "high"], default="medium",
        help="--from-findings: lowest severity to take (default: medium)",
    )
    vis_redact_parser.add_argument(
        "--category", action="append",
        help="--from-findings: only these categories (repeatable, e.g. personal_data)",
    )
    vis_redact_parser.add_argument("--label", default="private detail", help="Placeholder label for --span")
    vis_redact_parser.add_argument("--reason", help="Why (stored with the rule)")
    vis_redact_parser.add_argument(
        "--all-documents", action="store_true",
        help="Redact --span in every document instead of one (minimum 6 characters)",
    )
    vis_redact_parser.add_argument("--dry-run", action="store_true", help="Show what would be added")
    vis_redact_parser.set_defaults(func=cmd_visibility_redact)

    vis_unredact_parser = visibility_subparsers.add_parser(
        "unredact", help="Deactivate a redaction rule (it stays in the history)",
    )
    vis_unredact_parser.add_argument("rule_id", help="Rule ID, from `redactions`")
    vis_unredact_parser.set_defaults(func=cmd_visibility_unredact)

    vis_redactions_parser = visibility_subparsers.add_parser("redactions", help="List redaction rules")
    vis_redactions_parser.add_argument("identifier", nargs="?", help="Only rules for this document")
    vis_redactions_parser.add_argument("--include-inactive", action="store_true", help="Also deactivated rules")
    vis_redactions_parser.add_argument("--json", action="store_true", help="Output as JSON")
    vis_redactions_parser.set_defaults(func=cmd_visibility_redactions)

    vis_preview_parser = visibility_subparsers.add_parser(
        "preview", help="Show what the MCP tools redact or withhold for one document",
    )
    vis_preview_parser.add_argument("identifier", help="Raw document UUID, document UUID, source_id/doc_id, or doc_id")
    vis_preview_parser.add_argument("--limit", type=int, default=20, help="Redactions to show per text (default: 20)")
    vis_preview_parser.set_defaults(func=cmd_visibility_preview)

    export_parser = tools_subparsers.add_parser(
        "export",
        help="Export documents from a source into a folder hierarchy"
    )
    export_parser.add_argument("source_id", help="Source identifier to export")
    export_parser.add_argument("output_dir", help="Root output directory (created if missing)")
    export_parser.add_argument(
        "--parser-name",
        default="marker",
        help="Preferred parser for summary/gist/title text (default: marker)"
    )
    export_parser.add_argument(
        "--include-private",
        action="store_true",
        help="Also export private documents into a separate subfolder"
    )
    export_parser.add_argument(
        "--include-needs-review",
        action="store_true",
        help="Also export needs_review documents into a separate subfolder"
    )
    export_parser.add_argument(
        "--private-subdir",
        default="private",
        help="Subfolder name for private documents (default: private)"
    )
    export_parser.add_argument(
        "--needs-review-subdir",
        default="needs_review",
        help="Subfolder name for needs_review documents (default: needs_review)"
    )
    export_parser.set_defaults(func=cmd_export)

    count_tokens_parser = tools_subparsers.add_parser(
        "count-tokens",
        help="Count total tokens across all text documents matching the given filters"
    )
    count_tokens_parser.add_argument("--source-id", help="Filter by source ID")
    count_tokens_parser.add_argument(
        "--parser-name",
        help="Filter by parser (e.g., 'marker', 'nougat', 'docling')"
    )
    count_tokens_parser.set_defaults(func=cmd_count_tokens)

    check_conn_parser = tools_subparsers.add_parser(
        "check-connections",
        help="Check the database, embedding, LLM and source endpoints respond"
    )
    check_conn_parser.add_argument(
        "--timeout", type=float, default=30.0,
        help="Per-request timeout in seconds (default: 30)"
    )
    check_conn_parser.add_argument(
        "--no-sources", action="store_true",
        help="Skip reachability checks for DocDB and the wiki"
    )
    check_conn_parser.add_argument(
        "--no-vision", action="store_true",
        help="Skip the test-image probe of the image-description model"
    )
    check_conn_parser.set_defaults(func=cmd_check_connections)

    list_tables_parser = tools_subparsers.add_parser("list-tables", help="List all database tables")
    list_tables_parser.add_argument("--json", action="store_true", help="Output as JSON")
    list_tables_parser.set_defaults(func=cmd_list_tables)

    drop_table_parser = tools_subparsers.add_parser("drop-table", help="Drop a database table by name")
    drop_table_parser.add_argument("table_name", help="Name of the table to drop")
    drop_table_parser.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    drop_table_parser.set_defaults(func=cmd_drop_table)

    list_raw_parser = tools_subparsers.add_parser("list-raw", help="List raw documents")
    list_raw_parser.add_argument("--source-id", help="Filter by source ID")
    list_raw_parser.add_argument("--limit", type=int, default=50, help="Maximum number of results (default: 50)")
    list_raw_parser.set_defaults(func=cmd_list_raw)

    get_raw_parser = tools_subparsers.add_parser("get-raw", help="Get a raw document by document ID")
    get_raw_parser.add_argument("document_id", help="Document ID (UUID)")
    get_raw_parser.set_defaults(func=cmd_get_raw)

    drop_raw_parser = tools_subparsers.add_parser("drop-raw", help="Delete raw document(s) by ID or source")
    drop_raw_parser.add_argument("raw_document_id", nargs="?", help="Raw document ID (UUID)")
    drop_raw_parser.add_argument("--source-id", help="Delete all raw documents for this source_id")
    drop_raw_parser.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    drop_raw_parser.add_argument(
        "--delete-linked",
        action="store_true",
        help="Also delete all documents linked to this raw document (and their chunks/embeddings)"
    )
    drop_raw_parser.set_defaults(func=cmd_drop_raw)
    drop_parser_parser = tools_subparsers.add_parser(
        "drop-parser",
        help="Bulk-delete all documents for a parser (and optionally a source)"
    )
    drop_parser_parser.add_argument("parser_id", help="Parser ID to delete (e.g. 'nougat', 'docling', 'marker')")
    drop_parser_parser.add_argument("--source-id", help="Restrict deletion to this source ID")
    drop_parser_parser.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    drop_parser_parser.set_defaults(func=cmd_drop_parser)

    # DB session management
    db_sessions_parser = tools_subparsers.add_parser("db-sessions", help="List PostgreSQL sessions idle in transaction")
    db_sessions_parser.set_defaults(func=cmd_db_sessions)

    db_kill_idle_parser = tools_subparsers.add_parser("db-kill-idle", help="Terminate PostgreSQL sessions idle in transaction")
    db_kill_idle_parser.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    db_kill_idle_parser.set_defaults(func=cmd_db_kill_idle)

    db_maintain_parser = tools_subparsers.add_parser(
        "db-maintain",
        help="Post-bulk-load bookkeeping: refresh the web UI's summary views, ANALYZE, VACUUM, and/or rebuild pgvector indexes sized to current row counts",
    )
    db_maintain_parser.add_argument("--analyze", action="store_true", help="Refresh planner statistics (default if no flags given)")
    db_maintain_parser.add_argument("--vacuum", action="store_true", help="Reclaim dead tuple space")
    db_maintain_parser.add_argument("--reindex-vectors", action="store_true", help="Rebuild IVFFlat indexes with lists sized to each table's row count (only with SEARCH_VECTOR_INDEX=ivfflat)")
    db_maintain_parser.add_argument(
        "--maintenance-work-mem", default="512MB",
        help="Session-level maintenance_work_mem for index builds (default: 512MB; a properly-sized IVFFlat index "
             "routinely needs more than Postgres's own 64MB default)",
    )
    db_maintain_parser.add_argument(
        "--chunk-warn", type=int, default=2000,
        help="Warn about documents with more chunks than this (default: 2000)",
    )
    db_maintain_parser.add_argument(
        "--hnsw-maintenance-work-mem", default="6GB",
        help="Session maintenance_work_mem for building a missing HNSW index (default: 6GB; the graph must fit, "
             "~4-5 GB for 2.2M 384-d vectors, or the build is far slower)",
    )
    db_maintain_parser.add_argument(
        "--parallel-workers", type=int, default=None,
        help="Session max_parallel_maintenance_workers for index builds (default: the server's)",
    )
    db_maintain_parser.add_argument(
        "--prewarm", action="store_true",
        help="Last step: load the vector index searches use into shared buffers (pg_prewarm), "
             "so the first searches after a large write do not read it from disk",
    )
    db_maintain_parser.set_defaults(func=cmd_db_maintain)

    # Image registry: repeated and decorative images (kb_mcp.kb.images)
    images_parser = tools_subparsers.add_parser(
        "images",
        help="Find repeated images, classify decorative ones (logos, banners) and demote them",
    )
    images_subparsers = images_parser.add_subparsers(dest="images_command", required=True)

    images_refresh = images_subparsers.add_parser("refresh", help="Hash all image records and count copies per image")
    images_refresh.set_defaults(func=cmd_images_refresh)

    images_classify = images_subparsers.add_parser(
        "classify", help="Ask an LLM which repeated images are decorative (registry only)")
    images_classify.add_argument("--min-copies", type=int, default=3, help="Only images with at least this many copies (default 3)")
    images_classify.add_argument("--limit", type=int, help="At most this many images")
    images_classify.add_argument("--model", help="LLM (default: PARSE_IMAGE_DESCRIPTION_MODEL, the endpoint that described the images)")
    images_classify.add_argument("--concurrency", type=int, default=4)
    images_classify.add_argument("--include-decided", action="store_true",
                                 help="Also re-classify images decided by the vision model or an earlier run (never a reviewer's)")
    images_classify.add_argument("--dry-run", action="store_true", help="Only count the candidates")
    images_classify.add_argument("-v", "--verbose", action="store_true", help="Print each answer")
    images_classify.set_defaults(func=cmd_images_classify)

    images_list = images_subparsers.add_parser("list", help="List images in the registry for review")
    images_list.add_argument("--decorative", choices=["yes", "no", "undecided"])
    images_list.add_argument("--decided-by", choices=["vision", "llm", "review"])
    images_list.add_argument("--min-copies", type=int, default=1)
    images_list.add_argument("--limit", type=int, default=50)
    images_list.add_argument("--json", action="store_true")
    images_list.set_defaults(func=cmd_images_list)

    images_decide = images_subparsers.add_parser("decide", help="Record a reviewer's decision for images (final)")
    images_decide.add_argument("decision", choices=["decorative", "content"])
    images_decide.add_argument("hashes", nargs="+", help="Image hashes (a unique prefix is enough)")
    images_decide.add_argument("--what", help="Label for decorative images, e.g. 'Fermilab logo'")
    images_decide.set_defaults(func=cmd_images_decide)

    images_apply = images_subparsers.add_parser(
        "apply", help="Demote/restore image records to match the registry (dry run by default)")
    images_apply.add_argument("--apply", action="store_true", help="Change the documents")
    images_apply.add_argument("--parents", action="store_true",
                              help="Also swap the inlined descriptions in parent texts for the label and "
                                   "re-chunk/re-embed those parents")
    images_apply.add_argument("--hash", action="append", help="Only this image hash (repeatable)")
    images_apply.add_argument("--limit-parents", type=int, help="At most this many parent documents")
    images_apply.add_argument("--no-rechunk", action="store_true",
                              help="Leave changed parents for the next embedding sweep instead of re-chunking now")
    images_apply.set_defaults(func=cmd_images_apply)

    images_shrink = images_subparsers.add_parser(
        "shrink", help="Replace stored image originals by the scaled copy new images get (dry run by default)")
    images_shrink.add_argument("--apply", action="store_true", help="Change the documents")
    images_shrink.add_argument("--min-bytes", type=int, default=800_000,
                               help="Only images stored larger than this (default 800000: ~93%% of the savings)")
    images_shrink.add_argument("--limit", type=int, help="At most this many images")
    images_shrink.add_argument("--max-minutes", type=float,
                               help="Stop after this long (between batches); the next run continues")
    images_shrink.add_argument("--pause", type=float, default=0.5, help="Seconds between batches of 50 (default 0.5)")
    images_shrink.set_defaults(func=cmd_images_shrink)

    # Extract-all command (for graph relations)
    extract_all_parser = tools_subparsers.add_parser(
        "extract-all",
        help="Extract knowledge graph relations from all documents matching filters"
    )
    extract_all_parser.add_argument(
        "--source-id",
        help="Filter by source ID"
    )
    extract_all_parser.add_argument(
        "--parser-id",
        help="Filter by parser ID"
    )
    extract_all_parser.add_argument(
        "--force",
        action="store_true",
        help="Re-process documents even if they already have relations"
    )
    extract_all_parser.add_argument(
        "--limit",
        type=int,
        help="Maximum number of documents to process"
    )
    extract_all_parser.set_defaults(func=cmd_extract_all)

    # Stats command
    stats_parser = subparsers.add_parser("stats", help="Show knowledge base statistics")
    stats_parser.add_argument(
        "--json",
        action="store_true",
        help="Output statistics as JSON"
    )
    stats_parser.set_defaults(func=cmd_stats)
