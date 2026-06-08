#!/usr/bin/env python3
"""
================================================================================
pdcp_cleanup.py — PDCP Stale Asset Cleanup
================================================================================

Scans your ProjectDiscovery Cloud Platform asset inventory and removes assets
that haven't been seen for a configurable number of days (default: 90).
Dry-run mode is the default — pass --execute to actually delete assets.

USAGE EXAMPLES
--------------
# Dry-run scan (safe, no deletions) — shows what would be removed:
    python pdcp_cleanup.py

# Verbose dry-run — print every stale asset found:
    python pdcp_cleanup.py --verbose

# Export stale assets to CSV for review before deleting:
    python pdcp_cleanup.py --output stale_assets.csv

# Actually delete stale assets (prompts for confirmation):
    python pdcp_cleanup.py --execute

# Execute with no prompt, team-scoped, 60-day threshold:
    python pdcp_cleanup.py --execute --yes --team-id <TEAM_ID> --days 60

# Use a specific API key (instead of env var), smaller batches, slower pace:
    python pdcp_cleanup.py --api-key <KEY> --execute --batch-size 50 --delay 1.0

API REFERENCE
-------------
  Asset inventory:  https://docs.projectdiscovery.io/api-reference/enumerations/get-all-enumerations-contents
  Bulk delete:      https://docs.projectdiscovery.io/api-reference/enumerations/delete-assets-in-bulk
  Asset policies:   https://docs.projectdiscovery.io/api-reference/assets/create-asset-policy

ASSET POLICY ALTERNATIVE
-------------------------
PDCP also supports automated deletion via asset policies:
    POST /v1/asset/policy  with  {"policy_type": "delete", "policies": {...}}
Policies match on attributes (host, port, status_code, technology, labels) and
can run automatically on new discoveries. However, they do NOT support filtering
by "last seen" age (updated_at). For time-based cleanup, this script is the
correct approach.

DELETE APPROACH
----------------
The bulk endpoint DELETE /v1/asset/enumerate expects enumeration UUIDs in
its `asset_ids` field (despite the name), and deletes entire enumerations.
This script instead uses DELETE /v1/assets/{asset_id} to remove individual
stale assets without affecting other assets in the same enumeration.

DEPENDENCIES
------------
  pip install requests

  All other imports are Python standard library: argparse, concurrent.futures,
  csv, datetime, json, logging, os, sys, threading, time, typing.
================================================================================
"""

from __future__ import annotations

__version__ = "0.2.0"

import argparse
import csv
import json
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Iterator, Optional

import requests

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

API_BASE_URL = "https://api.projectdiscovery.io"
LIST_ENDPOINT = "/v1/asset/enumerate/contents"
DELETE_ASSET_ENDPOINT = "/v1/assets/{asset_id}"  # per-asset deletion

DEFAULT_DAYS = 90
DEFAULT_BATCH_SIZE = 100
DEFAULT_PAGE_SIZE = 100
DEFAULT_DELAY = 0.5  # seconds between delete batches
DEFAULT_WORKERS = 5   # concurrent page-fetch threads

MAX_DELETE_RETRIES = 3
MAX_FETCH_RETRIES = 3
RETRY_BASE_DELAY = 1  # seconds — doubles each retry: 1s, 2s, 4s

CSV_HEADERS = ["id", "name", "host", "port", "status_code", "updated_at", "created_at", "enumeration_id"]

# Thread-local storage for per-thread requests.Sessions (FIX 3)
_thread_local = threading.local()

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

log = logging.getLogger("pdcp_cleanup")


def configure_logging(level: str) -> None:
    """Set up structured logging to stdout."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s  %(levelname)-8s  %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
        stream=sys.stdout,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _safe_retry_after(resp: requests.Response, default: int = 30) -> int:
    """
    Parse the Retry-After header safely.

    The HTTP spec allows both integer seconds and HTTP-date strings
    (e.g. "Thu, 05 Jun 2026 12:00:00 GMT"). Fall back to *default*
    if the value is missing or not a plain integer.
    """
    raw = resp.headers.get("Retry-After", str(default))
    try:
        return int(raw)
    except ValueError:
        return default


def _sanitize_csv(value: str) -> str:
    """Prevent spreadsheet formula injection in CSV exports."""
    if value and value[0] in ("=", "+", "-", "@"):
        return "'" + value
    return value


# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------

def build_session(api_key: str, team_id: Optional[str] = None) -> requests.Session:
    """Create a requests.Session pre-loaded with PDCP auth headers."""
    session = requests.Session()
    session.headers.update({
        "X-Api-Key": api_key,
        "Content-Type": "application/json",
        "Accept": "application/json",
    })
    if team_id:
        session.headers["X-Team-Id"] = team_id
    return session


def _get_thread_session(api_key: str, team_id: Optional[str]) -> requests.Session:
    """
    Return a per-thread requests.Session, creating it on first call.

    requests.Session is not documented as thread-safe. This helper uses
    threading.local() so each worker thread in the ThreadPoolExecutor
    gets its own session (reused across calls within that thread).
    """
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = build_session(api_key, team_id)
        _thread_local.session = session
    return session


def validate_api_key(session: requests.Session) -> None:
    """
    Perform a minimal API call to verify the key is valid.
    Raises SystemExit with a clear message on auth failure.
    """
    url = f"{API_BASE_URL}{LIST_ENDPOINT}"
    try:
        resp = session.get(url, params={"time": "all_time", "limit": 1, "offset": 0}, timeout=15)
    except requests.exceptions.SSLError as exc:
        log.error(
            "SSL certificate verification failed connecting to %s.\n"
            "  This is common on macOS. Try one of:\n"
            "    1. Run:  /Applications/Python*/Install\\ Certificates.command\n"
            "    2. Run:  pip install --upgrade certifi\n"
            "  Original error: %s",
            API_BASE_URL, exc,
        )
        sys.exit(1)
    except requests.exceptions.ConnectionError as exc:
        log.error("Network error reaching %s: %s", API_BASE_URL, exc)
        sys.exit(1)
    except requests.exceptions.Timeout:
        log.error("Timeout connecting to %s — check your network connection.", API_BASE_URL)
        sys.exit(1)

    if resp.status_code == 401:
        log.error(
            "Authentication failed (HTTP 401). "
            "Verify your API key at https://cloud.projectdiscovery.io/settings/api-key"
        )
        sys.exit(1)
    if resp.status_code == 403:
        log.error(
            "Forbidden (HTTP 403). Your API key may lack asset inventory permissions. "
            "If this is a team account, make sure --team-id is set correctly."
        )
        sys.exit(1)
    if not resp.ok:
        log.error("Unexpected API response during key validation: HTTP %s — %s", resp.status_code, resp.text[:200])
        sys.exit(1)

    log.debug("API key validated successfully.")


# ---------------------------------------------------------------------------
# Asset listing
# ---------------------------------------------------------------------------

def _fetch_page(api_key: str, team_id: Optional[str], page_size: int, offset: int) -> list[dict]:
    """
    Fetch a single page of assets with retry logic.

    Uses a per-thread session (via threading.local) so the function is
    safe to call from a ThreadPoolExecutor. Retries on transient errors
    (429, 500-504, timeouts) with exponential backoff.

    Returns the data list (empty on last page or after exhausting retries).
    """
    session = _get_thread_session(api_key, team_id)
    url = f"{API_BASE_URL}{LIST_ENDPOINT}"
    params = {"time": "all_time", "limit": page_size, "offset": offset}

    for attempt in range(MAX_FETCH_RETRIES):
        if attempt > 0:
            backoff = RETRY_BASE_DELAY * (2 ** (attempt - 1))
            log.debug("Page offset %d: retry %d/%d in %ds …", offset, attempt, MAX_FETCH_RETRIES - 1, backoff)
            time.sleep(backoff)

        try:
            resp = session.get(url, params=params, timeout=30)
        except requests.exceptions.SSLError as exc:
            log.error(
                "SSL certificate verification failed. "
                "On macOS, run: /Applications/Python*/Install\\ Certificates.command "
                "or: pip install --upgrade certifi\n  Error: %s", exc,
            )
            sys.exit(1)
        except requests.exceptions.Timeout:
            log.warning("Page offset %d: request timed out (attempt %d/%d).", offset, attempt + 1, MAX_FETCH_RETRIES)
            continue
        except requests.exceptions.RequestException as exc:
            log.warning("Page offset %d: request error (attempt %d/%d): %s", offset, attempt + 1, MAX_FETCH_RETRIES, exc)
            continue

        if resp.status_code == 429:
            retry_after = _safe_retry_after(resp)
            log.warning("Page offset %d: rate-limited (429). Waiting %ds …", offset, retry_after)
            time.sleep(retry_after)
            continue

        if resp.status_code in (500, 502, 503, 504):
            log.warning("Page offset %d: server error HTTP %d (attempt %d/%d).", offset, resp.status_code, attempt + 1, MAX_FETCH_RETRIES)
            continue

        if not resp.ok:
            log.error("Asset list API error HTTP %s at offset %d: %s", resp.status_code, offset, resp.text[:300])
            sys.exit(1)

        try:
            body = resp.json()
        except json.JSONDecodeError:
            log.error("Invalid JSON response at offset %d: %s", offset, resp.text[:200])
            sys.exit(1)

        return body.get("data") or []

    log.error("Page offset %d: all %d retries exhausted.", offset, MAX_FETCH_RETRIES)
    sys.exit(1)


def iter_all_assets(
    api_key: str,
    team_id: Optional[str],
    page_size: int,
    workers: int = DEFAULT_WORKERS,
) -> Iterator[dict]:
    """
    Paginate GET /v1/asset/enumerate/contents and yield every asset record.

    Fetches pages concurrently (--workers threads at a time) to overlap
    network latency. Results are yielded in offset order. Each thread uses
    its own requests.Session via threading.local().
    """
    # First page: sequential, to log inventory metadata
    first_data = _fetch_page(api_key, team_id, page_size, 0)

    # Re-fetch metadata for logging (first_data came through the retry path
    # which only returns the data list; grab totals from a quick call)
    session = _get_thread_session(api_key, team_id)
    try:
        meta_resp = session.get(
            f"{API_BASE_URL}{LIST_ENDPOINT}",
            params={"time": "all_time", "limit": 1, "offset": 0},
            timeout=15,
        )
        meta_body = meta_resp.json()
        total_results = meta_body.get("total_results")
        total_pages = meta_body.get("total_pages")
    except Exception:
        total_results = None
        total_pages = None

    log.info(
        "Asset inventory: %s total assets across %s pages (page size %d, %d workers).",
        total_results if total_results else "unknown",
        total_pages if total_pages else "unknown",
        page_size,
        workers,
    )

    if not first_data:
        return

    for asset in first_data:
        yield asset

    if total_results and total_results > 0 and len(first_data) >= total_results:
        return

    # Remaining pages: fetch concurrently in a single long-lived pool (FIX 7)
    offset = len(first_data)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        while True:
            offsets = [offset + i * page_size for i in range(workers)]
            futures = {o: pool.submit(_fetch_page, api_key, team_id, page_size, o) for o in offsets}

            # Process results in offset order
            for o in offsets:
                data = futures[o].result()
                if not data:
                    return
                for asset in data:
                    yield asset

            offset = offsets[-1] + page_size

            # Early stop if we know the total
            if total_results and total_results > 0 and offset >= total_results:
                return


# ---------------------------------------------------------------------------
# Timestamp parsing
# ---------------------------------------------------------------------------

def parse_timestamp(ts: Optional[str], asset_id: int) -> Optional[datetime]:
    """
    Parse an ISO 8601 timestamp string into a timezone-aware datetime (UTC).

    Returns None if the timestamp is missing, empty, or unparseable.
    Logs a warning in those cases — the caller decides whether to skip
    or treat the asset as stale.
    """
    if not ts:
        log.debug("Asset %d has no updated_at timestamp.", asset_id)
        return None

    # Python < 3.11 doesn't handle 'Z' suffix in fromisoformat
    ts_normalised = ts.replace("Z", "+00:00")

    try:
        dt = datetime.fromisoformat(ts_normalised)
    except ValueError:
        # Try a loose parse for non-standard formats like "2024-01-15 10:30:00"
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(ts, fmt)
                break
            except ValueError:
                continue
        else:
            log.warning("Asset %d: unparseable updated_at timestamp %r — skipping.", asset_id, ts)
            return None

    # Attach UTC if timezone-naive
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    return dt


# ---------------------------------------------------------------------------
# Stale asset filtering
# ---------------------------------------------------------------------------

def collect_stale_assets(
    api_key: str,
    team_id: Optional[str],
    page_size: int,
    cutoff: datetime,
    verbose: bool,
    workers: int = DEFAULT_WORKERS,
) -> tuple[list[dict], int]:
    """
    Iterate over the full asset inventory and return assets older than cutoff.

    Returns:
        (stale_assets, total_scanned)
        - stale_assets: list of asset dicts with keys matching CSV_HEADERS
        - total_scanned: total number of asset records examined
    """
    stale: list[dict] = []
    total_scanned = 0
    no_timestamp_count = 0

    log.info("Scanning asset inventory for assets not seen since %s …", cutoff.strftime("%Y-%m-%d"))

    for asset in iter_all_assets(api_key, team_id, page_size, workers):
        total_scanned += 1

        asset_id = asset.get("id", 0)
        updated_raw = asset.get("updated_at") or asset.get("last_seen")  # tolerate field alias
        last_seen = parse_timestamp(updated_raw, asset_id)

        if last_seen is None:
            no_timestamp_count += 1
            log.debug(
                "Asset %d (%s) has no valid updated_at — skipping (not treated as stale).",
                asset_id,
                asset.get("name", ""),
            )
            continue

        if last_seen < cutoff:
            record = {
                "id": str(asset_id),
                "name": _sanitize_csv(asset.get("name", "")),
                "host": _sanitize_csv(asset.get("host", "")),
                "port": str(asset.get("port", "")),
                "status_code": str(asset.get("status_code", "")),
                "updated_at": updated_raw or "",
                "created_at": asset.get("created_at", ""),
                "enumeration_id": asset.get("enumeration_id", ""),
            }
            stale.append(record)
            if verbose:
                log.info(
                    "  STALE  id=%-12s  last_seen=%-24s  %s",
                    record["id"],
                    record["updated_at"],
                    record["name"],
                )

        # Log progress every 1000 assets
        if total_scanned % 1000 == 0:
            log.info("  … scanned %d assets, %d stale so far …", total_scanned, len(stale))

    if no_timestamp_count:
        log.warning(
            "%d asset(s) had no updated_at timestamp and were skipped (not treated as stale). "
            "Use --verbose and --output to inspect them manually.",
            no_timestamp_count,
        )

    return stale, total_scanned


# ---------------------------------------------------------------------------
# Summary printing
# ---------------------------------------------------------------------------

def print_scan_summary(stale: list[dict], total_scanned: int, cutoff: datetime, days: int) -> None:
    """Print a human-readable summary of the scan results."""
    print()
    print("=" * 60)
    print("  PDCP STALE ASSET SCAN SUMMARY")
    print("=" * 60)
    print(f"  Total assets scanned : {total_scanned:,}")
    print(f"  Stale threshold      : {days} days (before {cutoff.strftime('%Y-%m-%d')})")
    print(f"  Stale assets found   : {len(stale):,}")

    if stale:
        # Parse dates for oldest/newest stale
        dates = []
        for a in stale:
            dt = parse_timestamp(a["updated_at"], int(a["id"]))
            if dt:
                dates.append(dt)
        if dates:
            oldest = min(dates).strftime("%Y-%m-%dT%H:%M:%SZ")
            newest = max(dates).strftime("%Y-%m-%dT%H:%M:%SZ")
            print(f"  Oldest stale asset   : {oldest}")
            print(f"  Newest stale asset   : {newest}")

    print("=" * 60)
    print()


# ---------------------------------------------------------------------------
# CSV export
# ---------------------------------------------------------------------------

def export_csv(stale: list[dict], output_path: str) -> None:
    """Write stale asset records to a CSV file."""
    try:
        with open(output_path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=CSV_HEADERS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(stale)
        log.info("Stale asset list exported to: %s  (%d rows)", output_path, len(stale))
    except OSError as exc:
        log.error("Failed to write CSV to %s: %s", output_path, exc)
        sys.exit(1)


# ---------------------------------------------------------------------------
# Per-asset deletion
# ---------------------------------------------------------------------------

def delete_single_asset(
    session: requests.Session,
    asset_id: str,
    asset_name: str,
) -> bool:
    """
    Delete a single enumerated asset via DELETE /v1/assets/{asset_id}.

    Uses the per-asset endpoint (the same path prefix used by the label
    management endpoints). This deletes only the specified asset, not
    the entire parent enumeration.

    Returns True on success, False on unrecoverable failure after retries.
    """
    url = f"{API_BASE_URL}{DELETE_ASSET_ENDPOINT}".format(asset_id=asset_id)
    attempt = 0
    rate_limit_retries = 0
    max_rate_limit_retries = 5

    while attempt <= MAX_DELETE_RETRIES:
        if attempt > 0:
            backoff = RETRY_BASE_DELAY * (2 ** (attempt - 1))
            log.debug("Asset %s: retry %d/%d in %ds …", asset_id, attempt, MAX_DELETE_RETRIES, backoff)
            time.sleep(backoff)

        try:
            resp = session.delete(url, timeout=30)
        except requests.exceptions.Timeout:
            log.warning("Asset %s: request timed out.", asset_id)
            attempt += 1
            continue
        except requests.exceptions.RequestException as exc:
            log.error("Asset %s: network error: %s", asset_id, exc)
            attempt += 1
            continue

        if resp.status_code in (200, 204):
            log.debug("Asset %s (%s): deleted.", asset_id, asset_name)
            return True

        if resp.status_code == 429:
            rate_limit_retries += 1
            if rate_limit_retries > max_rate_limit_retries:
                log.error("Asset %s: hit rate limit %d times — giving up.", asset_id, rate_limit_retries)
                return False
            retry_after = _safe_retry_after(resp)
            log.warning("Asset %s: rate-limited (429). Waiting %ds …", asset_id, retry_after)
            time.sleep(retry_after)
            continue

        if resp.status_code in (400, 404, 422):
            log.error(
                "Asset %s (%s): API rejected deletion (HTTP %d): %s",
                asset_id, asset_name, resp.status_code, resp.text[:200],
            )
            return False

        if resp.status_code in (500, 502, 503, 504):
            log.warning("Asset %s: server error HTTP %d — will retry.", asset_id, resp.status_code)
            attempt += 1
            continue

        log.error("Asset %s: unexpected HTTP %d: %s", asset_id, resp.status_code, resp.text[:200])
        attempt += 1

    log.error("Asset %s: all %d retries exhausted.", asset_id, MAX_DELETE_RETRIES)
    return False


def delete_stale_assets(
    session: requests.Session,
    stale: list[dict],
    batch_size: int,
    delay: float,
) -> tuple[int, int]:
    """
    Delete stale assets individually via DELETE /v1/assets/{asset_id}.

    Iterates over each stale asset and sends a per-asset DELETE request.
    Pauses --delay seconds between every --batch-size requests to avoid
    rate limiting. Handles Ctrl+C gracefully with a partial summary.

    Returns:
        (total_deleted, total_failed) counts.
    """
    total = len(stale)
    total_deleted = 0
    total_failed = 0
    consecutive_failures = 0
    max_consecutive_failures = 10
    start_time = time.monotonic()
    idx = 0

    log.info("Beginning deletion: %d individual asset(s) …", total)

    try:
        for idx, asset in enumerate(stale, start=1):
            asset_id = asset["id"]
            asset_name = asset.get("name", "")
            success = delete_single_asset(session, asset_id, asset_name)

            if success:
                total_deleted += 1
                consecutive_failures = 0
            else:
                total_failed += 1
                consecutive_failures += 1

                # Fail fast: if the very first delete fails, the endpoint likely
                # doesn't work — abort instead of churning through thousands of errors
                if idx == 1:
                    log.error(
                        "First asset deletion failed. The DELETE /v1/assets/{id} "
                        "endpoint may not be available for your PDCP account or API "
                        "version. Aborting to avoid wasting time on repeated failures."
                    )
                    return total_deleted, total_failed

                # Abort on cascading failures (after at least one success)
                if total_deleted > 0 and consecutive_failures >= max_consecutive_failures:
                    log.error(
                        "%d consecutive failures — something is wrong. "
                        "Aborting. %d deleted successfully before the failures began.",
                        consecutive_failures, total_deleted,
                    )
                    return total_deleted, total_failed

            # Progress report every batch_size assets
            if idx % batch_size == 0 or idx == total:
                elapsed = time.monotonic() - start_time
                print(
                    f"  Progress: {idx}/{total} processed "
                    f"({total_deleted} deleted, {total_failed} failed, {elapsed:.0f}s elapsed)",
                    flush=True,
                )

            # Pause every batch_size requests to respect rate limits
            if idx % batch_size == 0 and idx < total:
                time.sleep(delay)

    except KeyboardInterrupt:
        remaining = total - idx
        log.warning(
            "Interrupted! %d deleted, %d failed, %d remaining out of %d total.",
            total_deleted, total_failed, remaining, total,
        )

    return total_deleted, total_failed


# ---------------------------------------------------------------------------
# User confirmation
# ---------------------------------------------------------------------------

def prompt_confirmation(count: int) -> bool:
    """
    Interactively ask the user to confirm deletion.
    Returns True if user typed 'y' or 'yes', False otherwise.
    """
    print()
    print(f"  ⚠  You are about to PERMANENTLY DELETE {count:,} asset(s) from PDCP.")
    print("     This action cannot be undone.")
    print()
    answer = input("  Type 'y' or 'yes' to confirm, anything else to cancel: ").strip().lower()
    return answer in ("y", "yes")


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    """Parse and validate command-line arguments."""
    parser = argparse.ArgumentParser(
        prog="pdcp_cleanup.py",
        description=(
            "Remove PDCP assets that haven't been seen for a configurable number of days.\n"
            "Dry-run mode is the default — pass --execute to actually delete assets."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python pdcp_cleanup.py                              # dry-run scan\n"
            "  python pdcp_cleanup.py --verbose --output out.csv  # inspect + export\n"
            "  python pdcp_cleanup.py --execute                    # delete with prompt\n"
            "  python pdcp_cleanup.py --execute --yes --days 60   # non-interactive\n"
        ),
    )

    parser.add_argument(
        "--api-key",
        default=os.environ.get("PDCP_API_KEY", ""),
        metavar="KEY",
        help="PDCP API key (default: $PDCP_API_KEY env var)",
    )
    parser.add_argument(
        "--team-id",
        default=os.environ.get("PDCP_TEAM_ID", ""),
        metavar="ID",
        help="Team ID for team-scoped inventory (default: $PDCP_TEAM_ID env var)",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_DAYS,
        metavar="N",
        help=f"Remove assets not seen for this many days (default: {DEFAULT_DAYS})",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        metavar="N",
        help=f"Number of delete requests before pausing (default: {DEFAULT_BATCH_SIZE})",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=DEFAULT_PAGE_SIZE,
        metavar="N",
        help=f"Assets fetched per page (default: {DEFAULT_PAGE_SIZE}, max: 100)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        metavar="SECS",
        help=f"Seconds to sleep between delete batches (default: {DEFAULT_DELAY})",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        metavar="N",
        help=f"Concurrent threads for fetching asset pages (default: {DEFAULT_WORKERS})",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually perform deletions (without this flag the script only dry-runs)",
    )
    parser.add_argument(
        "--yes", "-y",
        action="store_true",
        help="Skip the interactive confirmation prompt when --execute is set",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Override safety checks (high stale percentage, low --days with --yes)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        metavar="N",
        help="Only delete the first N stale assets (0 = no limit). Useful for testing.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print every stale asset as it is found",
    )
    parser.add_argument(
        "--output",
        metavar="FILE.csv",
        help="Write stale asset list to a CSV file before deleting",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        metavar="LEVEL",
        help="Logging verbosity: DEBUG | INFO | WARNING | ERROR (default: INFO)",
    )

    args = parser.parse_args()

    # Validate API key
    if not args.api_key:
        parser.error(
            "No API key provided. Set the PDCP_API_KEY environment variable "
            "or pass --api-key <KEY>.\n"
            "  Get your key at: https://cloud.projectdiscovery.io/settings/api-key"
        )

    # Validate numeric ranges
    if args.days < 1:
        parser.error("--days must be a positive integer.")
    if args.batch_size < 1 or args.batch_size > 500:
        parser.error("--batch-size must be between 1 and 500.")
    if args.page_size < 1 or args.page_size > 100:
        parser.error("--page-size must be between 1 and 100.")
    if args.delay < 0:
        parser.error("--delay must be non-negative.")
    if args.workers < 1 or args.workers > 20:
        parser.error("--workers must be between 1 and 20.")
    if args.limit < 0:
        parser.error("--limit must be non-negative.")

    return args


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> int:
    """
    Main entry point.

    Exit codes:
        0  — success (dry-run completed, or deletions completed successfully)
        1  — error (API failure, network error, invalid arguments)
        2  — user cancelled (declined confirmation prompt)
    """
    args = parse_args()
    configure_logging(args.log_level)

    now_utc = datetime.now(tz=timezone.utc)
    cutoff = now_utc - timedelta(days=args.days)

    log.info("PDCP Stale Asset Cleanup v%s", __version__)
    log.info("  API key   : %s…****", args.api_key[:4])
    log.info("  Team ID   : %s", args.team_id or "(none — personal account)")
    log.info("  Threshold : %d days (cutoff: %s)", args.days, cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"))
    log.info("  Mode      : %s", "EXECUTE" if args.execute else "DRY-RUN")
    log.info("")

    # Build authenticated session (used for validation and deletion;
    # the scan phase uses per-thread sessions via threading.local)
    api_key = args.api_key
    team_id = args.team_id or None
    session = build_session(api_key, team_id)

    # Validate credentials before doing any real work
    validate_api_key(session)

    # Scan for stale assets
    stale, total_scanned = collect_stale_assets(api_key, team_id, args.page_size, cutoff, args.verbose, args.workers)

    # Print summary
    print_scan_summary(stale, total_scanned, cutoff, args.days)

    if not stale:
        log.info("No stale assets found. Nothing to do.")
        return 0

    # -----------------------------------------------------------------------
    # Safety checks
    # -----------------------------------------------------------------------

    # 1. Dangerously low --days threshold
    if args.days < 7:
        log.warning(
            "⚠  --days %d is very aggressive — assets not seen in the last "
            "%d day(s) will be deleted. Double-check the stale list before proceeding.",
            args.days, args.days,
        )

    if args.days < 30 and args.yes and not args.force:
        log.error(
            "Refusing to auto-confirm (--yes) with --days %d. "
            "A threshold under 30 days risks deleting assets that are still "
            "in active scan rotation. Add --force to override.",
            args.days,
        )
        return 1

    # 2. High stale percentage — catches the "scans stopped running" scenario
    if total_scanned > 0:
        stale_pct = len(stale) / total_scanned * 100
        if stale_pct > 50 and not args.force:
            log.error(
                "⚠  %.0f%% of your inventory (%d / %d) is flagged as stale. "
                "This usually means discovery scans have stopped running, not "
                "that half your assets should be deleted.\n"
                "  Verify your scans are active before proceeding. "
                "Add --force to override this check.",
                stale_pct, len(stale), total_scanned,
            )
            return 1

    # 3. Auto-export CSV when executing (audit trail)
    if args.execute and not args.output:
        auto_csv = f"pdcp_stale_{datetime.now(tz=timezone.utc).strftime('%Y%m%d_%H%M%S')}.csv"
        log.info("Auto-exporting stale asset list to %s (audit trail).", auto_csv)
        export_csv(stale, auto_csv)
        args.output = auto_csv
    elif args.output:
        export_csv(stale, args.output)

    # Dry-run path
    if not args.execute:
        print("  *** DRY RUN — no assets were deleted ***")
        print(f"  Re-run with --execute to delete {len(stale):,} stale asset(s).")
        print()
        if args.output:
            print(f"  Asset list saved to: {args.output}")
        return 0

    # Confirm before deleting (unless --yes supplied)
    if not args.yes:
        if not prompt_confirmation(len(stale)):
            print()
            print("  Deletion cancelled.")
            return 2

    # Execute deletions
    delete_targets = stale
    if args.limit and args.limit < len(stale):
        delete_targets = stale[:args.limit]
        log.info("--limit %d: only deleting the first %d of %d stale assets.", args.limit, args.limit, len(stale))

    print()
    total_deleted, total_failed = delete_stale_assets(
        session, delete_targets, args.batch_size, args.delay
    )

    # Final summary
    print()
    print("=" * 60)
    print("  DELETION COMPLETE")
    print("=" * 60)
    print(f"  Successfully deleted : {total_deleted:,}")
    print(f"  Failed               : {total_failed:,}")
    if args.output:
        print(f"  Asset list CSV       : {args.output}")
    print("=" * 60)
    print()

    return 0 if total_failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
