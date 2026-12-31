# Changelog

## 0.5.0

- New: summarize across instances. A bar at the top of the page lists this instance (always included) and any saved peer instances as toggle chips; by default only this instance is shown. Ticking a peer fetches its data and sums it into the page (every chart, the stat cards and the session table). A peer that cannot be reached, rejects the token or answers with something else is named under the bar and left out; the rest still renders.
- New API: `GET /api/instance?range=&start=` returns this instance's full-fidelity aggregate for one period as one JSON blob (`{"v": 1, "instance": {...}, "range", "start", "agg"}`). It accepts the gateway signature or `Authorization: Bearer <share token>`; the share token opens nothing else. `GET /api/data` takes `nodes=local,<peer id>,...` (unknown id: 400); without it the response is unchanged. `GET /api/nodes`, `POST /api/peers {name,url,token}`, `DELETE /api/peers/<id>` and `GET /api/share` manage peers and show this instance's port and token.
- Merging: day and hour buckets add per agent, surface, model and user. A real session from a peer is its own row, labelled `(<instance>)`, so two instances' chats never collide; fixed buckets such as `(cron)` combine. The agents broken out are the top 8 of the merged period.
- Peers live in `~/.kiro/crew/apps/credit-usage-app/data/peers.json` (mode 0600; tokens are never returned by the API). A peer is the base URL of another instance's app backend as reachable from this machine plus that instance's share token. Redirects are not followed, so the token only goes to the URL you typed. Remote Crew entries are not used because the hub's peer proxy forwards only the remote chat surface and refuses app routes.
- A "By instance" pie sits with the other at-a-glance pies when more than one instance contributed. It shows each instance's share of the period's credits; click a legend entry to hide it.
- Users are matched across instances by email: the same person under a Slack id on one install and a local-app id on another is one user in the by-user chart, labelled by the email. Users with no email in their label stay apart.
- Share over Tailscale: opening **Share this instance** starts a second listener on the host's Tailscale address (never loopback, LAN or wildcard) that serves only `GET /api/instance` with the share token, and shows a copyable share URL and token. A peer reading it with the token makes it persistent: it stays on after the panel closes and restarts with the app on the same port. With no connection it stops when the panel closes or a minute after the page goes away. **Stop sharing** turns it off. New routes: `GET /api/share/status`, `POST /api/share/close`, `POST /api/share/stop`; `/api/nodes` carries `sharing`.
- `POST`/`DELETE` requests are now signature-checked over their body.
- Tests: peer registry, merge, `/api/instance` auth, merged week, month and year, paging, a failing peer, a wrong-shape reply, a redirecting peer, and the share listener's lifecycle (close without a peer, persistence on a valid read, resume on the same port, heartbeat timeout, stop, no Tailscale).

## 0.4.3

- Changed: all day, hour, week, month and year bucketing, "today", the cumulative-line stop and the earliest/latest bounds now use the local time zone of the gateway host (resolved on every request from `$TZ`, `/etc/localtime`, `/etc/timezone`, then the system UTC offset) instead of America/Los_Angeles. Weeks still run Monday to Sunday.
- Ledger `ts` values (aware ISO with an offset) are converted into that zone before bucketing; a naive `ts` is read as wall-clock time in that zone. A period reads the day files from the day before its start to its end day, because files are named by the zone they were written in.
- The zone name is in the cache key and the ETag, so changing the host zone re-buckets closed periods instead of serving stale ones. The API payload carries `tz`, and the intro line says "Days and hours are in <zone>." The standalone HTML report says it too. With the host in Pacific time, totals and buckets are unchanged.
- DST is as before: a week has 168 hourly keys, the repeated fall-back hour is one bar (twice as tall), and the skipped spring-forward hour has no spend.
- Tests: the same ledger under America/Los_Angeles, Asia/Tokyo and Europe/London (days, week and month boundaries move, totals do not), DST days, zone resolution, and the zone in the cache key.

## 0.4.2

- Fixed: week view x-axis labels show the weekday only (`Mon`, `Tue`, ...) so they are no longer clipped; tooltips keep the full date and hour. On very narrow charts the 6-hourly ticks are dropped so the weekday labels never overlap.
- Changed: the pie legends lay out in two columns when the card is wide enough (a CSS grid, capped at two, long labels wrap) and stay one column when narrow. Pie size, the click-to-hide toggle and the font are unchanged.

## 0.4.1

- Fixed: a memoized closed period no longer keeps an old `latest`, `earliest`, `today` or `first_day`; they are applied to a copy on every request, so the next arrow and "This week/month" stay right after a rollover.
- Fixed: a late "Load more" response for an earlier period is ignored, the button is disabled while a period loads, and the extra rows reset as soon as the period changes.
- Fixed: a cache file that is valid JSON but not a cache entry (a list, wrong inner shape) is a miss and is rewritten, instead of failing the request for good. Unexpected errors now return a 500 JSON body instead of dropping the connection.
- The backend is threaded (daemon threads) with a 10 second socket timeout, so one idle connection no longer blocks other requests.
- A `nan` proxy timestamp is rejected, and the cache fingerprint uses Pacific time for the period end.
- The test suite is self-contained (synthetic ledger in a temporary directory); real-ledger runs are optional extras. Several weak assertions were made real, and tests cover the memo, odd cache files, closed-year 304, the 500 path and idle connections.

## 0.4.0

- Week | Month | Year levels. Week: Monday to Sunday (Pacific dates) with 168 hourly bars and day-boundary labels. Year: calendar year with monthly bars and a flat top-sessions roll-up. Click a year-chart month bar to open the month, or a month-chart day bar to open its week.
- Navigation is limited to what the ledger covers: the earliest period is the one holding the first ledger day file, the latest is the current one, and the backend answers 400 outside it. This replaces the fixed February 2026 lower bound.
- New API: `GET /api/data?range=week|month|year&start=<id>&sessions_offset=N&sessions_limit=N`. The `?month=` parameter is removed. Session tables page at 100 rows with a "Load more" button; pages break between top-level rows.
- The cache now stores a full-fidelity aggregate per closed week or month (all agents, models, surfaces, users, session rows with per-day and per-hour values). The top-8 agent fold, colour slots, pies and the session cut happen when a response is built, which fixes cached months keeping a stale agent set. A year is merged from its months and equals a one-pass computation (a session active in two months is one row).
- The subagent-to-parent map is persisted in the app data dir and updated incrementally; a found parent is final. Computing the current period no longer rescans every session transcript.
- The top-agent ranking reads per-file totals from the cache.
- Stat cards, pies and captions adapt their wording to the level; user-visible strings are gathered in a `STR` table in the UI bundle.
- Added `tests/test_ranges.py`.

## 0.3.2

- Version bump so an installed copy updates: the 0.3.1 coin icons and rename were never applied to the live install, which kept the 0.3.0 placeholder square. No icon path changes: `iconPath`, `iconPathDark` and `ui.pages[0].iconUrl` stay as in 0.3.1.

## 0.3.1

- Renamed to "Credit Spend Reporting" (display name, page label, page and report titles). The slug `credit-usage-app`, routes and API permissions are unchanged.
- Requires Kiro Crew 0.15.0 or later (`minKiroCrewVersion`).
- New store icon (five stacks of gold coins, light and dark variants) with an SVG source in `assets/icon.svg`.
- Sidebar icon (`ui.pages[].iconUrl`) uses a copy of the icon at `ui/icon.png`.
- Added a Source link to the store page.

## 0.3.0

- First published release.
- Native Kiro Crew page: stat cards, four "month at a glance" pies, daily stacked bars with a cumulative line (stops at today for the current month), nested session table, month picker.
- Month range February 2026 to the current month; the backend answers 400 outside it.
- Closed months are cached on disk; ETag and Last-Modified with 304 responses.
- Report module vendored in `backend/`, so the app has no dependency outside its own directory.
