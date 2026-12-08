# Changelog

## 0.3.0

- First published release.
- Native Kiro Crew page: stat cards, four "month at a glance" pies, daily stacked bars with a cumulative line (stops at today for the current month), nested session table, month picker.
- Month range February 2026 to the current month; the backend answers 400 outside it.
- Closed months are cached on disk; ETag and Last-Modified with 304 responses.
- Report module vendored in `backend/`, so the app has no dependency outside its own directory.
