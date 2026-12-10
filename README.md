# Credit Spend Reporting

Credit Spend Reporting is a Kiro Crew app that shows credit spend by week, month or year: stat cards, four "at a glance" pies, stacked bar charts with a cumulative line (hourly for a week, daily for a month, monthly for a year), and a session table. A Week | Month | Year switch and arrows move between periods.

It reports only what this gateway's local usage ledger recorded. Credit spend not associated with this gateway (the Kiro IDE, kiro-cli outside Crew, Kiro web UIs) is not included.

## Install

The app requires Kiro Crew 0.15.0 or later (`minKiroCrewVersion`). Installing from a git URL alone needs 0.13.0 or later, so 0.15.0 is the stricter requirement.

The app slug stays `credit-usage-app`, so commands and routes use that name:

```bash
kirocrew app install https://github.com/cabbey/credit-usage-app.git
kirocrew app enable credit-usage-app
```

Or use Apps > Library in the dashboard. Install and enable from the dashboard, or from your own terminal; the gateway refuses both from an agent shell. The app starts disabled. It is a third-party app, so Crew shows a trust prompt on first enable; review it before accepting.

## Permissions

The app declares only `permissions.api`: `/apps/credit-usage-app/api` and `/apps/credit-usage-app/api/*`, its own backend. It declares no events, MCP tools, storage, cron or network access. The backend reads the gateway's usage ledger and session files under `~/.kiro/crew/` on your machine.

## Behavior

- Levels: Week (Monday to Sunday in the gateway host's local zone, 168 hourly bars), Month (daily bars) and Year (calendar year, monthly bars). There is no day level. A click on a year-chart month bar opens that month; a click on a month-chart day bar opens the week holding it.
- Range: the earliest week, month or year you can open is the one holding the first ledger day file; the latest is the current period. Anything else returns HTTP 400. The cumulative line stops at today.
- Time zone: everything (day and hour buckets, week/month/year boundaries, "today", the cumulative-line stop, the earliest/latest bounds) uses the local zone of the host the backend runs on, looked up on every request: `$TZ`, then the `/etc/localtime` link, then `/etc/timezone`, then the system's current UTC offset (a fixed offset with no DST rules). Ledger `ts` values are aware ISO strings with an offset and are converted into that zone before bucketing; a naive `ts` is read as wall-clock time in that zone. The zone name is in the payload as `tz` and in the intro line, and it is part of the cache key, so changing the host's zone re-buckets closed periods. Day files are named by the zone they were written in, so a period also reads the file of the day before it starts and of its end day. The earliest bound still comes from the first day file's name, so it can be off by a day near the first ledger day.
- Week hours are the local wall-clock hour. When clocks fall back, the repeated 01:00 hour lands in one bar (twice as tall); spring forward has no 02:00 bar. A week is always 168 hourly keys.
- Sessions: month and week keep the nested table. The year is a flat roll-up sorted by spend. Pages hold 100 rows; "Load more" appends the next page. Pages break only between top-level rows, so children stay with their parent.
- Caching: closed weeks and months are cached under the app's data directory (`~/.kiro/crew/apps/credit-usage-app/data/cache`) as full-fidelity aggregates (all agents, models, surfaces, users and session rows with per-day, and for weeks per-hour, values). The top-8 agent fold, colour slots, pies, the year cut and pagination are applied when a response is built, so a cached period and a fresh one always use the same agent set. A year is merged from its months (closed ones from the cache, the current one fresh). The current period is recomputed on every request. Entries are fingerprint-validated and written atomically; a corrupt or odd-shaped entry (including valid JSON that is not a cache entry) is recomputed.
- Subagent parents: `cache/subagent-parents.json` remembers which session spawned each subagent. Only new or changed transcripts and ledger day files are read. A parent that was found is final. A subagent with no parent is retried only when a transcript starts to reference it, when its state file names it, or on the first request after the backend starts and then about every 10 to 20 requests.
- Responses carry ETag and Last-Modified (the ETag covers range, start and paging) and honor conditional requests (304). Check order: 401, 400, 304, 200.
- Requests must carry the gateway's proxy signature, except `/health`.
- `backend/credit_usage_report.py` is bundled. Set `CREDIT_USAGE_REPORT_DIR` to load a different copy of that module.

## API

```
GET /apps/credit-usage-app/api/data?range=week|month|year&start=<id>&sessions_offset=N&sessions_limit=N
```

- `range`: `week`, `month` (default) or `year`.
- `start`: week = the Monday, `YYYY-MM-DD`; month = `YYYY-MM` (or `YYYY-MM-01`); year = `YYYY`. Default: the current period.
- `sessions_offset` (default 0) and `sessions_limit` (default 100, 1 to 500) page the session table.
- The old `?month=` parameter is gone.

The JSON holds `range`, `start`, `end` (exclusive), `resolution` (`hour`, `day`, `month`), `keys` and `labels` (one per bar), `cumulative`, `charts`, `agent_order`, `sessions`, `total`, `active`, `ndays`, `earliest`, `latest` (period ids for this range), `first_day`, `today`, and `sessions_total`, `sessions_offset`, `sessions_limit`, `sessions_next` (null on the last page).

## Tests

```bash
python3 -m pytest tests -q
```

The suite is self-contained: it builds a small synthetic ledger and session folders in a temporary directory. Tests that are parametrized over "real" also run against a copy of your real ledger when one exists (the real files are only read) and skip otherwise. Set `CREDIT_USAGE_BASELINE_HTML` to a saved standalone report to enable the byte-for-byte comparison.

## Update

```bash
kirocrew app update credit-usage-app
```

Or press Update on the app's Library tile. Bump `version` in `app.json` and push before updating.

## Layout

```
app.json
backend/server.py, backend/credit_usage_report.py
tests/test_ranges.py
ui/dist/index.mjs      committed build artifact, no build step
assets/icon.svg, icon-dark.svg (sources), icon.png, icon-dark.png
ui/icon.png            sidebar icon (copy of assets/icon.png)
```
