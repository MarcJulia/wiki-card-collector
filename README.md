# Wiki Card Collector (WCC)

Proof of concept for an automated card pack puller that interacts with an online gacha-style card game based on Wikipedia articles.

Built as a personal experiment to explore API automation, local data persistence, and terminal-based UIs.

## Features

- Automated pack pulling at configurable intervals
- Local SQLite collection storage with stat tracking
- Pity system, trophies, and raid battles
- Encrypted backups
- Interactive terminal UI

## Usage

```bash
python3 autopull.py
```

No external dependencies — uses only the Python standard library.

## Controls

- **r** — Start a raid battle during the wait timer
- **Ctrl+C** — Gracefully stop

## Configuration

Edit the constants at the top of `autopull.py`:

| Variable | Default | Description |
|---|---|---|
| `REFILL_SECONDS` | `60` | Seconds between pulls |
| `MAX_PACKS` | `10` | Max packs per session |
| `GOLD_PACK_THRESHOLD` | `10` | Pulls without SR+ before gold pack |
| `EXPORT_EVERY` | `100` | Pulls between backups |
| `EXPORT_PASSWORD` | — | Password for encrypted backups (via `.env`) |

Copy `.env.example` to `.env` and set your password:

```bash
cp .env.example .env
```

## Disclaimer

This project is a proof of concept for educational purposes only. Not intended for production use.
