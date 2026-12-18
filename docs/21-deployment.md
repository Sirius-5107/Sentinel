# Sentinel deployment runbook

The stack runs PostgreSQL with pgvector, a one-shot migration, the API and
dashboard, and an optional Notion publisher. API access binds to loopback.
PostgreSQL is reachable only on the Compose network. Use a TLS reverse proxy
or private tunnel for remote access. Keep the publisher at one replica with
its queue on a persistent local volume.

## Local market refresh on Windows

From the repository root, run `uv sync`, then register the task.

```powershell
powershell -NoProfile -ExecutionPolicy RemoteSigned -File infrastructure/windows/market-refresh.ps1
Get-ScheduledTaskInfo -TaskName 'Sentinel Market Refresh'
```

The task runs as the current signed-in Windows account at 12:30 p.m. IST,
25 minutes before the daily publication slot. It catches up after a missed
start when the account is signed in. The task refreshes local research data and
requires no Notion credentials. The latest run log is
`.sentinel/market-refresh.log`. Run `uv run sentinel quant refresh` for an
immediate refresh. A nonzero exit means at least one source failed. Other
successful sources still advance and previously saved data remain available.

Verify the year and upcoming release panel at `/dashboard/research`. Compare
source errors and last successful checks before using a recent observation.
If a feed is unavailable, its verified local data remain usable with the
dates shown on the dashboard. To generate a local edition, run
`uv run sentinel brief --date YYYY-MM-DD --output .sentinel/daily-brief.md`.
Use a UTC coverage date. A draft built before that UTC day ends shows its
generation cutoff. The configured model falls back to evidence-only output
if analysis is unavailable or fails validation.

## Start and verify

Store environment values outside Git. Set a unique `SENTINEL_DB_PASSWORD`
and `SENTINEL_API_KEY` for each deployment. Supply `NOTION_API_KEY` and
`NOTION_PARENT_PAGE_ID` only for a destination authorized to receive reports.
Use a separate Compose project and environment file for staging. Set
`SENTINEL_HTTP_PORT` if the host already uses port 8000.

Run from the repository root on a Docker host. These examples use Bash.

```bash
compose=(docker compose --env-file .env.staging -p sentinel-staging -f infrastructure/compose/stack.yml)
"${compose[@]}" up -d --build --wait
curl --fail http://127.0.0.1:8000/readyz
"${compose[@]}" ps -a
```

Expect exit code 0 from the migration and HTTP 204 from both `/livez`
and `/readyz`. Test an authenticated event read and dashboard sign-in.
For deployment from a registry, set `SENTINEL_IMAGE` to the tested image
digest, then use `pull api` and `up -d --no-build --wait` instead of
building on the host. Retain the prior image and a verified backup.

Enable publishing after checking the configured destination. Startup processes
the latest due report of each type, including catch-up after downtime.

```bash
"${compose[@]}" --profile publishing up -d publisher
"${compose[@]}" exec publisher sentinel publish status --queue /var/lib/sentinel/publish.sqlite3
```

Schedule `docker compose … run --rm --no-deps publisher sentinel knowledge ingest --date YYYY-MM-DD`
on the deployment host to collect the configured RSS feeds for each UTC day.
Collect during the current day and backfill the previous day before the weekly
outlook. Check the output for failed feeds. Weekly research uses the stored
events, and the daily publisher collects its own brief inputs.

## Monitoring and acceptance

- Probe `/readyz` each minute and alert on sustained failure. Aggregate
  `http_request` JSON lines by route and status to track 5xx rates and p99 API
  latency. Forward service logs to persistent storage.
- Monitor the publisher's `publisher_cycle`, `report_generation`, and
  `publication_attempt` events. Alert if cycles stop, generation repeatedly
  fails, or the queue marks deliveries `failed` or `review`. Use the
  completion timestamp of the first successful attempt per key.
- Have the host monitor execute
  `sentinel publish check --queue /var/lib/sentinel/publish.sqlite3` inside
  the publisher each minute. Route a nonzero exit to the operator. It checks
  the most recent daily deadline and outstanding definite or uncertain failures.
  Allow a report to populate the fresh queue during initial setup.
- Compute end-to-end publication latency from 07:25 UTC for each daily slot
  and 07:00 UTC for each Monday weekly slot through the first confirmed
  publication. Report the sample count, p99, missing reports, and late
  reports separately. The daily deadline is 07:30 UTC. Use 300 seconds as a
  provisional daily p99 target based on that five-minute window. Confirm the
  production workload and weekly target before operational acceptance.
- Rehearse an alert with an isolated instance, then observe 30 consecutive
  days of unattended operation with its real feeds and authorized destination.
  Record interventions, deadlines, and receipt URLs in the deployment log.

## Backup and restore rehearsal

Keep encrypted backups away from the deployment host. Capture PostgreSQL
with `pg_dump` and copy the SQLite queue with SQLite's backup API while the
publisher is active. The examples write binary streams without a terminal.

```bash
"${compose[@]}" exec -T postgres pg_dump -Fc -U sentinel sentinel > postgres.dump
"${compose[@]}" exec -T publisher python -c '
import sqlite3, sys, tempfile
from pathlib import Path
with tempfile.TemporaryDirectory() as folder:
    snapshot = Path(folder) / "queue.sqlite3"
    with sqlite3.connect("/var/lib/sentinel/publish.sqlite3") as source:
        with sqlite3.connect(snapshot) as target:
            source.backup(target)
    sys.stdout.buffer.write(snapshot.read_bytes())
' > queue.sqlite3
```

Use an isolated project without Notion credentials for the drill. Start
only PostgreSQL, wait for it to become healthy, and restore into its empty
`sentinel` database. Restore the SQLite snapshot into its publisher volume
before bringing up consumers.

```bash
drill=(docker compose --env-file .env.restore -p sentinel-restore -f infrastructure/compose/stack.yml)
"${drill[@]}" up -d --wait postgres
"${drill[@]}" exec -T postgres pg_restore --exit-on-error -U sentinel -d sentinel < postgres.dump
"${drill[@]}" run --rm --no-deps --entrypoint python publisher -c '
import sys
from pathlib import Path
with Path("/var/lib/sentinel/publish.sqlite3").open("xb") as target:
    target.write(sys.stdin.buffer.read())
' < queue.sqlite3
```

Start the isolated API on its own port. Verify search, source links, pending
queue entries, and prior receipts. Record restore time and backup age.
Before enabling a restored production publisher, reconcile uncertain
deliveries with Notion and stop the previous publisher.

## Rollback and credentials

Stop the publisher before switching releases. For compatible schemas, restore
the prior image digest and repeat the health and authenticated read checks.
For an incompatible schema, use the isolated restore procedure to verify the
pre-deploy backup before cutover. Restoring that backup discards later writes,
so first preserve the current database and reconcile reports already sent.

Inject credentials at runtime and avoid sharing interpolated Compose output
or copying the environment file into backups. Rotate API and Notion keys by
updating the deployment secrets and recreating the services that use them.
For PostgreSQL, change the existing role password in PostgreSQL before
recreating clients. Changing the initialization environment alone does not
change a password on an existing volume.
