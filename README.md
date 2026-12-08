# Credit Spend Reporting

Credit Spend Reporting is a Kiro Crew app that shows credit spend by month: stat cards, four "month at a glance" pies, daily stacked bar charts with a cumulative line, and a nested session table, with a month picker.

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

- Months: February 2026 up to the current month. Other months return HTTP 400.
- Caching: closed months are cached under the app's data directory (`~/.kiro/crew/apps/credit-usage-app/data/cache`) and revalidated against the ledger. The current month is recomputed on each request. Responses carry ETag and Last-Modified and honor conditional requests (304).
- Requests must carry the gateway's proxy signature, except `/health`.
- `backend/credit_usage_report.py` is bundled. Set `CREDIT_USAGE_REPORT_DIR` to load a different copy of that module.

## Update

```bash
kirocrew app update credit-usage-app
```

Or press Update on the app's Library tile. Bump `version` in `app.json` and push before updating.

## Layout

```
app.json
backend/server.py, backend/credit_usage_report.py
ui/dist/index.mjs      committed build artifact, no build step
assets/icon.svg, icon-dark.svg (sources), icon.png, icon-dark.png
ui/icon.png            sidebar icon (copy of assets/icon.png)
```
