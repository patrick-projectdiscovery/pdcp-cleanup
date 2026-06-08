# pdcp-cleanup — Claude Code context

## What this is
A CLI script that prunes stale assets from ProjectDiscovery Cloud Platform (PDCP).
Single-file, no framework. Ships to customers as a standalone Python script + README.

## Key files
- `pdcp_cleanup.py` — the entire tool
- `README.md` — customer-facing docs, stays in sync with the script
- `CHANGELOG.md` — update whenever version bumps

## Versioning
Version string lives in `pdcp_cleanup.py` at the top: `__version__ = "0.2.0"`
Update it, the CHANGELOG, and tag the release when shipping.

## API notes
- List endpoint: `GET /v1/asset/enumerate/contents?time=all_time` — no server-side age filter, all staleness filtering is client-side
- Delete endpoint: `DELETE /v1/assets/{asset_id}` — per-asset, not bulk
- Bulk endpoint (`DELETE /v1/asset/enumerate`) expects enumeration UUIDs, NOT asset IDs — do not use it
- The API does not return `total_results` reliably; pagination stops on empty `data` array

## Architecture decisions
- `threading.local()` for per-thread sessions — `requests.Session` is not thread-safe
- `_safe_retry_after()` for all Retry-After parsing — HTTP-date strings are valid per spec
- `_sanitize_csv()` on name/host only — timestamps always start with a digit, no injection risk
- Safety threshold at 50% stale aborts by default — catches "scans stopped running" scenario

## Testing
No test suite yet. Use `--limit 1` to validate the delete endpoint against a real account before a full run.

## Linting
`ruff check pdcp_cleanup.py`
