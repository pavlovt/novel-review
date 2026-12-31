# novel-review

![novel-review: web novels reviewed before they are downloaded](images/banner.png)

A Python tool that finds novels on web-novel sites by category, filters out the ones you do not want, has AI
judge their quality **before** anything is downloaded, and saves only the good ones as EPUB. It runs unattended
from the command line or Task Scheduler, or from a web UI on your own machine. English and Russian books have
their own runs and settings.

novel-review is MIT licensed. The current version is 0.46.10, in early development.

## How it works

A run gets a quota per category, such as fantasy 5 and sci-fi 3. It browses the sites for candidates, best rated
first, and sends each one through a funnel from the cheapest check to the costliest: free checks on the listing
(genre, chapters, rating, exclusions, duplicates), a short AI screen of the synopsis, a few sample chapters with
free text checks, and an AI review of those chapters. Only a book that passes all of them is downloaded in full,
and the run stops for a category once its quota is filled. Every download lands in your inbox, where you have the
last word. See [Pipeline](guide/pipeline.md).

## What it needs

- Python 3.10 or later, on Windows.
- [lightnovel-crawler](https://github.com/dipu-bd/lightnovel-crawler) 4.14.0, installed with pipx. It is the
  download engine, and its `lncrawl` command must be on `PATH`.
- An `ANTHROPIC_API_KEY` environment variable: the AI review uses it. Without one a run
  downloads every book that passes the other checks, and you judge them yourself.

## Install

```powershell
git clone https://github.com/pavlovt/novel-review
cd novel-review
python -m venv .venv
.venv\Scripts\pip install -e .
pipx install lightnovel-crawler==4.14.0
```

lncrawl needs Python 3.13 or older. If your default Python is newer, add `--python <path to python 3.13>` to the
`pipx install`.

## Quick start

```powershell
# in config.yaml, set download.library_dir, for example D:/Books/novels
novel-review discover --category fantasy        # what the sites offer; no AI, no download
novel-review run --want fantasy=3               # review and download 3 fantasy novels
novel-review status                             # the latest run and the inbox size
novel-review serve                              # the web UI at http://127.0.0.1:8000
```

## Features

- **Categories** built from site genres and keywords, with a quota per category for each run.
- **Free filters first**: excluded genres, authors, URLs, title patterns and keywords, minimum chapters, status,
  and a rating weighted by its number of votes.
- **AI review of sample chapters** on six criteria with weights you set, and a second model for the borderline
  ones, sent as a half-price batch.
- **No duplicates**: the same novel on another site, or a book you already read, is never fetched again.
- **Your own rules**: reject a book in the inbox, explain why, and the AI turns it into a rule for later reviews.
- **A library on disk**: foldable batches (one inbox folder per run), and Already read and Discarded folders, one
  set per language.
- **Favorites** in your own categories and subcategories, with a button that finds and downloads new chapters.
- **Russian books** from author.today and free Russian sites, with FB2 converted to EPUB.
- **A web UI** with live run monitoring (per-book review details, download status, and pause, resume, and stop
  controls), and a Windows desktop app around it.

## Guides

1. [Getting started](guide/getting-started.md): install, the config, a first run from the CLI and the web UI.
2. [Pipeline](guide/pipeline.md): the stages, the AI score, the borderline model and duplicates.
3. [Configuration](guide/configuration.md): every section of `config.yaml` and `config.ru.yaml`.
4. [CLI](guide/cli.md): every command and option.
5. [Web UI](guide/web-ui.md): every screen and what its buttons do.
6. [Library](guide/library.md): batches, folders, favorites and new chapters, read and discarded books, imports.
7. [Russian books](guide/russian.md): the Russian sources, downloads, FB2 and the manual list.
8. [Desktop app](desktop.md): the Windows app, its data folder, building and debugging it.
9. [Scheduling](scheduling.md): a daily run with Windows Task Scheduler.
10. [Security](guide/security.md): what the web server protects, and what it does not.

## More

- [README](https://github.com/pavlovt/novel-review/blob/main/README.md): the short version of these pages.
- [PLAN.md](https://github.com/pavlovt/novel-review/blob/main/PLAN.md): the design. Parts of it are older than
  the code.
- [Source on GitHub](https://github.com/pavlovt/novel-review).
