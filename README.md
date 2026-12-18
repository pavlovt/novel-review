# novel-review

A Python tool that runs unattended, finds novels on chosen sites that match chosen categories,
rejects unwanted ones, judges quality with AI **before** downloading, and downloads only the
ones that pass, as EPUB.

**Status:** early development (0.9.2). All build phases from the plan are coded and tested
offline. See [PLAN.md](https://github.com/pavlovt/novel-review/blob/main/PLAN.md).

## Install

Needs Python 3.10 or newer on Windows.

```powershell
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
pipx install lightnovel-crawler
```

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
| `novel-review status` | Prints the latest run, novels per state and the inbox size. |
| `novel-review discover --category fantasy` | Lists candidates with rating and the stage 1 verdict. No AI, no download. |
| `novel-review add URL` | Queues any lncrawl-supported novel URL. |
| `novel-review review URL --category fantasy` | Runs stages 1 to 5 on a queued URL. |
| `novel-review import-library DIR` | Registers EPUBs you already have, so they count as duplicates. |
| `novel-review calibrate [FILE]` | Compares the AI with your verdicts on a calibration set. |

The web UI has these screens: dashboard (live run progress), new run, review inbox, shelves,
possible duplicates, candidates, novel detail, AI vs you, add URL and configuration.

A daily run with Windows Task Scheduler is described in [docs/scheduling.md](docs/scheduling.md).

## Develop

```powershell
.venv\Scripts\python -m pytest
.venv\Scripts\python -m ruff check .
```

HTMX 2.0.4, its SSE extension 2.2.2 and Pico.css 2.0.6 are vendored in
`src/novel_review/web/static` (BSD and MIT licences).

## Licence

MIT
