# Refresh a market database every day

A scheduled job needs to answer two questions. Did the fetch succeed? Is the
stored data recent enough? A failed fetch can leave a recent observation in
the cache, and a successful fetch can find nothing new.

## Subscribe once

Start in an empty directory with Python 3.11+ and internet access.

```bash
python -m pip install eod-market-data
eod-data track "US 10Y" --db eod.db
```

The command creates `eod.db` and registers the Treasury source. Check that
`tracked.instrument_id` is `UST_PAR:10Y`. Expect `"synced": false` on this step.
Repeating `get` can return a cached observation, so use `sync` for refreshes.

## Run once now, then schedule

Save this as `refresh.py` beside `eod.db`. It runs `status` even if `sync`
fails and logs both reports before deciding whether to continue.

```python
import json
import subprocess

from eod_market_data import ReadStore

store = ReadStore.open("eod.db")
if "UST_PAR:10Y" not in {item.instrument_id for item in store.list_instruments()}:
    raise SystemExit("Track US 10Y in this database first.")

sync = subprocess.run(["eod-data", "sync", "--db", "eod.db"])
status = subprocess.run(
    ["eod-data", "status", "--db", "eod.db"], stdout=subprocess.PIPE, text=True
)
print(status.stdout, end="")
print(f"sync={sync.returncode} status={status.returncode}")
if sync.returncode or status.returncode:
    raise SystemExit(sync.returncode or status.returncode)

sources = json.loads(status.stdout)["sources"]
if not any(s["source"] == "treasury" for s in sources):
    raise SystemExit("No Treasury subscription in the status report.")
for source in sources:
    if source["state"] != "ok" or not source["latest_date"]:
        raise SystemExit(f"Check {source['source']} before using this database.")
    print(source["source"], source["latest_date"], source["state"])
```

Run `python refresh.py`. The last lines of a successful run look like this
(synthetic output).

```text
sync=0 status=0
treasury 2026-12-23 ok
```

Configure your scheduler to run `python refresh.py` daily after publication
with this directory as its working directory and the installed environment
on `PATH`. Keep the logs and stop downstream jobs on any nonzero exit.

## Read the reports

- **Sync exits 1** on a source failure. Check `failed_sources` and the source's
  `error`. Successful tasks remain saved. Retry after the problem clears,
  even if `status` still reports fresh data.
- **Status exits 2** for overdue data. Compare `sessions_behind` with
  `sessions_allowed` for each source in `overdue_sources`. Check the publication
  schedule and holidays before retrying. The core calendar counts weekdays.
- **Two zero exit codes** can still mean an empty source list or a pending
  first observation. The script requires a dated Treasury result with state
  `ok`. This allows normal publication lag, so check `latest_date` against any
  stricter reporting cutoff.

## Freeze a successful run

After the job passes, save a self-contained copy for your analysis.

```bash
eod-data snapshot --db eod.db --out research.db
```

Choose a new output name for each run. Open the copy with
`ReadStore.open_snapshot("research.db")` and keep syncing the live `eod.db`.
Copying just the live file can miss committed changes in its write-ahead log.

[Quick start](../README.md) · [Providers](providers.md) · [Storage](storage.md) · [Treasury spread](treasury.md)
