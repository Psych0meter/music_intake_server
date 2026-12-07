# Architecture

```
scan_roots.txt (any NAS folders)
        │
        ▼
Recognition daemon (recognize.py, systemd: music-recognize.service)
  - SongRec + AcoustID on every file
  - iTunes verification on disagreement
  - Optional Whisper+Genius on total dead ends
  - Tags written in-place, file NOT moved
  - Row inserted into SQLite queue
        │
        ▼
Review UI (server.py, systemd: music-review-ui.service)
  http://<lxc-ip>:5000
        │
   Approve ──────────┐         Reject ──► /mnt/nas-intake/rejected/
        │             │
        ▼             ▼
  /mnt/nas-intake/approved/   (staged, NOT yet in final library)
        │
        ▼
beets import (import_approved.sh, systemd timer: music-import.timer, every 30min)
  - move + rename + tag + artwork + ReplayGain
        │
        ▼
/mnt/nas-intake/library/  (final organized library)
```

## Directory layout inside the LXC

```
/opt/music-intake/          # local disk only, never bind-mounted
├── venv/
├── app/
│   ├── server.py
│   └── templates/index.html
├── pipeline/
│   ├── recognize.py
│   └── import_approved.sh
├── db/
│   └── queue.sqlite3
└── config/
    ├── beets-config.yaml
    ├── secrets.env
    └── scan_roots.txt

/mnt/nas-source/            # bind mount, read side
/mnt/nas-intake/            # bind mount, managed output
    ├── approved/
    ├── rejected/
    └── library/
```

## Database

SQLite (WAL mode): the `queue` table, plus `scan_status` (progress and
pause/purge signalling), `settings` (detector configuration edited from the
web UI) and `file_quarantine` (deleted tracks kept restorable).

Schema changes are versioned SQL files in `migrations/`, applied by
`migrate.py` (run by `music-migrate.service`, which both long-running
services require). Each migration is applied in one transaction together with
its `schema_version` row, so a failure leaves the schema untouched, and a
backup of the database is written next to it (`*.pre-migrate-*.bak`, newest
three kept) before anything pending is applied. Neither `recognize.py` nor
`server.py` changes the schema.

## Why files aren't moved until approval

Any automated audio identification can be wrong — even a "100%
confidence" fingerprint match can be wrong, since fingerprint databases
are crowd-sourced and short/generic/sample-heavy audio can collide with
the wrong recording. Separating identification from the actual file move
means a bad match costs you one row in a review queue, not a
mis-filed/mis-renamed file buried in your library.
