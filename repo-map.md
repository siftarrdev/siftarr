# Repository Map

Living reference for the Siftarr codebase. Keep this file committed and update it in the same change set whenever the repo structure, architectural boundaries, or primary workflows change.

## Purpose

- Give contributors and agents a fast orientation to the repo.
- Document the main runtime paths, module boundaries, and important files.
- Act as a lightweight map, not a full spec.

## How to keep this file up to date

Update `repo-map.md` whenever a change does any of the following:

- adds, removes, renames, or significantly repurposes a top-level directory
- introduces a new router, service, model group, template group, or test area
- changes the main request flow or background job flow
- changes where configuration, persistence, or integration logic lives
- adds a new contributor-critical script, doc, or operational workflow

When updating it:

1. Prefer changing this file in the same PR/commit as the structural code change.
2. Keep entries short and high-signal.
3. Describe responsibilities, not implementation trivia.
4. Remove stale entries instead of letting them drift.

## High-level architecture

Siftarr is a FastAPI application that sits between Overseerr, Prowlarr, Plex, and qBittorrent to search, score, stage, and send media releases.

Primary flow:

1. Overseerr webhook or manual action creates/syncs a request
2. Browser access is gated by Plex SSO; the first Plex login claims the instance as the sole admin and must finish an initial full Plex sync before reaching protected pages, while API-key auth remains for webhooks/integrations
3. Search and decision services query Prowlarr and evaluate releases (TV dashboard “Search for new” checks eligible whole-season packs before targeted exact `SxxEyy` fallback; “Full search” refreshes all aired episode results and conditionally runs one broad TV pack query; when five or more seasons remain unavailable, an in-app scope dialog offers whole-show search, season/multi-season pack-only search, or no search; targeted episode and eligible-season searches remain available)
4. Search runs and compact rule evidence are persisted for request history and staging review
5. Winning releases are staged or sent to qBittorrent
6. Background services track retries, lifecycle state, Plex polling, and completion
7. Dashboard, Stats, and settings UI expose control and visibility; request details can filter/sort stored release results, stage or directly approve releases, manually reject candidates, rerun request/season/episode searches, show search history, compare staged alternatives, and coalesce SSE-triggered DB-backed live result refreshes without losing modal state

Manual search flow (no request): the user searches any title (`GET /manual-search/results`), every release is returned with its rule result, and the chosen one goes straight to qBittorrent as an approved `StagedTorrent` with no `request_id`. Staging mode, Seerr and Plex completion do not apply.

## Top-level repository layout

- `app/siftarr/` — main application package
- `frontend-src/` — canonical TypeScript sources for migrated browser modules; strict checking is enabled, with narrowly scoped transitional `@ts-nocheck` exceptions in legacy dashboard modules; builds preserve existing static paths
- `tests/` — automated regression and unit/integration tests
- `frontend-tests/` — Vitest browser-module regressions and Playwright smoke tests
- `db/alembic/` — database migration environment and revision history
- `docker/` — container build and local container workflow
- `docs/` — cross-cutting documentation index; detailed component docs live beside code
- `data/` — locally created runtime data directory for SQLite and staging artifacts; gitignored and not committed
- `icons/` — branding assets used by docs/UI
- `mockups/` — exploratory UI mockups, organized by design iteration/name
- `.github/workflows/` — GitHub Actions quality checks, including frontend formatting/lint, TypeScript checking, generated-output verification, and tests
- `README.md` — user-facing overview and Docker Compose quick start
- `CONTRIBUTING.md` — developer setup, workflow, quality gates, and PR expectations
- `AGENTS.md` — repository-specific agent/development rules
- `alembic.ini` — local Alembic CLI configuration pointing at `db/alembic/`
- `pyproject.toml` — Python 3.14 project metadata, dependencies, hatchling/hatch-vcs build backend, pytest, and Ruff config
- `ty.toml` — static type checker configuration (Python version target)
- `uv.lock` — locked dependency graph for `uv`
- `package.json` — Tailwind and incremental TypeScript builds plus frontend format, lint, typecheck, and test scripts
- `tsconfig.json` — strict no-emit TypeScript config used by `bun run typecheck:frontend`
- `bun.lock` — locked frontend dependency graph for Bun (replaces `package-lock.json`)
- `bunfig.toml` — runs package.json scripts and their CLIs on Bun
- `frontend-src/eslint.config.mjs` / `frontend-tests/eslint.config.mjs` / `.prettierrc.json` — TypeScript and test linting plus formatting policy; generated `app/siftarr/static/js/` output is not linted directly
- `node_modules/` — JavaScript dependencies (gitignored)

## Documentation map

- `README.md` — user-facing overview, Docker Compose quick start, first-run setup, rules, data/configuration, and troubleshooting
- `CONTRIBUTING.md` — developer prerequisites, local setup, dependency management, migrations, tests, quality gates, and PR workflow
- `docs/README.md` — documentation index and guidance for where detailed docs should live
- `docs/stats-metrics.md` — stats metric contract, support audit, and immutable metrics persistence notes
- `docs/release-selection.md` — structural and swarm-health preferences, trusted TV aliases, confirmation/recovery settings, and targeted existing-rule corrections
- `app/siftarr/README.md` — application package boundaries, runtime flow, extension points, and package-level testing guidance
- `app/siftarr/routers/README.md` — route-layer responsibilities, extension points, and router testing guidance
- `app/siftarr/services/README.md` — service/integration responsibilities, extension points, and service testing guidance
- `app/siftarr/models/README.md` — ORM ownership, schema extension points, and persistence testing guidance
- `tests/README.md` — test organization, fixtures, async conventions, and targeted pytest commands
- `docker/README.md` — image build, Compose usage, volumes, environment variables, and helper script workflow

The old duplicated developer guide and stale product specification under `docs/` have been removed. Keep new detailed docs close to the code or workflow they describe, and keep this map as the concise orientation layer.

## Application package map

### `app/siftarr/main.py`

- FastAPI entrypoint
- logging setup
- app lifespan startup/shutdown
- startup verifies DB readiness, initializes default rules for empty databases, then starts scheduler/background jobs and stale Overseerr/Plex catch-up syncs
- router registration
- health and root endpoints

### `app/siftarr/config.py`

- `Settings` Pydantic model loaded from environment variables
- `get_settings()` — cached singleton accessor
- `reload_settings()` — invalidates the cached singleton (called after runtime setting changes)
- first-run API key safety helpers (placeholder constant and secure key generation)
- `SIFTARR_SESSION_HTTPS_ONLY` enables Secure browser session cookies for HTTPS deployments; defaults to false for HTTP local access
- Siftarr auto-detects `/data/config/rules.json` as a mounted Rules export JSON used only to seed an empty rules table; `SIFTARR_DEFAULT_RULES_PATH` can override this path
- `SECRET_KEY` controls browser session signing when explicitly set; otherwise Siftarr auto-generates and persists a session secret beside the SQLite DB (override path with `SIFTARR_SECRET_KEY_FILE`) so Plex SSO browser sessions survive restarts
- `get_static_version()` — cache-busting value for static assets

### `app/siftarr/version.py`

- runtime version string derived from git tags or package metadata

### `app/siftarr/database.py`

- SQLAlchemy engine/session setup
- SQLite startup repair helpers used by container boot
- app-side database readiness verification (does not create schema directly)

### `app/siftarr/models/`

Database entities and enums.

- `request.py` — media request state (one row per movie or show, enforced by a unique index), request metadata, and shared lifecycle status groupings/predicates
- `request_overseerr_link.py` — links each Seerr request ID to the single local request for that movie or show
- `release.py` — searched/candidate releases, including persisted compact rule evidence/parse metadata and request-scoped detail-view indexes
- `release_disposition.py` — durable request/scoped rejection and expiring failed-release suppression, independent of disposable search results
- `download_health.py` — one persistent health observation per approved download attempt, including no-progress timers, missing-client evidence, and confirmed recovery state
- `search_history.py` — request search-run history and compact candidate snapshots
- `rule.py` — rule definitions for filtering/scoring
- `season.py` / `episode.py` — TV coverage and availability tracking
- `staged_torrent.py` — staged torrent persistence; indexed on `request_id` and `status`; includes move tracking columns (`move_status`, `moved_path`, `move_error`, `moved_at`)
- Staged rows also track direct-download handoffs, source release provenance, selection evidence, explicit overrides, target scope, and replacement links.
- `activity_log.py` — activity/audit history; indexed on `event_type`
- `stats_metrics.py` — immutable stats metric tables for selected release facts, rule outcomes, and timing events
- `app_setting.py` — key-value store for runtime-configurable settings, generated API key, and Plex SSO claim metadata (persisted across restarts)
- `_base.py` — declarative base

### `app/siftarr/routers/`

HTTP route layer.

- `_responses.py` — shared JSON-or-303-redirect helpers for form actions (`wants_json`, `finalize_action_response`); redirect targets go through `request_service.safe_local_redirect_url`

- `auth_router.py` — Plex SSO auth endpoints (login page, first-login admin claim, initial Plex sync gate page/completion, same-admin token refresh, guarded full Plex sync kick-off after later successful admin sign-in, non-admin denial UX, logout, session info); included without global auth dependency
- `dashboard.py` — main dashboard page routes; `GET /api/downloads` (unfinished) and `GET /api/torrents/completed` (live completed) both return qBittorrent torrents grouped by owning Siftarr request with per-group totals, lifecycle actions limited to matched Siftarr rows
- `dashboard_api.py` — dashboard JSON endpoints for details/search/history data, including validated detail-release filter/sort query controls
- `dashboard_actions.py` — dashboard-triggered actions and mutations, including per-release staging, direct approval, and manual candidate rejection, and the manual "Mark available in Seerr" action (`POST /requests/{id}/seerr-mark-available`)
- `search_sse.py` — SSE streaming endpoints for live search progress and post-commit `results_updated` notifications; `/requests/{id}/search/stream` supports TV `search_mode=new|full`, and TV season-pack, multi-season, and episode scope streams back the targeted dashboard searches; every stream sends a heartbeat every 15 s, and targeted TV searches are cancelled when the client disconnects
- `rules.py` — rule management UI/API, including unified rule listing, multi-title testing, modal create/edit actions, export, import preview/apply flows that merge explicit keep selections from existing and imported rules, and the Rules-area staging decision-log page for rule tuning
- `settings.py` — settings UI (connection test/save/reset, scheduler interval save/reset, staging toggle, Plex rescan, Overseerr sync, cache/reseed actions, SSE progress streams, API key management, Plex SSO status, non-secret settings backup preview/restore, qBit mover enable/paths/retention settings and manual trigger, and Settings-hosted background job status/manual triggers); Overseerr reconciliation keys imports by request ID so repeat requests and cross-provider media-ID collisions remain distinct, uses SettingsStore for DB-backed persistence, and keeps the SSO-managed Plex token out of connection saves/resets/backups
- `stats.py` — protected Stats page and JSON data endpoint for all-time, preset, and custom date ranges, including chart-ready time-series payloads
- `staged.py` — staged torrent review/approval endpoints, staged-alternative comparison API, and session/API-key staging decision-log API
- `download_health.py` — protected persisted-health listing and explicitly confirmed recovery API; recovery leaves qBittorrent torrents and files untouched
- `manual_search.py` — text search and direct download without a request
- `webhooks.py` — inbound webhook handling; validates movie/TV media types and requires a positive TMDB or TVDB identifier before request creation

### `app/siftarr/services/`

Business logic and integrations, organized into thematic subpackages:

**Flat (cross-cutting):**
- `auth_service.py` — authentication dependencies: `require_auth` (browser Plex SSO redirect with API-key fallback for programmatic requests), first-claim initial Plex sync session gate redirects, claimed-admin session validation/cleanup, request classification, `get_session_user` helper, `verify_api_key`
- `metadata_service.py` — Overseerr metadata lookup for request details
- `request_service.py` — request loading / validation
- `stats_service.py` — read-side Stats aggregation and date-range validation for cards, splits, rule outcomes, timing charts, and chart-ready time series (downloads, failures, rule rejections, indexer behavior)
- `stats_metrics_service.py` — write-only instrumentation helpers for immutable stats metric facts/events consumed by the Stats service/API
- `search_history_service.py` — records/finalizes request search runs, stores compact candidate/rule evidence snapshots, and serves paginated search history plus staged alternative comparisons
- `staging_decision_log.py` — append/read/normalize the JSONL staging decision log used for rule-tuning diagnostics, including retention; entries without `schema_version` are skipped

**`auth/`** — Plex SSO authentication
- `plex_oauth_service.py` — `PlexOAuthService` wrapping plex.tv API calls (token validation and user identity; the PIN flow runs in the browser)

**`admin/`** — Config, scheduling, polling
- `settings_service.py` — SettingsStore (DB-backed settings persistence, startup API key generation, runtime env loading, sync success timestamps, Plex SSO claim/token status without exposing token, versioned non-secret settings backup/export/preview/restore), SSE progress, scheduled job helpers/status helpers, Plex rescan/Overseerr import orchestration
- `scheduler_service.py` — recurring job scheduling via APScheduler using runtime-configurable sync/completion intervals, an hourly check for due pending retries, plus startup catch-up orchestration for stale Overseerr/Plex syncs and the guarded Plex sign-in full-sync trigger used after later admin sign-ins; exposes structured scheduler/job status and manual trigger helpers for Settings; `_check_download_completion()` now also runs the qBit move/retention service; `trigger_download_completion_now()` allows manual invocation from settings with structured result reporting
- `plex_polling_service/` — Plex polling logic; prioritizes recent/downloading requests, supports explicit full reconcile, and provides targeted checks for qBit-finished plus active approved staged/downloading requests waiting on Plex availability

**`dashboard/`** — Dashboard, search, detail views
- `dashboard_service.py` — dashboard DTOs and response serializers only (load/assembly logic in sub-services)
- `detail_service.py` — request detail loading (releases, timeline, TV enrichment integration) plus stored-release title/resolution filtering, sorting, pagination counts, and applied-control metadata
- `tv_details_service.py` — TV details and sync metadata helpers
- `tv_enrichment_service.py` — TV season/episode enrichment (season data, coverage-based release grouping, staged/downloading overlays, latest episode search)
- `search_service.py` — ad hoc release evaluation/selection, request search orchestration, single-episode search history, and committed ad-hoc TV result update notifications
- `torrent_grouping.py` — tiered qBit-to-request matching (hash → staged name → other staged statuses → parsed release title), row serialization, and request-grouped payload building for the Torrent Status APIs (live qBit view only, no persisted history)

**`decisions/`** — Rule engine and decision pipeline
- `rule_engine.py` — release filtering and scoring evaluation; module-level rule version cache (`_rule_version`)
- `release_quality.py` — bounded score-only file-count, archive-evidence, and small-swarm preferences; exact single-item scoping excludes packs from file-count hints
- `release_fallback.py` — conditional exact-episode size fallback after identity/disposition filtering, without overriding other eligibility failures
- `rule_engine_provider.py` — shared cached rule-engine loading from database rules
- `rule_service.py` — CRUD/order logic for rules, export/import validation, existing-vs-imported diff preview and selected merge/replace application, and empty-database default-rule seeding from configured `rules.json`
- `decision_pipeline.py` — shared decision pipeline helpers (release ranking, best-release selection, rejection reasons)
- `tv_decision_service.py` — TV-specific decision logic (Search-for-new season-pack-first selection with exact episode fallback, Full-search broad pack evaluation, actionable staged selection) and incremental committed result-cache snapshots for SSE details refreshes
- `movie_decision_service.py` — movie-specific decision logic

**`integrations/`** — External service adapters
- `prowlarr_service.py` — Prowlarr indexer integration; LRU search cache (45s TTL, 50 entries), TV exact-episode, broad-pack, and guarded season-search helpers
- `qbittorrent_service.py` — qBittorrent download client integration; includes idempotent single/bulk torrent add, unfinished/completed listing, serialized `save_path`/`seeding_time` access, `set_torrent_location()` with `move=True`, and torrent deletion with configurable file removal
- `overseerr_service.py` — Overseerr request management integration; media-details cache has a 60s TTL, expiry pruning, and a 512-entry LRU bound; also resolves Seerr media IDs and marks media available
- `connection_tester.py` — external connectivity test helpers
- `plex_service/` — Plex media server integration: `service.py` (`PlexService` lookup, scan, episode availability), `cache.py` (scan-cycle cache), `models.py`

**`lifecycle/`** — Request/media lifecycle and state
- `lifecycle_service.py` — request lifecycle status transitions (TV DOWNLOADING transitions can be scoped to a release title's episode coverage); 30s TTL stats cache
- `activity_log_service.py` — activity/audit logging
- `pending_queue_service.py` — retry pending queue management (retries never give up: daily for the retry window, then weekly; only PENDING/SEARCHING requests are due); supports optional `commit=False` for batched transactions
- `episode_derive.py` — canonical derivation functions for TV episode/season/request statuses
- `episode_sync_service.py` — syncing episode availability from Overseerr and Plex
- `download_completion_service.py` — completion detection via qBit torrent list matching; qBit-finished torrents stay active until targeted Plex checks confirm availability
- `download_health_service.py` — strict client observations, suspended-time-aware stall warnings, and user-confirmed cooldown/recovery scoped to failed coverage; missing torrents are not completion evidence; a missing torrent is closed when Plex has everything it targets; also derives the "Downloaded, but not found in Plex" warnings (24h after an observed completion) for the dashboard and request details
- `download_queue_service.py` — active download deletion/reset workflow: removes qBit torrent data, marks Siftarr torrent discarded, and returns affected movie/TV request state to pending
- `qbit_move_service.py` — qBit move and retention service: selects eligible completed torrents (managed first, optional unmanaged fallback), computes safe destinations using Siftarr metadata then regex fallback, moves via qBittorrent `set_location(move=True)`, updates move tracking fields on managed torrents, performs retention cleanup (remove old completed torrents by seeding_time, keep files); called from scheduler's download-completion loop
- `overseerr_sync_service.py` — best-effort lifecycle sync back to Overseerr (approves every linked Seerr request once, records `approved_at` on its link, and backs off failed automatic attempts)
- `request_link_service.py` — one local request per movie/show: finds the row for a media ID, links new Seerr requests, and reactivates denied/failed/completed/unreleased rows, and shows each row under its newest request's date and requester
- `unreleased_service.py` — unreleased content handling; `movie_available_from` gives the home-release date used by the verdict and the dashboard

**`releases/`** — Release processing and staging
- `release_parser.py` — parse release names; classifies exact episodes, season/multi-season/complete-series packs, multi-episode packs; `cached_parse_release_coverage` (lru_cache, maxsize=4096)
- `release_serializers.py` — API-facing serialization helpers
- `manual_search_service.py` — request-less search evaluation, confirmations, qBittorrent handoff and tracking
- `release_storage.py` — release persistence and reconstruction helpers; `store_search_results()` scopes cleanup by search source
- `staging_service.py` — stage/send workflows, staged torrent handling, and release handoff; sets TV episode statuses for handed-off releases without downgrading COMPLETED episodes
- `release_disposition_service.py` / `release_validation_service.py` — identity keys and target scopes, durable rejection matching, and shared identity/disposition handoff checks

**`utils/`** — Shared utility modules
- `http_client.py` — shared HTTP client lifecycle
- `async_utils.py` — `gather_limited` and `maybe_await` for optional async callbacks
- `sse.py` — `sse_response()` with the standard no-cache, no-buffering SSE headers
- `type_utils.py` — type conversion utilities
- `media_helpers.py` — media title/year extraction
- `torrent_identity.py` / `safe_names.py` — shared torrent hash/name parsing and safe filename/folder helpers
- `torrent_metainfo.py` — bounded, non-extracting BEP 3/BEP 52 file-path inspection for structural evidence; malformed metadata stays unknown
- `background_tasks.py` — background orchestration (DETAILS_SYNC_TASKS)

### `app/siftarr/templates/`

Server-rendered HTML templates.

- `base.html` — shared layout (nav bar shows user avatar/name + logout when logged in)
- `dashboard.html` — main dashboard UI; includes a qBittorrent-backed unfinished-download list with managed-only lifecycle actions and optional lazy WebUI iframe, plus the responsive request-details modal and staged/download controls
- `login.html` — Plex SSO login page with JS-driven OAuth PIN flow, denied-admin message, and safe next redirect handling
- `initial_plex_sync.html` — first-claim setup gate that opens the full Plex sync SSE stream, shows progress/retry/logout, and unlocks protected navigation only after successful completion
- `rules.html` — single-pane rules UI with unified rule table, multi-title tester, modal create/edit wizard, export, and import preview/merge UI with existing/imported keep selections
- `rules_decision_log.html` — Rules-area staging decision-log browser with filters, pagination, compact summaries, and expandable raw JSON
- `rule_form.html` — fallback full-page create/edit rule form
- `settings.html` — settings UI (manual actions, connection settings with Plex SSO status and API key reveal/copy/regenerate, non-secret backup export/preview/restore, scheduler interval controls/status, background job table/manual triggers, staging toggle, qBit mover settings with enable/path/retention toggles and manual trigger)
- `stats.html` — Stats UI tab with cards, range selector, empty/error/loading states, and lightweight chart containers for summary splits and time-series trends

### `app/siftarr/static/`

Static assets.

- `css/dashboard.css` — supplemental UI styling
- `css/tailwind.css` — built Tailwind CSS output (generated, committed)
- `css/tailwind-input.css` — Tailwind CSS v4 input with CSS-based theme configuration and custom component classes
- `js/dashboard.js` and `js/dashboard/` — generated browser assets for the dashboard entrypoint and its migrated TypeScript modules (details modal, releases, filters, staged actions, modals, search SSE, core utilities/state, and column resizing); canonical sources live under `frontend-src/dashboard/`
- `js/staging_decision_log.js` — generated client-side fetching, URL-backed filters, pagination, and raw JSON expansion for the Rules decision-log page; source is `frontend-src/staging_decision_log.ts`
- `frontend-src/dashboard/download_health.ts` — dashboard health warnings and explicit non-destructive recovery confirmation
- `js/progress_stream.js` — generated Settings Overseerr sync / Plex rescan SSE progress bar handling; source is `frontend-src/progress_stream.ts`
- `frontend-src/confirm_dialog.ts` — the shared in-app confirmation dialog (`window.siftarrConfirm` and `data-confirm` on forms), loaded by `base.html` on every page; do not use native `confirm()`
- `js/stats.js` — generated Stats API fetch/range handling and lightweight bar/time-series chart rendering; source is `frontend-src/stats.ts`
- favicon assets

## Tests map

Tests mirror the service subpackage organization under `tests/services/`:

- `tests/routers/auth/` — auth router coverage (login, plex auth, logout, session info)
- `tests/routers/auth/test_session_cookies.py` — HTTP response checks for configurable Secure session cookies
- `tests/test_startup_logging.py` — app, uvicorn, and entrypoint log output after the in-process startup migration
- `tests/routers/test_webhooks.py` — webhook payload validation and accepted request creation
- `tests/routers/test_manual_search.py` — manual search results, errors, confirmation and tracking
- `tests/routers/dashboard/` — dashboard page/API/action coverage, including details controls and SSE search streams
- `tests/routers/settings/` — settings page, connections, maintenance, and jobs coverage
- `tests/routers/stats/` — Stats page/API coverage, including protection, range validation, and JSON payload shape
- `tests/services/auth/` — PlexOAuthService token validation and auth_service (require_auth, get_session_user) tests
- `tests/services/admin/` — settings, scheduler, and Plex polling service tests
- `tests/services/decisions/` — rule engine, rule service (including import/export-backed default seeding), TV/movie decision service tests
- `tests/services/integrations/` — Prowlarr, qBittorrent, Overseerr, Plex service tests
- `tests/services/lifecycle/` — lifecycle, activity log, episode sync, download completion, qbit move service tests
- `tests/services/test_stats_service.py` — Stats aggregation/range unit tests
- `tests/services/test_search_history_service.py` — search history persistence, summary, and candidate snapshot tests
- `tests/services/releases/` — release parser, serializers, staging, and release selection tests
- `tests/services/utils/` — type utils tests
- `tests/routers/test_staged.py`, `test_rules.py`, `test_staging_decision_log.py`, `test_staged_check_now.py` — staged, rules, and decision-log router coverage
- `tests/integration/` — end-to-end TV season sweep and multi-season pack search flows on a real SQLite DB
- `tests/conftest.py` — shared `session_maker`/`db` in-memory SQLite fixtures; `tests/factories.py` — persisted model factories
- `tests/services/integrations/conftest.py` — shared Overseerr/qBittorrent/Prowlarr service fixtures and an `httpx.MockTransport` stub
- Top-level `tests/test_*.py` — cross-cutting checks (config, database/migrations, auth app flow, approval validation, version)
- `frontend-tests/unit/dashboard-regressions.test.js` — stat refresh, safe replace-title handling, and stale search-history response guards; replace-button title escaping also has coverage in `tests/routers/dashboard/test_template.py`

## CI/CD Workflows

- `.github/workflows/ci.yml` — quality gates (lint, format, typecheck, tests, Docker build) on push/PR to main/develop
- `.github/workflows/deploy.yml` — build and push Docker image to GHCR on `v*` tags
- `.github/workflows/release.yaml` — create GitHub Release with built Python package artifacts and auto-generated release notes on `v*` tags

## Database and operations

- `alembic.ini` / `db/alembic.ini` — local and container Alembic CLI configuration
- `db/alembic/env.py` — Alembic environment wiring
- `db/alembic/versions/` — focused schema migrations for incremental production upgrades
- container and FastAPI startup apply Alembic migrations to `head` before background work starts; FastAPI startup then seeds default rules for empty databases
- `docker/Dockerfile` — multi-stage production image build (Bun stage builds Tailwind CSS, Python stage runs the app)
- `docker/docker-compose.yml` — local container orchestration with `docker/siftarr-rules.json` mounted for empty-database rule seeding
- `docker/rebuild-run-logs.sh` — rebuild, run, and log-tail helper; converts dirty Git versions to PEP 440 before passing the Docker build version (use when deps change)
- `docker/dev-up.sh` — fast dev loop with volume mounts and uvicorn --reload; uses the same PEP 440-safe build-version conversion (daily use, no rebuild)
- `docker/docker-compose.override.yml` — dev overrides: source code volume mounts and `--reload` command
- `docker/entrypoint.sh` — container startup script

## Tailwind CSS Build

Tailwind CSS v4 is built with `@tailwindcss/cli`. Configuration lives in
`app/siftarr/static/css/tailwind-input.css` using CSS-based `@theme` settings;
there is no `tailwind.config.js`.

After changing custom styles, Tailwind theme values, or Tailwind classes in
templates, rebuild the CSS:

```bash
bun run build:css
```

The Docker multi-stage build uses Bun 1.4.3 to rebuild Tailwind CSS and the migrated
TypeScript modules automatically.

## Incremental TypeScript build

All migrated browser modules live in `frontend-src/`; `bun run build:frontend`
compiles them to the existing static paths and promotes the dashboard entrypoint
to `app/siftarr/static/js/dashboard.js`. Commit generated JavaScript and use
`bun run verify:frontend-build` to detect stale output. The largest legacy
dashboard modules retain narrowly scoped transitional `@ts-nocheck` exceptions;
these are permitted by the dashboard ESLint override but do not disable the
compiler for the rest of the TypeScript tree.

### Dev mode

When running via `docker/dev-up.sh`, the app container mounts the host
`app/` directory and uses `uvicorn --reload` for instant restart on
Python/template changes. For Tailwind CSS changes, run a full Docker
rebuild (`docker/rebuild-run-logs.sh`).

## Quality gates

Run in this order:

```bash
bun run format:js:check
bun run lint:js
bun run typecheck:frontend
bun run verify:frontend-build
bun run test:js
uv run ruff format .
uv run ruff check .
uv run ty check
uv run pytest
```

## Update checklist for structural changes

Before merging a structural change, quickly verify:

- Does `repo-map.md` still reflect the current directory/module layout?
- Are renamed or deleted modules removed here?
- Are new routers/services/tests called out here if they matter to contributors?
- Do `AGENTS.md` and `README.md` need matching updates too?
