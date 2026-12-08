# Changelog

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
