# novel-review

![novel-review: web novels reviewed before they are downloaded](docs/images/banner.png)

A Python tool that runs unattended, finds novels on chosen sites that match chosen categories,
rejects unwanted ones, judges quality with AI **before** downloading, and downloads only the
ones that pass, as EPUB.

**Status:** early development (0.47.0). All build phases from the plan are coded and tested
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

`lixnov.com` is not among lncrawl's own sites: novel-review brings a crawler for it
(`src/novel_review/lncrawl_sources/lixnov.py`, GPL-3.0 as a plug-in of lncrawl) and copies it into
lncrawl's data folder (`sources/novel_review/`) before it runs lncrawl. The site has ten genres;
a category whose genres it does not have gets no books from it.

Before a real run:

- The `lncrawl` command of `lightnovel-crawler` (the download engine) must be on PATH, or in
  `~/.local/bin`, where pipx puts it.
- Set `ANTHROPIC_API_KEY` as a user environment variable; the AI review uses it.
  Without a key a run downloads every book that passes the other checks, for you to judge.
- Set `download.library_dir` in `config.yaml`. It holds one folder per language (`en/`, `ru/`);
  see [Batches](#batches-and-the-library-layout).

## Use

Commands read `config.yaml` and `novel_review.db` from the current folder (`--config`, `--db`
to change).

| Command | What it does |
| --- | --- |
| `novel-review run --want fantasy=3 --want sci-fi=2 [--name "Winter picks"]` | Fills the quotas: discovers, filters, reviews with AI, downloads the ones that pass into the inbox, in a batch of its own (the optional name is the batch's name). Without `--want` it uses `default_quota` from the config. |
| `novel-review run --total 20 --want fantasy=8 --want sci-fi --want comedy` | 20 books in all: 8 fantasy, and the categories without a number share the rest; one that runs out passes its missing books on. |
| `novel-review migrate-library [--apply]` | Moves a library made before 0.19 (one shared `_inbox`, `_read`, `_discarded` and shelf folders) into the folder per language. Without `--apply` it only lists what it would move. |
| `novel-review serve` | Starts the web UI at http://127.0.0.1:8000. |
| `novel-review serve --exit-with-parent` | Same as `serve`, but stops when its standard input closes. The desktop app uses this. |
| `novel-review status` | Prints the latest run, novels per state and the inbox size. |
| `novel-review discover --category fantasy` | Lists candidates with rating and the stage 1 verdict. No AI, no download. |
| `novel-review progress [--every SECONDS]` | The latest run as it is now: books, scores and download progress. |
| `novel-review labels [--add]` | Lists genres and tags that no category covers; `--add` adds them to the config. |
| `novel-review add URL` | Queues any lncrawl-supported novel URL. |
| `novel-review review URL --category fantasy` | Runs stages 1 to 5 on a queued URL. |
| `novel-review import-library DIR` | Registers EPUBs you already have, so they count as duplicates. They take the config's language: use `--config config.ru.yaml` for Russian books. |
| `novel-review calibrate [FILE]` | Compares the AI with your verdicts on a calibration set. |
| `novel-review compare-screen [--model ID] [--limit N]` | Runs an OpenRouter free model over synopses Haiku already screened and counts where they agree. Needs `OPENROUTER_API_KEY`; calls nothing from Anthropic. |

The web UI has these screens: Dashboard (live run details, per-book review and download status,
pause/resume/stop controls, recent runs with duration), Runs, New run, Favorites, Candidates, Novel detail, Already read,
Duplicates, Manual list, Add URL, Configuration (with your own rules), Log and Help (the Inbox link is hidden by
default; set `ui.show_inbox: true` to show it, or visit `/inbox` directly).

With `review.use_batches: true` (the default) a borderline novel is not sent to the borderline model at once. It
is queued, and at the end of the run all queued novels go to the borderline model as one Message Batch (half
price, answered within 24 hours). Books waiting for the batch count toward the run's quota, so a big
job such as `--want fantasy=100` does not review more candidates than it needs. The run waits for the
answers, downloads the accepted books and carries on discovering for what is still missing, so it can take
up to a day longer. If you stop it while it waits, the next run applies the answers first.
`status` shows how many are waiting. Set it to `false` to review everything at once at full price.

A daily run with Windows Task Scheduler is described in [docs/scheduling.md](docs/scheduling.md).

## Batches and the library layout

Every run is a **batch**: the books it finds are kept together, so you can read a batch one book at
a time. Each language has its own folder, and inside it one folder per batch:

```
<library_dir>/
  en/
    _inbox/
      2026-12-20 fantasy 60, sci-fi 40/     <- one run (named after the date and the categories)
      2026-12-22 Winter picks/              <- a run you gave a name (New run form or --name)
      legacy/                               <- books from before batches (migrate-library)
      added by hand/                        <- books no run found (Add URL, Download now, imports)
    _read/   _discarded/                    <- flat; the database remembers each book's batch
  ru/
    (the same)
```

- The date always comes first, so batches sort in order. A name that is already taken gets ` (2)`.
- A book keeps the batch of the run that first looked at it, wherever its file ends up later, and
  **Undo** puts it back in that batch's folder.
- **Favorites** marks the books you like, without copying them, in categories and subcategories you make.
  A button checks them for new chapters and downloads those; see
  [the library guide](docs/guide/library.md#favorites).
- The Runs, Inbox and Already read screens filter by language and batch; you can create,
  rename, delete empty batches, and move books between batches on **Runs**.
- The database is shared by both languages: a book already downloaded, read or discarded in any
  earlier batch is never fetched again, and a copy of it on another site counts as a duplicate.
- Runs go side by side: a new one starts at once, never works on a book another run has, and takes
  turns with it downloading from a site.

Upgrading from 0.18: the database changes by itself. Move the files with
`novel-review migrate-library` (check the list) and then `novel-review migrate-library --apply`.
Inbox books go to the `legacy` batch of their language. Upgrading from before 0.25: shelves turn into
favorite categories by themselves.

## Free model for the synopsis screen

`review.free_screen_model` (empty, so off, in both configs; I tried `z-ai/glm-5.3:free` and it agreed with Haiku on 25 of 28 books, but it is slow and the free tier is capped near 50 requests a day, so it saves only pennies) sends the stage 2
synopsis screen to an [OpenRouter](https://openrouter.ai/collections/free-models) free model
instead of Haiku. It is for English runs only: a Russian config never uses it. Set the
`OPENROUTER_API_KEY` environment variable. The chapter review (stage 5), the borderline batches and the
rejection chat stay on Claude. If OpenRouter fails on one book, that book is screened by Haiku; if
the key is rejected, the model is gone or the daily free limit is used up, the rest of the run
uses Haiku. Without the key the whole run uses Haiku and the log says so. Each stage 2 result
records which model answered, and the run's token line lists the free model next to the Claude
models. OpenRouter lets an account make only about 50 free-model requests a day; adding 10 credits to the
account raises that to 1000 a day (the models stay free). Once the daily limit is hit, the rest of
the run uses Haiku. Before trusting a free model, run `novel-review compare-screen` to see how often it agrees
with the Haiku screens already stored in your database.

## Russian books

A separate run selected via the language dropdown (**New run** → choose **Russian**) with its own settings in
`config.ru.yaml`, next to `config.yaml`. The English run never reads it. From the command line:
`novel-review --config config.ru.yaml run --want fantasy-ru=3`.

- **Find and review:** `author.today` (add `free_only: true` to browse only free works),
  `litmarket.ru` (`free_only: true`), `litnet.com` (`free_only: true`), `fanfics.me` (Originals),
  `ficbook.net` (Originals), `fb2.top`, and `flibusta.site` (genre lists read newest first). The AI
  reviews Russian text with Russian checks and
  Russian prompts. Where supported, direct EPUB/FB2 downloads are preferred over chapter scraping.
- **Download and FB2 conversion:** Free `author.today` works download directly via `lncrawl`; paid
  ones search `samlib.ru` (author index cached two weeks, 1.5s pacing, title/volume and >=60% size
  checks) and then fall back across `litmarket.ru`, `litnet.com`, `fanfics.me`, `ficbook.net`, and
  `fb2.top`. `flibusta.site` books come as the site's FB2 file (else its EPUB, also when the book was added as EPUB); it is not one of
  the fallback sites. FB2/FB2.ZIP files (including from `fb2.top` and `flibusta.site`) are
  converted to EPUB automatically, and LitRes preview excerpts are rejected. Anti-bot challenges, Cloudflare gates, 18+ login walls, and
  HTTP 403 blocks are detected and skipped cleanly without bypassing them.
- **No free copy: the manual list.** A book the AI accepts when no free copy is available shows up
  under **Manual list** with its link. In an English run it counts toward the quota; in a Russian run
  it counts toward a separate cap of the same size per category, so it does not use up the quota for
  downloaded books. You get the file yourself and either upload it with **Import file** on the book's
  details page, or put it in the library folder and run `novel-review import-library DIR` (the file
  then fills the book's row, as long as its title and author match). It is not searched for again.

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
