# novel-review

A Python tool that runs unattended, finds novels on chosen sites that match chosen categories,
rejects unwanted ones, judges quality with AI **before** downloading, and downloads only the
ones that pass, as EPUB.

**Status:** early development (0.15.0). All build phases from the plan are coded and tested
offline. See [PLAN.md](https://github.com/pavlovt/novel-review/blob/main/PLAN.md).

## Install

Needs Python 3.10 or newer on Windows.

```powershell
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
pipx install lightnovel-crawler==4.14.0
```

The downloads are checked against lncrawl 4.14.0. It needs Python 3.13 or older (its `grpcio` and
`zstd` dependencies have no 3.15 builds), so add `--python <path to python 3.13>` if your default is newer.

Before a real run:

- `lightnovel-crawler` (the download engine) must be on PATH.
- Set `ANTHROPIC_API_KEY` as a user environment variable; the AI review uses it.
- Set `download.library_dir` in `config.yaml`. It holds `_inbox/`, `_discarded/` and one folder
  per shelf.

## Use

Commands read `config.yaml` and `novel_review.db` from the current folder (`--config`, `--db`
to change).

| Command | What it does |
| --- | --- |
| `novel-review run --want fantasy=3 --want sci-fi=2` | Fills the quotas: discovers, filters, reviews with AI, downloads the ones that pass into the inbox. Without `--want` it uses `default_quota` from the config. |
| `novel-review serve` | Starts the web UI at http://127.0.0.1:8000. |
| `novel-review serve --exit-with-parent` | Same as `serve`, but stops when its standard input closes. The desktop app uses this. |
| `novel-review status` | Prints the latest run, novels per state and the inbox size. |
| `novel-review discover --category fantasy` | Lists candidates with rating and the stage 1 verdict. No AI, no download. |
| `novel-review add URL` | Queues any lncrawl-supported novel URL. |
| `novel-review review URL --category fantasy` | Runs stages 1 to 5 on a queued URL. |
| `novel-review import-library DIR` | Registers EPUBs you already have, so they count as duplicates. |
| `novel-review calibrate [FILE]` | Compares the AI with your verdicts on a calibration set. |

The web UI has these screens: dashboard (live run progress), new run, review inbox, shelves,
possible duplicates, candidates, novel detail, AI vs you, add URL and configuration.

With `review.use_batches: true` (the default) a borderline novel is not sent to Opus at once. It
is queued, and at the end of the run all queued novels go to Opus as one Message Batch (half
price, answered within 24 hours). Books waiting for Opus count toward the run's quota, so a big
job such as `--want fantasy=100` does not review more candidates than it needs. The next run (or
the dashboard's "Top up") applies the answers first, downloads the accepted books and carries on
discovering for what is still missing. `status` shows how many are waiting. Set it to `false` to
review everything at once at full price.

A daily run with Windows Task Scheduler is described in [docs/scheduling.md](docs/scheduling.md).

## Desktop app

A Windows desktop app (Tauri window around the same web UI) starts and stops the server itself, so no terminal is needed. Data lives in `%APPDATA%\novel-review` (override with `NOVEL_REVIEW_HOME`). Build, install, data move and debugging are described in [docs/desktop.md](docs/desktop.md).

## Develop

```powershell
.venv\Scripts\python -m pytest
.venv\Scripts\python -m ruff check .
```

HTMX 2.0.4, its SSE extension 2.2.2 and Pico.css 2.0.6 are vendored in
`src/novel_review/web/static` (BSD and MIT licences).

## Licence

MIT
