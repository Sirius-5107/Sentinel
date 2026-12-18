# Sentinel

**Autonomous financial intelligence platform.**

Sentinel continuously monitors global markets, extracts the highest-signal developments, synthesises them into investment-grade research, maintains a searchable knowledge base, and surfaces actionable insights for investors.

---

## Vision

Most financial data platforms produce summaries. Sentinel produces intelligence.

The distinction matters: a summary tells you what happened. Intelligence tells you what it means, why it matters, and what to watch next — with every claim traceable to a primary source.

Sentinel is designed to operate at institutional research quality. Every output should read as though it came from a senior analyst at a top-tier asset manager, not a news aggregator.

The five core principles that guide every decision:

1. **Evidence First** — every insight links to a primary source. Nothing is invented.
2. **Signal over Noise** — one synthesis from fifteen sources, not fifteen summaries.
3. **Explain Why It Matters** — analysis, not summarisation.
4. **Institutional Quality** — outputs at the standard of Goldman, Bridgewater, Apollo.
5. **Everything is Searchable** — the full history of intelligence is queryable.

---

## Architecture

Sentinel is organised as a pipeline of discrete stages, each owned by a separate package:

```
Collection → Processing → Intelligence → Knowledge → Research → Publishing
```

| Stage | Package | Responsibility |
|---|---|---|
| Collection | `sentinel/collector` | Ingest articles from RSS and static web sources |
| Processing | `sentinel/processing` | Classify articles, score importance, extract entity references, and perform deterministic semantic deduplication |
| Intelligence | `sentinel/intelligence` | Synthesise signals into insights and daily briefs |
| Knowledge | `sentinel/knowledge` | Maintain the entity and event knowledge base |
| Research | `sentinel/research` | Generate long-form research documents |
| Publishing | `sentinel/publish` | Distribute to Notion and other channels |
| API | `sentinel/api` | FastAPI REST interface |
| CLI | `sentinel/cli` | Operational command-line interface |

The implemented Processing stage includes classification, importance scoring, entity extraction, and semantic/deterministic deduplication. Optional LLM and embedding provider interfaces remain behind the application-layer boundaries defined in `sentinel_core/interfaces/`.

Shared domain primitives (models, interfaces, enums, exceptions) live in `sentinel_core` and are consumed by all stages.

---

## Repository Layout

```
Sentinel/
├── sentinel/               Application packages (collection, processing, intelligence, …)
├── sentinel_core/          Shared domain primitives (models, interfaces, enums, types)
├── tests/
│   ├── unit/               Fast, isolated tests — no external dependencies
│   ├── integration/        Tests requiring running services
│   └── fixtures/           Shared pytest fixtures
├── configs/                YAML configuration (no secrets)
├── docs/                   Engineering documentation
│   └── decisions/          Architecture Decision Records
├── infrastructure/
│   ├── docker/             Dockerfiles
│   ├── compose/            Docker Compose files
│   ├── deployment/         Deployment manifests
│   └── scripts/            Operational scripts
├── scripts/                Development scripts
├── .github/workflows/      GitHub Actions CI
├── pyproject.toml          Project metadata and tooling configuration
└── mkdocs.yml              Documentation site configuration
```

---

## Technology Stack

| Layer | Technology |
|---|---|
| Language | Python 3.13 |
| Package Manager | uv |
| Validation | Pydantic v2 |
| Database | PostgreSQL + pgvector |
| ORM | SQLAlchemy 2 |
| Migrations | Alembic |
| HTTP | httpx |
| HTML Parsing | selectolax + BeautifulSoup |
| Dynamic Scraping | Playwright |
| RSS | feedparser |
| Logging | Loguru |
| Configuration | YAML + .env |
| API | FastAPI |
| CLI | Typer |
| Charts | Plotly |
| Documentation | MkDocs Material |
| Linting / Formatting | Ruff |
| Type Checking | Pyright (strict) |
| Testing | pytest |
| CI/CD | GitHub Actions |
| Containers | Docker |
| Publishing | Notion SDK |

---

## Development Setup

**Prerequisites:** Python 3.13, [uv](https://docs.astral.sh/uv/), and Docker Desktop or a compatible local Docker runtime for the PostgreSQL development database.

```bash
# Clone the repository
git clone https://github.com/Sirius-5107/Sentinel.git
cd Sentinel

# Install all dependencies (including dev)
uv sync --all-extras

# Copy and populate environment variables
cp .env.example .env

# Start the local PostgreSQL + pgvector development database
docker compose -f infrastructure/compose/docker-compose.yml up -d

# Verify the setup
uv run ruff check .
uv run pyright
uv run pytest
uv run pytest tests/integration/test_postgres_persistence.py -q
uv run mkdocs build --strict
```

### Run a local daily brief

```bash
uv run sentinel brief --sources configs/brief-demo.yaml --date 2026-11-18 --output brief.md
```

This generates a draft Markdown brief from the Federal Reserve's monetary policy
RSS feed. The date filters items by their UTC publication date, or their UTC
collection date when no publication date is available. RSS feeds only expose
their retained entries, so an older date may produce an empty brief.

The command requires no database. To enable model synthesis, set
`OPENAI_API_KEY` in the environment or `.env` and add `--model gpt-4o`.
Omit `--sources` to use the broader daily feed list. The brief includes an
executive summary, seven coverage areas, outliers, and a watchlist for US
rates, India equities, AI infrastructure, and private-credit stress. Each
story links to its supporting articles and identifies the evidence available
to Sentinel. Evidence-only briefs leave market implications unassessed.

For local generation, start Ollama and use an installed model. No API key is
needed for an Ollama model running on your computer.

```bash
ollama pull qwen3:4b
uv run sentinel brief --provider ollama --model qwen3:4b --date 2026-12-09 --output brief.md
```

Sentinel connects to `http://127.0.0.1:11434` by default. Set
`SENTINEL_OLLAMA_URL` when the Ollama server is at a different address.
Ollama analyzes up to six ranked story groups per brief. Other selected stories
retain their evidence and citations.

### Build and search the knowledge base

With the PostgreSQL + pgvector development database running and
`SENTINEL_DB_URL` configured, run:

```bash
uv run alembic upgrade head
uv run sentinel knowledge ingest --sources configs/brief-demo.yaml --date 2026-11-18
uv run sentinel knowledge search "monetary policy OR minutes"
uv run sentinel knowledge search "Federal Open Market Committee" --entities
```

Ingestion stores source articles, events, and typed entity links independently of
the brief. Replaying the same article group reuses its event. New or regrouped
evidence can produce a separate historical event. Theme links use themes already
seeded via `ThemeRepository`. Search returns JSON with the original article URLs.

For semantic search, set `OPENAI_API_KEY` and run:

```bash
uv run sentinel knowledge index --limit 100
uv run sentinel knowledge semantic "central bank rate decisions"
```

Repeat indexing until `indexed` is zero to catch up a backlog. Indexing sends
event titles and summaries to the configured embedding model. Semantic search
sends the query to that same model. Changed events are excluded from semantic
results until they are reindexed. Use the same `--model` for indexing and search.

### Generate research reports

Once the knowledge base contains relevant events, generate Markdown locally.
Reports go to standard output unless you supply `--output`.

```bash
uv run sentinel research dossier NASDAQ:NVDA --days 90 --output nvidia.md
uv run sentinel research theme "Interest Rates"
uv run sentinel research sector technology
uv run sentinel research outlook weekly --as-of 2026-11-23 --output weekly.md
uv run sentinel research outlook monthly
```

Companies accept an exact name, stored ticker, or entity ID. Themes accept an
exact stored name or ID. Subject reports include the `--as-of` UTC date.
Outlooks use the last completed calendar week or month before the period
containing that date, with weeks beginning Monday. The date defaults to today
in UTC. Use `--limit` to control how many recent events are included.

Reports include source URLs and evidence excerpts, show gaps in coverage,
and separate stored assessments from questions for follow-up. They use the
current database to reconstruct past coverage dates.

### Publish to Notion

Set `NOTION_API_KEY` and `NOTION_PARENT_PAGE_ID` in the environment or
`.env`. Share the parent page with the Notion integration and grant it
permission to read and insert content. To send a reviewed Markdown report:

```bash
uv run sentinel publish enqueue "Weekly outlook through 2026-11-22" weekly.md
uv run sentinel publish run --once
uv run sentinel publish status
```

Run `uv run sentinel publish run --scheduled` on an always-running host to
generate and deliver the latest due reports. The worker starts the weekly
outlook Monday at 07:00 UTC and starts the daily brief at 07:25 UTC with a
07:30 delivery target. The brief covers the previous UTC day. The weekly
outlook uses the existing knowledge database, which needs regular ingestion.
After downtime the worker catches up the latest slot of each type.

Set `SENTINEL_BRIEF_MODEL` or pass `--model` with `--scheduled` to enable
model analysis in the daily brief. If the model is unavailable or fails
validation, the worker queues a labeled evidence-only brief. If every feed
fails, generation fails and the worker retries on a later cycle.
For a worker running on the Ollama host, set `SENTINEL_BRIEF_PROVIDER=ollama`
and `SENTINEL_BRIEF_MODEL=qwen3:4b` in `.env`. Both the local brief command
and scheduled worker use these defaults. A worker running in a container
needs an Ollama endpoint reachable from that container.

Keep the same SQLite queue on a persistent disk. The worker keeps the first
queued version of each report key and checks the configured Notion parent
for that key's page title before creating a page. Avoid renaming pages with
unconfirmed deliveries. Use `publish retry KEY` after correcting a definite
failure, or `publish recheck KEY` to look for an unconfirmed page again.

### Read Sentinel data over HTTP

Set `SENTINEL_API_KEY` to a private key in the environment or `.env`. Use
the same database as your Sentinel CLI. Run migrations before starting the
read-only API on loopback:

```bash
uv run alembic upgrade head
uv run uvicorn sentinel.api.app:app --host 127.0.0.1 --port 8000
```

Send the key in the `X-API-Key` request header. Every data route below uses
`GET` under `/api/v1`.

| Route | Returns |
|---|---|
| `/articles` and `/articles/{article_id}` | Article metadata and individual article text |
| `/events` and `/events/{event_id}` | Market events with links to supporting articles |
| `/briefs` and `/briefs/{brief_id}` | Persisted brief metadata and individual briefs with sections and event IDs |
| `/entities/{kind}` and `/entities/{kind}/{entity_id}` | Companies, people, organizations or themes. Use `company`, `person`, `organization` or `theme` for `kind`. |
| `/search?q=earnings` | Ranked event matches with supporting article links |

Collection routes take `limit` (1–100, default 20) and a nonnegative
`offset` (default 0). Search takes `limit` and requires a migrated
PostgreSQL database with full-text search. The other read routes also
support SQLite.

The briefs routes read records saved through `DailyBriefRepository`.
Generating Markdown with the CLI or publishing it with the Notion worker
does not add those records.

Open [Swagger UI](http://127.0.0.1:8000/docs) and enter any username with
your Sentinel API key as the Basic Auth password. In Swagger, use
**Authorize** to set `X-API-Key` for data requests. Clients can also fetch
`GET /openapi.json` directly with the `X-API-Key` header.

### View the market dashboard

With the API running, open [Sentinel Dashboard](http://127.0.0.1:8000/dashboard)
and enter any username with your Sentinel API key as the password. Choose a
UTC date and generate a daily brief using the configured model. You can keep
reading the previous edition while a draft runs and download the finished
Markdown. Drafts are stored in `.sentinel/dashboard.sqlite3` by default.

Open **Markets** to explore up to 100 stored market events, filter the timeline,
and open the supporting articles for a selected event. Market context charts
describe the events in this view.

### Run the FOMC event study

Open [Quant](http://127.0.0.1:8000/dashboard/quant?dataset=demo) to explore 40
scheduled FOMC releases from 2021 through 2025 with fictional daily closes.
Historical mode uses a locally imported snapshot. The CLI and authenticated
`GET /api/v1/quant/fomc` and `/api/v1/quant/fomc.csv` routes share the same calculation.

```powershell
uv run sentinel quant fomc --demo --ticker QQQ --horizon full-5 --year 2024 --csv
uv run sentinel quant import-prices .sentinel/adjusted.csv --source "Provider and usage reference" --local-use-permitted
```

The CSV input header is `ticker,session,adjusted_close`. Supply SPY, QQQ, SHY,
and TLT, with one row per ticker and US trading date (`YYYY-MM-DD`) from
2021-01-01 through 2025-12-31. Use regular-session USD closes adjusted for
splits and cash distributions from one source. Missing endpoints exclude
individual meetings. Pass `--show-closes` only if the source permits display
and export of the input prices. Both the CLI and API accept a snapshot ID to
reproduce an older calculation. Snapshots default to `.sentinel/quant.sqlite3`.

Twelve Data backfill is opt-in. Use `TWELVE_DATA_API_KEY` from the free Basic
tier after confirming that the terms cover local storage and dashboard and
CSV use. Supply an independent reference CSV in the same format with adjacent
closes bracketing at least one distribution for each ETF. The command checks
full-session coverage and compares the adjusted and unadjusted feed with the
reference before activating a snapshot. Use CSV import if any check fails.

```powershell
uv run sentinel quant fetch-prices --reference .sentinel/adjustment-check.csv --reference-source "Independent reference" --permission-reference "Provider terms or confirmation" --basic-confirmed --local-use-permitted
```

The [Fed meeting calendar](https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm)
and individual policy statements supply the release times. Sessions use the
pinned XNYS regular-hours calendar. The release-session return can include
trading before the statement. Full-session windows start from the adjusted
close immediately before the first regular session that opens after the
release and include any overnight move. QQQ's comparison subtracts SPY's
return in percentage points using identical sessions. All returns describe
observed moves and may reflect other news in the same window.

### Compare reactions across markets

Open [Cross-Asset Research](http://127.0.0.1:8000/dashboard/research) for US
rates, India spillover, AI infrastructure, and credit. Historical US Treasury,
Brent, New York USD/INR, and high-yield market distress data are available through a backfill.
The same command loads the curated Ares Capital 2025 filing observations.

Run `uv run sentinel quant refresh` to add verified FOMC and CPI releases
from 2026 onward, upcoming dates, and US Treasury observations. The research
dashboard shows available years and the latest status from each source.
The December 2026 CPI seed lets you study verified releases when the BLS site
is unavailable. A seed does not clear a failed refresh status.

```powershell
uv run sentinel quant backfill-markets
uv run sentinel quant cross-study --view india --family fomc --year 2025 --csv
uv run sentinel quant cross-study --view rates --family cpi --year 2025
```

The release catalogue includes the 40 scheduled FOMC decisions and 59 BLS CPI
releases from 2021 through 2025, six 2025 RBI decisions timed to the scheduled
policy broadcast, four 2025 NVIDIA results, and three 2025 Ares Capital releases.
The snapshot store defaults to `.sentinel/cross-asset.sqlite3`. Changing a
series creates a new revision. `--snapshot-id` or the matching query parameter
pins a previous revision. API access uses `GET /api/v1/quant/cross-asset` and
`/api/v1/quant/cross-asset.csv`. The displayed observation dates, changes,
coverage, and exclusions come from the same calculation used by the CLI.

Treasury changes are in basis points. The rate comparison uses the prior daily
observation and first or fifth observation after release. Brent is dated oil
context with the release date excluded. The New York USD/INR quote comes from
the Fed's H.10 series and has a separate label from a Mumbai FBIL fixing. The
credit view uses BDC publication dates. Its realized gains or losses are
consolidated quarterly GAAP amounts and may include FX and tax effects.
The New York Fed distress index uses weekly observations published monthly.
Sentinel displays historical comparisons from the available vintage.

For series without a permitted automatic source, import a licensed export with
columns `date,value`, and optional `local_time` for a Nifty special session.
Include one row per expected native observation with a blank value for a gap.
Dates and values use the local session and the instrument's source units. The
India equity series requires the INR Nifty 50 Total Return Index, and `usdinr`
requires the FBIL fixing. NVDA, SOXX, QQQ, and BDC market inputs use regular USD
closes adjusted for splits and cash distributions. High-yield spreads use
percent units. Keep licensed files under `.sentinel/` and record the source
and use permission. Input levels appear in exports only with `--show-inputs`.

```powershell
uv run sentinel quant import-series nifty50 .sentinel/nifty50.csv --source "Authorized index history" --source-url "https://example.com/data" --local-use-permitted
uv run sentinel quant import-releases earnings .sentinel/releases.csv
```

Imported releases require `released_at,title,source_url` and support an
optional `detail` column. Use ISO timestamps with UTC offsets and original
HTTPS source URLs. The brief adds same-day measured Treasury moves for FOMC
or CPI releases when those observations are present in the local snapshot.

Official datasets: [US Treasury](https://home.treasury.gov/treasury-daily-interest-rate-xml-feed),
[EIA Brent spot](https://www.eia.gov/dnav/pet/hist/rbrted.htm),
[Federal Reserve H.10 via FRED](https://fred.stlouisfed.org/series/DEXINUS/),
[New York Fed market distress](https://www.newyorkfed.org/research/policy/cmdi),
and [BLS CPI archives](https://www.bls.gov/bls/news-release/cpi.htm).

On Windows, register the daily 12:30 p.m. India Standard Time refresh from the
repository root. See the [deployment runbook](docs/21-deployment.md) for
verification, missed runs, and brief generation.

```powershell
powershell -NoProfile -ExecutionPolicy RemoteSigned -File infrastructure/windows/market-refresh.ps1
```

### Local PostgreSQL development database

The repository includes a minimal local PostgreSQL + pgvector stack for Phase 2 validation:

```bash
docker compose -f infrastructure/compose/docker-compose.yml up -d
```

This starts a containerised PostgreSQL instance with:

- database: `sentinel`
- user: `sentinel`
- password: `sentinel`
- port: `5432`
- persistent local volume for database state
- health check

The default DSN format is:

```text
postgresql+psycopg://sentinel:sentinel@localhost:5432/sentinel
```

The SQLite unit tests remain available for fast local validation. PostgreSQL integration tests are opt-in and explicitly require the `SENTINEL_DB_URL` environment variable to start with `postgresql+psycopg://`.

---

## Documentation

Full engineering documentation is available at the MkDocs site.

To build and serve locally:

```bash
uv run mkdocs serve
```

Then open [http://localhost:8000](http://localhost:8000).

Key documents:

| Document | Path |
|---|---|
| Vision | `docs/00-vision.md` |
| Software Design Document | `docs/01-sdd.md` |
| Architecture | `docs/02-architecture.md` |
| Domain Model | `docs/03-domain-model.md` |
| Tech Stack | `docs/04-tech-stack.md` |
| Engineering Standards | `docs/10-engineering-standards.md` |
| Implementation Plan | `docs/20-implementation-plan.md` |

---

## Roadmap

| Phase | Focus | Status |
|---|---|---|
| 0 | Engineering foundation | Complete |
| 1 | Core domain models | Complete |
| 2 | Data layer and collection | Complete |
| 3 | Processing pipeline | Complete |
| 4 | Intelligence synthesis | Complete |
| 5 | Knowledge base | Complete |
| 6 | Research engine | Local generation implemented |
| 7 | Publishing | Implemented locally. Live delivery pending configuration. |
| 8 | API | Complete, verified locally on PostgreSQL |
| 9 | Dashboard | Complete, verified locally |
| 10 | Production hardening | [Deployment assets ready for staging validation](docs/21-deployment.md) |

See [Implementation Plan](docs/20-implementation-plan.md) for full details.

---

## Contributing

1. Read the [Engineering Standards](docs/10-engineering-standards.md) before writing any code.
2. Branch from `main` using the naming convention in the standards.
3. Ensure all CI checks pass before opening a PR.
4. Use the [Code Review Checklist](docs/11-code-review-checklist.md) when reviewing.
5. Record architectural decisions as ADRs in `docs/decisions/`.

---

## License

MIT — see [LICENSE](LICENSE).
