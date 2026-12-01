#!/bin/bash
# Incremental Mu2e DocDB update, meant to run unattended from cron. Installed into a release's .venv/bin; in a checkout it is run through
# scripts/cron_docdb_update.sh, which builds the environment first.
#
# Configuration comes from the same places as every other kb-mcp command:
#   release:  KB_ENV_FILE=<deploy-root>/config/kb-mcp.env (required), plus the
#             .env.local and optional credentials.local.sh beside it. The job
#             runs from that directory.
#   checkout: the checkout's .env / .env.local, run from the repo root.
#
# --days 1 on a 12h cadence gives 2x overlap, so one missed or failed run
# doesn't lose a day's worth of documents. --skip-existing makes re-fetching
# an already-seen document a no-op, so the overlap is cheap.
#
# Safe to re-run, and safe if the previous run is still going (flock below
# skips this tick rather than piling up a second run).
#
# For a one-off catch-up over a longer window, override the look-back:
#   DAYS=35 kb-docdb-update.sh
#
# Other environment: KB_DATA_DIR (default /exp/mu2e/data/users/$USER/
# kb-mcp-data), KB_LOG_DIR (default $KB_DATA_DIR/logs), KB_ALCF_HOME (where
# the ALCF/Globus login is stored instead of $HOME), KB_RUN_TRIGGER (recorded
# in the import-run log).

set -uo pipefail

# A release: this script sits in the venv's bin/ next to python, so that venv
# is the environment. A checkout: the wrapper has already activated one.
SELF_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd -P)"
if [ -x "$SELF_DIR/python" ]; then
    export PATH="$SELF_DIR:$PATH"
    # A release has no checkout .env to discover, so without a pinned file the
    # run would start with no configuration at all and only fail at the
    # database check.
    if [ -z "${KB_ENV_FILE:-}" ]; then
        echo "KB_ENV_FILE is required when running from a release (set it in the crontab)" >&2
        exit 2
    fi
fi

# With a pinned env file, run from its directory: the .env.local and the
# credentials hook live there, and so does inference_auth_token.py for the
# ALCF refresh. Otherwise the caller's directory (the repo root) is used.
if [ -n "${KB_ENV_FILE:-}" ]; then
    if [ ! -f "$KB_ENV_FILE" ]; then
        echo "KB_ENV_FILE=$KB_ENV_FILE does not exist" >&2
        exit 2
    fi
    cd "$(dirname "$KB_ENV_FILE")"
fi

DAYS="${DAYS:-1}"
if ! [[ "$DAYS" =~ ^[1-9][0-9]*$ ]]; then
    echo "DAYS must be a positive integer, got '$DAYS'" >&2
    exit 2
fi

KB_DATA="${KB_DATA_DIR:-/exp/mu2e/data/users/$USER/kb-mcp-data}"
# A release has no setup script to point caches away from $HOME, so do it here
# (so cron and a by-hand run behave the same).
if [ -n "${KB_ENV_FILE:-}" ]; then
    export HF_HOME="${HF_HOME:-$KB_DATA/huggingface_cache}"
    export KB_ALCF_HOME="${KB_ALCF_HOME:-$KB_DATA/alcf}"
fi
# Logs go to KB_LOG_DIR when set. The web UI's Imports page can show them if
# its server can read that directory, which it cannot under KB_DATA (mode
# 2700: it also holds the ALCF login). A directory the job creates is made
# readable by the group (2750); the logs themselves hold no secrets.
LOG_DIR="${KB_LOG_DIR:-$KB_DATA/logs}"
if [ ! -d "$LOG_DIR" ]; then
    mkdir -p "$LOG_DIR"
    [ -n "${KB_LOG_DIR:-}" ] && chmod 2750 "$LOG_DIR"
fi
STAMP=$(date +%Y%m%d-%H%M%S)
LOG="$LOG_DIR/docdb-update-${STAMP}.log"

# One run at a time. A cron tick that fires while the previous run is still
# going (slow parse, network hiccup) skips rather than stacking a second run
# on top of it.
LOCK="$LOG_DIR/docdb-update.lock"
exec 9>"$LOCK"
if ! flock -n 9; then
    echo "$(date -Is): another docdb-update run still holds $LOCK — skipping this tick" >&2
    exit 0
fi

{
    echo "host      : $(hostname)"
    echo "started   : $(date -Is)"
    echo "kb-mcp    : $(python3 -c 'import kb_mcp; print(kb_mcp.__version__)' 2>&1) ($(command -v kb-import))"
    if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        echo "git       : $(git rev-parse --short HEAD) ($(git status --porcelain | wc -l) files dirty)"
    fi
    echo "env file  : ${KB_ENV_FILE:-(discovered .env in $PWD)}"
    echo "log       : $LOG"
    echo "days      : $DAYS"
    echo "---"
} > "$LOG"

# 1. Sanity check. A pinned env file beats its .env.local sibling, and the ALCF
# refresh below writes OPENAI_API_KEY / OPENAI_BASE_URL into .env.local. If the
# pinned file sets them too, every refreshed token is silently ignored.
# More generally, any key set in both files takes the pinned file's value, even
# an empty one, which is easy to miss.
env_keys() {
    grep -oE '^[[:space:]]*(export[[:space:]]+)?[A-Za-z_][A-Za-z0-9_]*=' "$1" 2>/dev/null \
        | sed -E 's/^[[:space:]]*(export[[:space:]]+)?//; s/=$//' | sort -u
}
if [ -n "${KB_ENV_FILE:-}" ]; then
    if grep -qE '^[[:space:]]*(export[[:space:]]+)?OPENAI_(API_KEY|BASE_URL)=' "$KB_ENV_FILE"; then
        echo "WARNING: $KB_ENV_FILE sets OPENAI_API_KEY/OPENAI_BASE_URL; they override the refreshed ALCF token in .env.local. Move them to .env.local." >> "$LOG"
    fi
    shared_keys="$(comm -12 <(env_keys "$KB_ENV_FILE") <(env_keys "$(dirname "$KB_ENV_FILE")/.env.local") | tr '\n' ' ')"
    if [ -n "$shared_keys" ]; then
        echo "WARNING: set in both $KB_ENV_FILE and .env.local; the .env.local values are ignored: $shared_keys" >> "$LOG"
    fi
fi

# 1b. Site credentials (optional). Whatever an unattended run needs before it
# can reach the database — obtaining a ticket, exporting a variable — is
# site-specific and deliberately kept out of this repo, in a hook that lives
# beside .env.local (the same place, resolved the same way, as the rest of the
# user's private settings; git-ignored via *.local.sh). The hook is sourced (so
# it can export into this run) with its output in the log, and gets
# KB_ENV_LOCAL (the resolved .env.local path) and KB_DATA; a line starting
# "CREDENTIALS FAILED" marks the run failed. No hook: nothing happens here,
# and a missing credential shows up as a failed database check below.
#
# Refused unless owned by this user and not group/other-writable: it runs with
# this account's credentials, so anyone able to edit it would own them.
KB_ENV_LOCAL="$(python3 -c 'from kb_mcp.config import get_env_local_path; print(get_env_local_path() or "")' 2>>"$LOG")"
CRED_HOOK="${KB_CRED_HOOK:-${KB_ENV_LOCAL:+$(dirname "$KB_ENV_LOCAL")/credentials.local.sh}}"
if [ -n "$CRED_HOOK" ] && [ -f "$CRED_HOOK" ]; then
    if [ ! -O "$CRED_HOOK" ] || [ -n "$(find "$CRED_HOOK" -perm /022)" ]; then
        echo "CREDENTIALS FAILED: refusing to source $CRED_HOOK (not owned by $USER, or group/other-writable)" >> "$LOG"
    else
        # shellcheck source=/dev/null
        source "$CRED_HOOK" >> "$LOG" 2>&1
    fi
fi

# 2. ALCF token: a non-interactive refresh ONLY. kb-import reads the token
# from OPENAI_API_KEY in .env.local, not from the Globus token store, so
# merely checking `inference_auth_token.py get_access_token` isn't enough —
# the fresh token has to be written back. refresh_alcf_token() does exactly
# that, and raises instead of prompting if the stored Globus login itself is
# dead. scripts/setup_alcf.sh is NOT used here: on failure it falls back to
# `inference_auth_token.py authenticate` (an interactive browser login that
# would hang a cron job), and it also reinstalls deps and re-downloads the
# auth script from GitHub on every call. A failed refresh degrades image
# descriptions to placeholders rather than blocking the run (docdb text
# extraction doesn't depend on it), so this warns and continues.
{
    echo "--- ALCF token refresh ---"
    if python3 -c "from kb_mcp.alcf_auth import refresh_alcf_token; refresh_alcf_token('sophia')"; then
        echo "ALCF token refreshed into .env.local"
    else
        echo "WARNING: ALCF token refresh failed — image descriptions will be"
        echo "         degraded (placeholder text) this run. Fix by hand with:"
        echo "         source scripts/setup_alcf.sh"
    fi
    echo "--- connection checks (informational; does not block the run) ---"
    kb-import --check-connections || true
    echo "---"
} >> "$LOG" 2>&1

# 3. The actual incremental import.
#
# Images are embedded: decorative ones (logos, banners) are demoted to a label
# and skipped by the sweep, and kb_search leaves image records out unless a
# filter asks for doc_type. Releases before the image registry must keep
# --no-embed-images, or their sweep re-embeds every demoted image.
#
# --no-embed-tables: tables (~900 unchunked, leftovers of interrupted sweeps)
# are deliberately left for a separate pass.
#
# --delay 1: explicit rather than relying on kb-import's own 0.5s default,
# since this runs unattended twice a day and a slower, more polite pace to
# DocDB matters more here than shaving a few minutes off the run.
#
# No --max-embed-chars: the giant financial spreadsheets (up to 13M chars,
# 11k-43k chunks each) are kept to their summary chunk by
# EMBED_MAX_TEXT_CHARS for every path that chunks, so the flag is no longer
# needed to keep them out of a run; it also left long PDFs and slide decks
# unchunked, which are worth searching. The first run after upgrading
# chunks those (~110 documents, ~150k chunks) and takes longer.
#
# NOTE: auto-embed and auto-summarize (both on by default) sweep the *whole*
# mu2e-docdb backlog for anything still missing chunks/a summary, not just
# the --days 1 window — see chunk_and_embed_all()/summarize_all() in
# kb/tools.py. That's intentional: it's how the historical backlog (see
# memory: DocDB coverage is ~1%) gets caught up over repeated runs.
# Fetching/parsing (the --days-scoped part) is
# unaffected. A prior bug made this sweep re-chunk the same giant
# non-Docling spreadsheets on *every* run forever (chunk_and_embed_all's
# section-strategy backlog query only recognized `section_*` chunks as
# "already done", never the `tokens_*` fallback those documents actually
# get) — fixed by accepting the fallback strategy name too (see the
# accepted_names comment in chunk_and_embed_all).
start=$(date +%s)
export PYTHONUNBUFFERED=1
# Recorded on this run's row in the import-run log (`kb logs imports`), so a
# run can be traced back to how it was started and to this log file.
export KB_RUN_TRIGGER="${KB_RUN_TRIGGER:-cron-script}"
export KB_RUN_LOG="$LOG"
stdbuf -oL -eL kb-import docdb --days "$DAYS" --skip-existing --delay 1 \
    --no-embed-tables >> "$LOG" 2>&1
rc=$?
end=$(date +%s)

# 3w. Wiki sync (docs/guides/wiki.md): bring each wiki source in line with
# its wiki -- new pages added, changed ones re-imported into their existing
# raw document (decisions and redactions stay), deleted ones removed, never
# on a page list that looks broken. Before the privacy step on purpose: new
# and changed pages are held, so 3a scans them this run and releases the
# clean ones like new DocDB documents. Each entry is "source_id|url|auth";
# WIKI_SYNCS="" turns the step off. A Sunday morning run re-imports every
# page (--full): a template edit changes pages without a new revision of
# their own. A failed sync is logged and fails the run; DocDB is unaffected.
WIKI_SYNCS="${WIKI_SYNCS-mu2e-wiki|https://mu2ewiki.fnal.gov|none mu2e-internal-wiki|https://mu2einternalwiki.fnal.gov|sso}"
WIKI_FULL_DAY="${WIKI_FULL_DAY:-7}"        # ISO weekday of the weekly --full run (7: Sunday)
{
    for entry in $WIKI_SYNCS; do
        IFS='|' read -r w_source w_url w_auth <<< "$entry"
        w_full=()
        if [ "$(date +%u)" = "$WIKI_FULL_DAY" ] && [ "$(date +%H)" -lt 12 ]; then
            w_full=(--full)
        fi
        echo "--- wiki sync: $w_source ($w_url, auth $w_auth${w_full:+, full}) ---"
        w_out="$(mktemp)"
        stdbuf -oL -eL kb-import wiki --sync --apply "${w_full[@]}" --auth "$w_auth" \
            --wiki-url "$w_url" --source-id "$w_source" --namespaces 0 > "$w_out" 2>&1
        w_rc=$?
        cat "$w_out"
        # Exit 0 is not enough: a sync whose pages failed one by one still
        # finishes, and says so on its "Done:" line.
        if [ "$w_rc" -eq 0 ] && grep -qE "^Done: .*, 0 failed$" "$w_out"; then
            echo "wiki sync done: $w_source"
        else
            echo "WIKI FAILED: $w_source (exit $w_rc); see above. Nothing is deleted on a broken page list."
        fi
        rm -f "$w_out"
    done
} >> "$LOG" 2>&1
# 3e. ECL attachments (docs/guides/ecl.md): documents attached to recent
# logbook entries, before the privacy step so they are scanned this run.
# ECL_DAYS=0 turns it off; a failure is logged and fails the run.
ECL_DAYS="${ECL_DAYS:-2}"
if [ "$ECL_DAYS" -gt 0 ]; then
    {
        echo "--- ECL attachments (last $ECL_DAYS days) ---"
        if stdbuf -oL -eL kb-import ecl --days "$ECL_DAYS" --skip-existing; then
            echo "ECL import done"
        else
            echo "ECL FAILED: see above"
        fi
    } >> "$LOG" 2>&1
fi

# 3a'. Standing visibility rules (docs/guides/privacy.md): the project-controls
# reports with money or people stay out of search. The rules are configured in
# the release's share/kb-mcp/privacy.toml (from deploy/mu2e-privacy.toml).
# A sweep only decides documents nobody has decided yet, so it is cheap to run every time;
# failing does not fail the run.
{
    for rule in cost-report; do
        echo "--- visibility sweep: $rule ---"
        if kb tools visibility sweep --rule "$rule" --apply; then
            echo "$rule sweep done"
        else
            echo "SWEEP FAILED: $rule; those documents stay in search until a later run"
        fi
    done
} >> "$LOG" 2>&1

# 3a. Privacy (docs/guides/privacy.md), when PRIVACY_HOLD_NEW_DOCUMENTS is on:
# every document this run created is on hold (hidden from the MCP tools)
# from the moment it was inserted. Scan the documents no prompt version has
# scanned yet -- this run's, plus any an earlier run failed on -- with the
# on-prem LLM, then let the policy hide or redact what it found and lift the
# hold on the rest. After step 3 on purpose: the scan reads the summaries
# auto-summarize just wrote. If the LLM is down the documents simply stay
# held and the next run retries them; the import itself is unaffected.
if python3 -c 'import sys; from kb_mcp.config import get_privacy_config; sys.exit(0 if get_privacy_config()["hold_new_documents"] else 1)' 2>>"$LOG"; then
    {
        echo "--- privacy scan ---"
        p_start=$(date +%s)
        if stdbuf -oL -eL kb tools visibility scan --only-unscanned \
                --concurrency "${PRIVACY_SCAN_CONCURRENCY:-4}" --max-minutes "${PRIVACY_SCAN_MAX_MINUTES:-60}"; then
            echo "privacy scan done in $(( $(date +%s) - p_start ))s"
        else
            echo "PRIVACY FAILED: the scan did not run or some documents failed to scan; they stay held until a later run scans them"
        fi
        echo "--- privacy policy ---"
        if kb tools visibility apply-policy --apply; then
            echo "privacy policy applied"
        else
            echo "PRIVACY FAILED: apply-policy did not complete or some writes failed; those documents stay held"
        fi
    } >> "$LOG" 2>&1
else
    echo "--- privacy: off (PRIVACY_HOLD_NEW_DOCUMENTS is not set) ---" >> "$LOG"
fi

# 3b. Database upkeep after the writes: refresh planner statistics and VACUUM
# this app's tables. VACUUM also merges the full-text index's pending list
# (new chunks land there unsorted, and every full-text search scans it until
# it is merged); it was found full on 2026-09-24, four days after autovacuum
# last touched `chunks`. --prewarm then loads the vector index back into
# memory, which the writes pushed out (searches read it from disk otherwise).
# Upkeep failing does not fail the run: the import itself is what matters,
# and the next run retries.
{
    echo "--- db-maintain ---"
    m_start=$(date +%s)
    if kb tools db-maintain --analyze --vacuum --prewarm; then
        echo "db-maintain done in $(( $(date +%s) - m_start ))s"
    else
        echo "WARNING: db-maintain did not complete (the import is unaffected)"
    fi
} >> "$LOG" 2>&1

# 4. Failure detection.
#
# kb-import cannot report failure through its exit status: auto-summarize and
# auto-embed catch their own exceptions and only log them (see the
# `Error during auto-...` handlers in imports/base.py), after which
# imports/cli.py sets `exit_code = 0` unconditionally. So a run whose database
# is unreachable still exits 0 having imported nothing — observed for real on
# the 2026-09-20 18:00 tick, which logged a failed DB check, errors from both
# auto steps, "Successfully processed 0 document(s)", and exit code 0.
#
# With MAILTO="" in the crontab that failure mode is completely silent, so
# until the CLI propagates failures itself, detect them here by scanning this
# run's own log. Checked in severity order; a failed *database* check is fatal
# because nothing can be stored without it, whereas the other connection
# checks are informational (a dead ALCF endpoint only degrades image
# descriptions, which the token-refresh step above already warns about).
failure_reason=""
if grep -qaE "^CREDENTIALS FAILED" "$LOG"; then
    failure_reason="$(grep -aE "^CREDENTIALS FAILED" "$LOG" | head -1)"
elif grep -qaE "ERROR - Error during auto-(summarize|embed)" "$LOG"; then
    failure_reason="auto-summarize/auto-embed raised — see the traceback in the log"
elif grep -qaE "^[[:space:]]*FAIL[[:space:]]+database" "$LOG"; then
    failure_reason="database connection check failed"
elif grep -qaE "^PRIVACY FAILED" "$LOG"; then
    # The import itself worked; its new documents are just still held.
    failure_reason="$(grep -aE "^PRIVACY FAILED" "$LOG" | head -1)"
elif grep -qaE "^WIKI FAILED" "$LOG"; then
    # DocDB is fine; a wiki source was not brought up to date this run.
    failure_reason="$(grep -aE "^WIKI FAILED" "$LOG" | head -1)"
elif grep -qaE "^ECL FAILED" "$LOG"; then
    failure_reason="$(grep -aE "^ECL FAILED" "$LOG" | head -1)"
fi

if [ -n "$failure_reason" ] && [ "$rc" -eq 0 ]; then
    # Distinguish "the tool failed" (rc from kb-import) from "the tool claimed
    # success but the log says otherwise" (rc 1 from here).
    rc=1
fi

# Taken before the footer below is appended, which would otherwise show up in
# its own tail.
last_lines="$(tail -5 "$LOG")"
{
    echo "---"
    echo "finished  : $(date -Is)"
    echo "elapsed   : $(( (end-start)/60 )) min"
    if [ -n "$failure_reason" ]; then
        echo "FAILURE   : $failure_reason"
    fi
    echo "exit code : $rc"
    echo "--- last lines before this footer:"
    echo "$last_lines"
} >> "$LOG" 2>&1

# Also on stderr: invisible under MAILTO="", but makes a manual run and any
# future mail-enabled or wrapper-driven invocation say why it failed.
if [ -n "$failure_reason" ]; then
    echo "$(date -Is): docdb update FAILED — $failure_reason (log: $LOG)" >&2
fi

exit $rc
