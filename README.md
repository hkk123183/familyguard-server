# FamilyGuard backend

Small family backend for the FamilyGuard Android MVP.

- `GET /healthz`
- `POST /api/heartbeat`
- `GET /api/policy`
- `GET /api/state`
- `POST /api/apps`
- `POST /api/lock`
- `POST /api/request`
- `POST /api/decision`

Environment:

- `FAMILY_TOKEN` — family token shared by both phones (set in Hostless).
- `DATABASE_URL` — Hostless managed PostgreSQL; if absent, local SQLite is used.
- `PORT` — provided by Hostless.

No location, messages, photos, or browsing data are stored.
