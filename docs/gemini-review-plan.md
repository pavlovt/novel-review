# Review of Gemini's commits f6970e6..2499f85: findings and fix plan

Reviewed on 2026-12-22, at version 0.21.2. Five commits, none with a Claude trailer:

| Commit | What it does |
| --- | --- |
| f6970e6 | Copy books to shelves (multi-shelf), searchable batch picker on import |
| 34a4636 | One New run form with a language selector and category multi-select |
| 041eee5 | Batches page, `ui.show_inbox` setting |
| e8634cd | Dashboard live details, pause / resume / stop, top-up removed |
| 2499f85 | Docs for the above |

Checks run: full test suite (578 passed, 2 skipped), `ruff check` (1 error, new), a read of every
changed source line, and two reproductions of suspected bugs in a temporary library.

## Findings

| # | Severity | Where | Problem |
| --- | --- | --- | --- |
| 1 | Bug | `runner.py`, `_run_body` | Stop pressed while a run winds down after a fatal AI error (`AIFatal` handler waits in `harvest(wait=True)`, which calls `checkpoint()`) raises `RunStopped` out of every handler. The run row is never finished (stays `running`/`paused`), executors are not shut down, temp folders stay, and the dashboard shows an active run nobody can control until the next run of that language. Reproduced. |
| 2 | Bug | `library.py`, `discard` / `mark_read` (and `reject`) | The book file is moved to `_discarded` / `_read` first, then shelf copies are deleted, then the database is updated. If one shelf copy cannot be deleted (open in a reader on Windows: `PermissionError`; or its path fails the library check), the database still says `inbox` at a path that no longer exists and the moved file is orphaned. Reproduced. |
| 3 | Waste | `web/run_screens.py`, `dashboard_ctx` | Every 2 s poll computes `progress.snapshot` for each language's latest run, and no template renders it any more; an active run's snapshot is computed twice. The snapshot now costs about six queries per book. |
| 4 | Lint | `web/app.py` | Unused import `urlencode`: `ruff check` fails (it was clean before). |
| 5 | Dead code | `web/run_screens.py`, `web/app.py`, `runner.py` | Top-up was removed, but `config_for`, `default_missing` and the `missing` parameter remain, and the run summary still says "top up once it has finished". |
| 6 | Minor | `web/app.py`, `web/run_screens.py` | `show_inbox_link()` re-reads and re-parses `config.yaml` on every page render. The Batches page decodes novel rows by hand (inline `import json`) instead of using `State`. |
| 7 | Hygiene | 5 files, repo setup | `runner.py`, `progress.py`, `web/app.py`, `tests/test_read.py`, `tests/test_book_language.py` were committed as CRLF, so the commits show about 3,000 changed lines that did not change. Cause: about 25 working-copy files are CRLF while the index holds LF, and `core.autocrlf` is `false`, so any edit to one of them is committed as CRLF, whoever makes it. |
| 8 | Versioning | 7 places | New features shipped with no version bump: still 0.21.2. |

## Behaviour changes that are documented, not bugs

- Accepting a book copies it to the shelf; the book stays in its batch and in the inbox.
- The Inbox link is hidden unless `ui.show_inbox: true` (also for configs that have no `ui` section).
- The dashboard shows book tables only for active runs; a finished run keeps only its summary.
- The Top up button is gone.
- Database migration 8 (`novel_shelves`) runs the first time the new code opens a database.

## Fix packages

Packages A, B and C touch different files and run in parallel. D runs after them because it
rewrites whole files.

| Package | Findings | Model | Files |
| --- | --- | --- | --- |
| A: stop during fatal wind-down | 1, wording of 5 | Opus 5.6 | `runner.py`, `tests/test_run_controls.py` |
| B: safe order in discard / mark_read | 2 | Sonnet 5.6 | `library.py`, `tests/test_library.py` |
| C: dashboard waste, dead top-up code, lint | 3, 4, 5, 6 | Sonnet 5.6 | `web/run_screens.py`, `web/app.py`, tests that pass `missing=` |
| D: `.gitattributes` (`* text=auto`) and renormalise, bump to 0.22.0 | 7, 8 | Haiku 5.5 | `.gitattributes`; every text file stored as CRLF (the 5 above and 7 older ones); the 7 version places |

Opus gets A because it is exception flow across threads; B and C are contained edits with a clear
test; D is mechanical.

Each package adds a regression test where one applies, runs its own tests and `ruff check`, and does
not commit. After each stage: full test suite, `ruff check`, read the diff, commit to `main`.

## Outcome

- A: 6612f56. Also fixed on the way: finished downloads are filed before the abort flag is set (a
  worker could delete a file that was about to be filed), and a Stop that no checkpoint noticed
  ends the run as `stopped`, not `failed`.
- B: b27b0f6. A shelf copy that cannot be removed keeps its shelf row and is reported after the
  book's state is saved. Also: no half-made file after a failed copy or move, shelf rename updates
  resolved paths, import changes the batch only after the move worked. Known side effect: rejecting
  a book while a shelf copy is stuck saves the rejection but does not open its chat.
- C: 2f3c20f.
- D: see the commits after C.

Version: 0.22.0 (MINOR: new pages and run controls; the changed accept behaviour is a breaking
change before 1.0, which also bumps MINOR).
