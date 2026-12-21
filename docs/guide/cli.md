# CLI

Every command is `novel-review <command>`. `novel-review <command> --help` lists its options.

## Global options

They go **before** the command.

| Option | Default | |
| --- | --- | --- |
| `--config FILE` | `config.yaml` | the config to read |
| `--db FILE` | `novel_review.db` | the database |

```powershell
novel-review --config config.ru.yaml run --want fantasy-ru=3
```

The config is read and checked first. A missing or invalid one stops every command except `serve`, which starts
without it so you can create one in the web UI. `run` and `serve` log to `novel_review.log` next to the database.

## run

Fills the quotas: discovers, filters, reviews with AI, and downloads the books that pass into the inbox, as a
batch of its own. Needs `ANTHROPIC_API_KEY` and `download.library_dir`.

```powershell
novel-review run --want fantasy=3 --want sci-fi=2 --name "Winter picks"
```

| Option | |
| --- | --- |
| `--want CATEGORY=N` | the quota for one category; repeat it for more. Without it, `default_quota` from the config. |
| `--site HOST` | browse only this site; repeat it for more. It also skips the keyword search. |
| `--name NAME` | the batch's name. Default: the date and the categories. |

It prints a summary per category (`got 3 of 3`, or `found 1 of 3` with the main reasons for the rejections), the
books on the manual list, the duplicates skipped, the books held and the tokens used. A second run of the same
language while one is going stops with `another run is in progress`. It exits with 1 when the run failed.

## serve

Starts the [web UI](web-ui.md) at http://127.0.0.1:8000.

| Option | Default | |
| --- | --- | --- |
| `--host HOST` | `127.0.0.1` | the address to listen on |
| `--port N` | `8000` | the port |
| `--allow-remote` | off | allow a host other than `127.0.0.1`, `localhost` or `::1` |
| `--exit-with-parent` | off | stop when standard input closes |

Without `--allow-remote`, any other host is refused, because the web UI has no password. See
[Security](security.md). The desktop app uses `--exit-with-parent`, so the server stops when the app does.

## status

Prints the latest run of the config's language with its quotas, the number of novels in each state, the inbox
size, and how many borderline books wait for the batch. A run is `running`, `paused`, `finished`, `short` (a quota
was not filled), `stopped` (stopped by the user) or `failed`.

## progress

The latest run as it is now: the accepted and rejected books with their scores, and the download progress.

| Option | |
| --- | --- |
| `--every SECONDS` | repeat every N seconds while the run is `running` or `paused`, until it ends. Default: once. |

## discover

Lists what the sites offer for one category, with the rating and the stage 1 verdict. No AI, no download. The
novels it sees are stored as candidates.

```powershell
novel-review discover --category fantasy --site novelfull.com --pages 2 --limit 20
```

| Option | Default | |
| --- | --- | --- |
| `--category NAME` | required | the category |
| `--site HOST` | every site with an adapter | one site |
| `--pages N` | 1 | listing pages per site |
| `--limit N` | 10 | candidates per site |
| `--add` | off | add the new genres and tags it saw to the config as categories |

Without `--add` it only says how many new genres and tags it found.

## labels

Lists the genres and tags seen on stored novels that no category covers and no exclusion names, with how many
novels have them and on which sites. `--add` adds them to the config as categories. Labels for explicit content
are never added.

## add

Queues one novel URL from any site lncrawl supports. It reads the metadata with the site's adapter if the config
has one, else with lncrawl.

```powershell
novel-review add https://novelfull.com/the-mech-touch.html
```

It prints `queued #ID: title`. For an author.today URL, use `--config config.ru.yaml`.

## review

Runs stages 1 to 5 on a queued URL, as a fresh review, and prints the result and the reason. It does not download.
Needs `ANTHROPIC_API_KEY`.

```powershell
novel-review review https://novelfull.com/the-mech-touch.html --category sci-fi
```

## import-library

Registers EPUB files you already have, so they count as duplicates and are never fetched again. The files stay
where they are.

```powershell
novel-review import-library D:/Books/old-epubs
novel-review --config config.ru.yaml import-library D:/Books/russian
```

It reads every `*.epub` under the folder, including subfolders, and takes the title and author from the file. It
skips files in a `_discarded` folder, files already known, files it cannot read, and duplicates of known books. A
file that matches a book waiting on the manual list by title and author fills that book's row instead.
The books join the "added by hand" batch of the config's language, so use `config.ru.yaml` for Russian books. A
file in an `_inbox` folder goes to the inbox; any other is counted as shelved. It prints
`imported N, skipped M`.

## migrate-library

Moves a library made before 0.19, with one `_inbox`, `_read`, `_discarded` and set of shelves for both languages,
into the folder per language. Without `--apply` it only lists what it would move.

```powershell
novel-review migrate-library            # check the list
novel-review migrate-library --apply    # move the files
```

Inbox books go to the `legacy` batch of their language. A shelf that mixes both languages is left where it is.

## calibrate

Compares the AI with your own verdicts on novels you know, and suggests `accept_at` and `reject_at`. For each
entry it fetches the sample chapters and runs the text checks and the AI review. Needs `ANTHROPIC_API_KEY`.

```powershell
novel-review calibrate calibration/calibration.yaml
```

The file lists novels with a verdict of `good` or `bad` and a category from the config. About 20 of each is
enough:

```yaml
novels:
  - {url: "https://novelfull.com/the-mech-touch.html", verdict: good, category: sci-fi, note: "why"}
```

Scores are stored, so a second run only pays for new entries. `--force` reviews every entry again, for example
after you change a model. The default file is `calibration/calibration.yaml`.

## compare-screen

For English configs only. Runs the model named in `review.free_screen_model`, or `--model ID`, over synopses the
screen model has already screened, and counts where the two agree. Needs an `OPENROUTER_API_KEY`; it calls no
Anthropic model.

| Option | Default | |
| --- | --- | --- |
| `--model ID` | `review.free_screen_model` | the model to compare |
| `--limit N` | 50 | how many stored screens to compare |
| `--category NAME` | each book's own | screen all as this category |
