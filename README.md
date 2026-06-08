# PDCP Stale Asset Cleanup

A self-contained Python script that queries the ProjectDiscovery Cloud Platform (PDCP) asset inventory, identifies assets that haven't been seen in a configurable number of days (default: 90), and optionally deletes them via the API.

**Safe by default** — dry-run mode is always active unless you explicitly pass `--execute`. Multiple safety checks prevent accidental mass deletion.

---

## Prerequisites

- Python 3.8+
- [`requests`](https://pypi.org/project/requests/) library
- PDCP API key — find yours at [cloud.projectdiscovery.io/settings](https://cloud.projectdiscovery.io/settings) under the **API Key** section, or export via the `pdcp` CLI
- _(Optional)_ Team ID — required for team-scoped inventories; find it at [cloud.projectdiscovery.io/settings/team](https://cloud.projectdiscovery.io/settings/team)

---

## Installation

```bash
# Create a virtual environment (recommended — required on macOS with Homebrew Python)
python3 -m venv .venv
source .venv/bin/activate

# Install the one dependency
pip install requests

# Set your API key (required)
export PDCP_API_KEY="your-api-key-here"

# Optional: set your Team ID if you're on a team plan
export PDCP_TEAM_ID="your-team-id-here"
```

> **macOS note:** Homebrew Python 3.12+ blocks `pip install` outside a virtual environment
> ([PEP 668](https://peps.python.org/pep-0668/)). The `python3 -m venv` step above avoids this.
> If you also see SSL certificate errors at runtime, run:
> ```
> /Applications/Python\ 3.*/Install\ Certificates.command
> ```
> or `pip install --upgrade certifi` inside the venv.

No other dependencies needed. The script uses only `requests` plus Python standard library modules (`argparse`, `concurrent.futures`, `csv`, `datetime`, `json`, `logging`, `os`, `sys`, `threading`, `time`, `typing`).

---

## Usage Examples

### 1. Dry-run scan (default — safe, no changes made)

```bash
python3 pdcp_cleanup.py
```

Scans your full inventory, prints a summary of assets not seen in 90+ days, and exits without deleting anything.

---

### 2. Verbose dry-run — see every stale asset

```bash
python3 pdcp_cleanup.py --verbose
```

Prints a table of every stale asset (ID, host, port, last seen, created) before showing the summary. Useful for spot-checking before committing to a deletion.

---

### 3. Export stale asset list to CSV (audit trail)

```bash
python3 pdcp_cleanup.py --output stale_assets.csv
```

Writes a CSV of all stale assets before (or instead of) deletion. Recommended before running `--execute` for the first time — gives you a backup and an audit record.

```bash
# Combine with --execute to export and then delete
python3 pdcp_cleanup.py --output stale_assets_$(date +%Y%m%d).csv --execute
```

---

### 4. Execute deletion (with interactive confirmation)

```bash
python3 pdcp_cleanup.py --execute
```

Prints the stale asset summary, then prompts:

```
⚠  You are about to PERMANENTLY DELETE 142 asset(s) from PDCP.
   This action cannot be undone.

  Type 'y' or 'yes' to confirm, anything else to cancel:
```

Type `y` or `yes` and press Enter to proceed. Any other input aborts.

---

### 5. Execute with auto-confirm (for automation / cron jobs)

```bash
python3 pdcp_cleanup.py --execute --yes
```

Skips the interactive confirmation prompt. Suitable for scheduled jobs once you've validated the script against your environment. Requires `--days` ≥ 30 (or add `--force` to override).

```bash
# Example cron entry — runs every Sunday at 2am, logs output
# Make sure the log directory exists: mkdir -p /var/log/pdcp
0 2 * * 0 /usr/bin/python3 /opt/scripts/pdcp_cleanup.py --execute --yes \
  >> /var/log/pdcp/cleanup.log 2>&1
```

Note: `--execute` auto-generates a timestamped CSV audit trail (`pdcp_stale_YYYYMMDD_HHMMSS.csv`) in the working directory even if you don't pass `--output`.

---

### 6. Custom staleness threshold — 180 days instead of 90

```bash
python3 pdcp_cleanup.py --days 180
```

```bash
# Check what would be removed at 30 days
python3 pdcp_cleanup.py --days 30 --verbose
```

---

### 7. Team-scoped cleanup

```bash
python3 pdcp_cleanup.py --team-id "your-team-id-here"
```

Or use the environment variable:

```bash
PDCP_TEAM_ID="your-team-id" python3 pdcp_cleanup.py --verbose
```

The `--team-id` flag adds an `X-Team-Id` header to every API request, scoping all inventory queries and deletions to that team.

---

### 8. Tune performance and rate limits

```bash
# Faster inventory scan with more concurrent page fetches (default: 5)
python3 pdcp_cleanup.py --workers 15

# Slower deletes if you're hitting 429 errors
python3 pdcp_cleanup.py --batch-size 25 --delay 2.0 --execute
```

If you're seeing `429 Too Many Requests` errors during deletion, reduce `--batch-size` and increase `--delay`. For large inventories (100K+ assets), increase `--workers` to speed up the scan phase.

---

### 9. Test deletion on a single asset before committing

```bash
# Verify the delete endpoint works with one asset
python3 pdcp_cleanup.py --execute --limit 1

# Looks good — do a small batch
python3 pdcp_cleanup.py --execute --limit 10

# Full run
python3 pdcp_cleanup.py --execute
```

Useful for validating that `DELETE /v1/assets/{asset_id}` works with your account before running a full cleanup.

---

## CLI Reference

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--api-key` | `str` | `$PDCP_API_KEY` | PDCP API key. Falls back to `PDCP_API_KEY` environment variable. |
| `--team-id` | `str` | `$PDCP_TEAM_ID` | Team ID for team-scoped inventory. Falls back to `PDCP_TEAM_ID` env var. Optional. |

> **Security note:** Prefer the `PDCP_API_KEY` environment variable over `--api-key`.
> Command-line arguments are visible to other users on the system via `ps`.
| `--days` | `int` | `90` | Assets not seen in this many days are considered stale. |
| `--batch-size` | `int` | `100` | Number of delete requests before pausing `--delay` seconds. |
| `--page-size` | `int` | `100` | Number of assets fetched per paginated listing request. |
| `--delay` | `float` | `0.5` | Seconds to sleep between delete batches to avoid rate limiting. |
| `--workers` | `int` | `5` | Concurrent threads for fetching asset pages during the scan phase. |
| `--execute` | flag | off | **Required to delete.** Without this flag, the script is always a dry run. |
| `--yes` | flag | off | Skip the interactive confirmation prompt. Requires `--days` ≥ 30 unless `--force` is also set. |
| `--force` | flag | off | Override safety checks (high stale percentage, low `--days` with `--yes`). |
| `--limit` | `int` | `0` | Only delete the first N stale assets (0 = no limit). Useful for testing and staged rollouts. |
| `--no-rescan` | flag | off | Skip the enumeration freshness check (don't offer to re-run stale discoveries). |
| `--verbose` | flag | off | Print details of every stale asset found (ID, host, port, last seen, created). |
| `--output` | `str` | auto | Path to write a CSV of stale assets. Auto-generated on `--execute` if not specified. |
| `--log-level` | `str` | `INFO` | Python logging level: `DEBUG`, `INFO`, `WARNING`, `ERROR`. |

---

## How It Works

1. **Auth** — Reads your API key from `--api-key` or `$PDCP_API_KEY` and sets the `X-Api-Key` request header. If `--team-id` / `$PDCP_TEAM_ID` is provided, adds `X-Team-Id` header too.

2. **Paginate inventory** — Calls `GET /v1/asset/enumerate/contents?time=all_time&limit=100&offset=N`, fetching pages concurrently (`--workers` threads at a time) until the API returns an empty `data` array. This fetches every asset regardless of when it was last seen.

3. **Client-side staleness filter** — For each asset, parses the `updated_at` timestamp (ISO 8601). If `updated_at < (now − days threshold)`, the asset is flagged as stale. Assets with a missing or null `updated_at` are skipped with a warning rather than silently deleted.

4. **Summary report** — Prints total assets scanned, stale count, and the date range of stale assets (oldest and most recently stale).

5. **Enumeration freshness check** (unless `--no-rescan`) — Groups stale assets by `enumeration_id` and fetches each enumeration's metadata via `GET /v1/asset/enumerate/{id}`. If an enumeration's `completed_at` is older than the staleness cutoff, the assets may only look stale because discovery hasn't re-run. The script reports these enumerations and asks whether to re-trigger them via `POST /v1/asset/enumerate/{id}/rescan`. After rescans complete, the inventory is re-scanned and any refreshed assets are removed from the stale list.

6. **Safety checks** (before any deletion):
   - If >50% of the inventory is flagged stale, the script aborts (likely means scans stopped running, not that assets should be deleted). Override with `--force`.
   - If `--days` < 30 and `--yes` is set, the script aborts (prevents automation from using an accidentally low threshold). Override with `--force`.
   - If `--days` < 7, a warning is printed regardless of mode.

7. **CSV export** — Writes stale assets to CSV: `id, name, host, port, status_code, updated_at, created_at, enumeration_id`. Auto-generated with a timestamped filename on `--execute` if `--output` is not specified, so every execution has an audit trail.

8. **Deletion** (only with `--execute`) — Iterates over each stale asset and sends `DELETE /v1/assets/{asset_id}`. Only the specific stale assets are removed, not entire enumerations. If the very first delete fails, the script aborts immediately (endpoint may not be available). If 10 consecutive deletes fail mid-run, the script aborts (cascading failure). Failed requests are retried up to 3 times with exponential backoff.

9. **Final summary** — Reports total deleted and total failed.

---

## API Reference

**Base URL**: `https://api.projectdiscovery.io`

**Authentication**: All requests require the header:
```
X-Api-Key: <your-api-key>
```
Team-scoped requests also require:
```
X-Team-Id: <your-team-id>
```

### List Assets

```
GET /v1/asset/enumerate/contents

Query Parameters:
  time=all_time          Required — fetches all assets regardless of age
  limit=100              Page size (max safe: 100)
  offset=N               Pagination offset (0, 100, 200, ...)

Response (200 OK):
{
  "data": [
    {
      "id":             12345678,         // int64 — unique asset content ID
      "name":           "https://example.com",
      "host":           "example.com",
      "port":           443,
      "status_code":    200,
      "technologies":   ["nginx", "React"],
      "updated_at":     "2025-08-15T10:30:00Z",  // last seen timestamp
      "created_at":     "2024-11-01T08:00:00Z",
      "enumeration_id": "uuid-of-parent-scan"
    },
    ...
  ]
}
```

> **Note:** The `time` query parameter only accepts preset enums (`last_day`, `last_week`, `last_month`, `last_3_months`, `last_6_months`, `last_12_months`, `all_time`). There is no server-side "older than N days" filter, which is why this script filters client-side using `updated_at`.

---

### Delete Individual Asset

```
DELETE /v1/assets/{asset_id}

Response (200 OK):
{
  "message": "Asset deleted successfully"
}
```

Deletes a single asset by its content ID (the `id` field from the listing response, cast to string). This removes only the specified asset, not the entire parent enumeration.

> **Note:** The bulk endpoint `DELETE /v1/asset/enumerate` with `{"asset_ids": [...]}` exists but expects enumeration UUIDs — it deletes entire enumerations, not individual assets. This script uses the per-asset endpoint instead for precision.

---

### Get Enumeration Details

```
GET /v1/asset/enumerate/{enumerate_id}

Response (200 OK):
{
  "data": {
    "status":        "completed",
    "completed_at":  "2026-05-01T12:00:00Z",
    "updated_at":    "2026-05-01T12:00:00Z",
    "created_at":    "2026-01-15T08:00:00Z",
    "total_assets":  150,
    "new_assets":    3,
    "is_rescan":     false
  }
}
```

Used by the enumeration freshness check to determine if a discovery scan backing stale assets has run recently.

---

### Rescan Enumeration

```
POST /v1/asset/enumerate/{enumerate_id}/rescan

Response (200 OK):
{
  "id": "new-scan-uuid"
}
```

Re-runs an existing enumeration configuration. The rescan is asynchronous — the script polls `GET /v1/asset/enumerate/{enumerate_id}` until `status` indicates completion.

---

## Known Limitations

1. **No server-side age filter** — The PDCP `time` filter uses preset windows (last week, last month, etc.), not arbitrary "older than N days". All staleness filtering happens client-side on the `updated_at` field, which means the script must paginate the full inventory before it can identify stale assets.

2. **Per-asset deletion is sequential** — The script deletes assets individually via `DELETE /v1/assets/{asset_id}`. This is precise (only stale assets are removed) but slower than a bulk endpoint would be. Large stale sets (thousands of assets) may take several minutes. Use `--batch-size` and `--delay` to tune throughput vs. rate-limit risk.

3. **Large inventories** — Accounts with 100K+ assets may take several minutes to scan even with concurrent page fetching. Increase `--workers` (up to 20) to speed this up. There's no incremental/resume capability — if interrupted, re-run from scratch (deletions already completed won't be re-attempted since those assets will be gone).

4. **No undo** — Asset deletion is permanent. The script auto-exports a CSV audit trail on `--execute`, but deleted assets cannot be restored via the API.

---

## Alternative: PDCP Asset Policies

PDCP has a built-in policy engine (`POST /v1/asset/policy`) that can auto-delete assets matching certain conditions without any external script:

```bash
# Example: auto-delete assets returning 401 from webhook.office.com
curl -X POST "https://api.projectdiscovery.io/v1/asset/policy" \
  -H "X-Api-Key: $PDCP_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Remove stale webhook assets",
    "policy_type": "delete",
    "policies": {
      "host": "webhook.office.com",
      "status_code": "401"
    },
    "apply_to_existing": true
  }'
```

**Current limitation:** Asset policy conditions only support attribute-based filters — `host`, `port`, `status_code`, `technologies`, `domain`, etc. They do **not** currently support time-based or age-based conditions (e.g. "delete if not seen in 90 days"). If PDCP adds `last_seen_before` or similar conditions to asset policies in the future, that would be the preferred declarative approach over this imperative script.

---

## Troubleshooting

| Symptom | Likely Cause | Fix |
|---------|-------------|-----|
| `error: externally-managed-environment` | macOS Homebrew Python 3.12+ blocks global pip installs (PEP 668) | Use a virtual environment: `python3 -m venv .venv && source .venv/bin/activate && pip install requests` |
| `SSL: CERTIFICATE_VERIFY_FAILED` | macOS Python missing CA certificates | Run `/Applications/Python\ 3.*/Install\ Certificates.command` or `pip install --upgrade certifi` |
| `command not found: python` | macOS doesn't ship `python` by default | Use `python3` instead, or `brew install python` |
| `Error: PDCP_API_KEY not set` | Missing API key | `export PDCP_API_KEY="your-key"` or pass `--api-key` |
| `401 Unauthorized` | Invalid or revoked API key | Regenerate at [cloud.projectdiscovery.io/settings](https://cloud.projectdiscovery.io/settings) |
| `403 Forbidden` | Key lacks permissions, or wrong Team ID | Verify Team ID at settings/team; check key permissions |
| `429 Too Many Requests` | Rate limit hit during deletion | Reduce `--batch-size` to 25 and increase `--delay` to `2.0` |
| `>50% of inventory is flagged as stale` | Safety check: scans likely stopped running | Verify active discovery jobs; add `--force` only if you're sure |
| `Refusing to auto-confirm with --days N` | Safety check: low threshold + `--yes` | Increase `--days` to ≥30, or add `--force` if intentional |
| `First asset deletion failed` | `DELETE /v1/assets/{id}` endpoint not available | Check API version; contact ProjectDiscovery support |
| `N consecutive failures` | API issues mid-deletion (permissions, rate limits, outage) | Check PDCP status; retry later; review the auto-generated CSV for what was/wasn't deleted |
| Empty results (0 assets) | No assets in inventory, or inventory is team-scoped and you're missing `--team-id` | Check the web UI at [cloud.projectdiscovery.io/assets](https://cloud.projectdiscovery.io/assets); add `--team-id` if needed |
| All assets flagged as stale | Your scans aren't running / `updated_at` isn't updating | Verify active discovery jobs; `updated_at` is updated on each re-discovery scan |
| CSV is empty after export | No stale assets found within the threshold | Try lowering `--days` (e.g. `--days 30`) to verify the filter is working |
| Delete succeeds but assets still appear in UI | PDCP UI caching | Refresh the page; deletions take effect immediately in the API |

---

## License

MIT — internal tooling, use freely.
