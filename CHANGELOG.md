# Changelog

All notable changes to this project will be documented here.

## [0.3.0] - 2026-06-08

### Added
- Enumeration freshness check: before deleting, groups stale assets by enumeration_id and checks whether each parent enumeration has completed recently
- If an enumeration hasn't run since before the staleness cutoff, offers to re-trigger discovery via `POST /v1/asset/enumerate/{id}/rescan`
- After rescans complete, re-scans the full asset inventory and drops any assets that were refreshed — only truly stale assets proceed to deletion
- `--no-rescan` flag to skip the enumeration freshness check entirely
- Rescan polling with configurable timeout (600s default) and 30s poll interval

## [0.2.0] - 2026-05-29

### Fixed
- Pagination stopped after 100 assets due to missing `total_results` field in API response
- `end_date` query parameter corrupted `updated_at` timestamps, causing 0 stale assets found
- Bulk delete endpoint (`DELETE /v1/asset/enumerate`) expects enumeration UUIDs, not asset IDs — switched to per-asset `DELETE /v1/assets/{asset_id}`
- `requests.Session` shared across threads; each worker now uses its own session via `threading.local()`
- `Retry-After` header parsing crashed on HTTP-date strings; wrapped in `try/except`
- Scan phase called `sys.exit(1)` on any transient error; now retries with exponential backoff
- Infinite loop on persistent 429 rate limiting during deletion
- Confirmation prompt accepted only "yes" but README said "y"
- `sort_asc` speculative query parameter removed
- `status_code` missing from CSV export
- Auto-CSV filename used local time instead of UTC
- API key logged 10 characters; reduced to 4
- `ThreadPoolExecutor` recreated every loop iteration; moved outside `while` loop

### Added
- `--workers` flag for concurrent page fetching (default: 5)
- `--force` flag to override safety checks
- `--limit` flag to cap deletions — useful for testing and staged rollouts
- Safety check: aborts if >50% of inventory is flagged stale
- Safety check: blocks `--yes` with `--days` < 30 unless `--force`
- Safety check: warns on `--days` < 7
- Fail-fast on first delete failure
- Consecutive failure abort (10 in a row)
- Auto-generates timestamped CSV audit trail on `--execute`
- Graceful `KeyboardInterrupt` handling with partial deletion summary
- CSV formula injection sanitization on `name` and `host` fields
- macOS SSL certificate error handling with actionable fix instructions
- Per-thread `requests.Session` via `threading.local()`

### Changed
- README installation instructions updated for macOS / PEP 668 (venv required)
- All command examples updated to use `python3`
- CLI reference table updated with all new flags
- Troubleshooting table expanded with macOS, safety check, and endpoint failure entries

## [0.1.0] - 2026-03-01

### Added
- Initial release
- Dry-run mode by default
- `--execute` to delete, `--yes` for non-interactive
- `--days`, `--batch-size`, `--page-size`, `--delay` tuning flags
- `--output` CSV export
- `--verbose` per-asset logging
- `--team-id` for team-scoped inventories
