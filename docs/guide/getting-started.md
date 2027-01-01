# Getting started

This page installs novel-review, sets up the config, and runs it once from the command line and once from the web
UI. For the Windows app instead, see [Desktop app](../desktop.md).

## Requirements

- Python 3.10 or later, on Windows. Opening a book in your EPUB app from the web UI works on Windows only.
- lightnovel-crawler 4.14.0. The downloads are checked against that version. It needs Python 3.13 or older.
- An Anthropic API key for the AI review.

## Install

```powershell
git clone https://github.com/pavlovt/novel-review
cd novel-review
python -m venv .venv
.venv\Scripts\pip install -e .
pipx install lightnovel-crawler==4.14.0
```

If your default Python is newer than 3.13, give pipx an older one:
`pipx install lightnovel-crawler==4.14.0 --python <path to python 3.13>`.

novel-review looks for the `lncrawl` command on `PATH`, and in `~\.local\bin` where pipx puts it. If it is missing,
a download fails with `lncrawl not found`.

Set the API key as a user environment variable, then open a new terminal:

```powershell
[Environment]::SetEnvironmentVariable("ANTHROPIC_API_KEY", "<your key>", "User")
```

Without a key a run still works, but [nothing is reviewed by AI](pipeline.md#without-an-api-key), and the dashboard
shows a warning.

## The config

Every command reads `config.yaml` and `novel_review.db` from the current folder. Use `--config` and `--db`
before the command to point elsewhere:

```powershell
novel-review --config D:/Books/config.yaml --db D:/Books/novel_review.db status
```

The repository comes with a `config.yaml` for English books and a `config.ru.yaml` for Russian ones. The one
setting you must change is where the books go:

```yaml
download:
  format: epub
  library_dir: D:/Books/novels
```

A run refuses to start while `library_dir` is empty. The rest works as shipped: 44 categories, four English sites, and a default quota of fantasy 5 and sci-fi 3. [Configuration](configuration.md)
explains every key.

The config is checked when a command starts. A wrong key or value stops it with a list of the problems, one per
line, for example `review: reject_at must not exceed accept_at`.

## A first run from the command line

See what one category finds, without AI and without downloading:

```powershell
novel-review discover --category fantasy --limit 5
```

Each line shows the title, the rating and votes, the genres, the chapter count, and the verdict of the free
checks (`ok`, or `reject:` and why).

Then run it for real with a small quota:

```powershell
novel-review run --want fantasy=2
```

The run discovers, filters, reviews and downloads until two fantasy books are in the inbox or the sites run out of
candidates. It prints a summary such as `fantasy: got 2 of 2`, or `found 1 of 2` with the main reasons for the
rejections. Without `--want` it fills `default_quota` from the config.

With the default `review.use_batches: true`, a book whose score is borderline waits for a second opinion that
comes in a batch. The run waits for it before it ends, which can take up to a day. `novel-review status` shows how
many are waiting.

## A first run from the web UI

```powershell
novel-review serve
```

Open http://127.0.0.1:8000. The web UI starts even without a `config.yaml`, so you can paste one in on the
**Config** screen.

1. **New run**: choose a **Language**, pick categories from the dropdown, set a number for each, and press
   **Start run**. Leave the sites unticked to use them all.
2. **Dashboard**: follow the active run at the top with live activity, per-book review details and download status,
   and **Pause** / **Resume** / **Stop** controls.
3. **Batches** / **Inbox**: when the books arrive, open the batch on **Batches** (or **Inbox** if enabled via
   `ui.show_inbox`) to add the books you like to **Favorites**, mark them as already read, or reject them.

A run started from the web UI runs inside the server. If you stop the server, the run stops too. It is kept
as paused: press **Continue** on the dashboard to go on.

## Where the files go

| What | Where |
| --- | --- |
| Downloaded books | `<library_dir>/en/_inbox/<batch>/`, Russian ones under `ru/` |
| Read, discarded | `<library_dir>/en/_read/`, `en/_discarded/` |
| Locks | `<library_dir>/_run*.lock`: one per run that is going, and one for a download outside a run |
| Database | `novel_review.db` in the current folder, or the `--db` path |
| Log | `novel_review.log` next to the database (1 MB, three old files kept) |

The database keeps every novel seen, every decision, score and reason, so a novel is not reviewed twice. Keep
it: deleting it means duplicates are no longer recognised. [Library](library.md) explains the folders.

## Next

- [Pipeline](pipeline.md) explains what a run checks, in order.
- [Configuration](configuration.md) is every setting.
- [Scheduling](../scheduling.md) runs it every night.
