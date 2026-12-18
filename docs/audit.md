# novel-review audit (2026-12-18, version 0.8.0)

Scope: all of `src/novel_review` (about 3,500 lines), the templates, config, docs and scripts.
Method: read every source file; ran the test suite (111 passed) and ruff (clean); looked at the
local `novel_review.db` read-only (80 candidates, no runs yet). Nothing was run against live
sites or the Anthropic API, so two findings are marked "not verified live".

## Summary

The code is small, readable and well layered: pure parsers, a state library with no HTTP or CLI
code, injected dependencies everywhere, and fast offline tests. SQL is parameterised, templates
autoescape, YAML uses `safe_load`, lncrawl runs as a subprocess without a shell, and files are
moved rather than overwritten.

The main problems are in how the parts are wired together, which the offline tests (all fakes)
cannot see:

- Three configured filters or options do nothing in a real run (site selection in the UI,
  `max_months_since_update`, `reject_mtl`), and `use_batches` is not implemented.
- Discovery always looks at the same first 30 novels per site and category, so an unattended
  daily run will stop finding anything new after the first few runs.
- A crash or a stopped server leaves a lock file that blocks every later run until it is deleted
  by hand.
- The web UI accepts state-changing POSTs from any web page open in the same browser.

## 1. Bugs

### High

| # | Problem | Where |
| --- | --- | --- |
| 1 | **Discovery never goes deeper.** The `limit` counter is shared across all genres of a category, and a run uses `pages=2, limit=30`. For `fantasy` the 30 are used up by the first genre, so Xianxia, Xuanhuan and Wuxia are never listed. Every run fetches the same 30 detail pages per site again (known URLs are not skipped before the fetch), and once those are decided the quota cannot be filled. Neither the CLI nor the UI exposes `pages` or `limit`. | `discovery/__init__.py:47-55`, `runner.py:120`, `cli.py:106` |
| 2 | **Stale lock blocks all runs.** The lock file stores the PID but nothing checks it. A crash, a reboot, a Task Scheduler stop after 12 hours, or stopping `serve` during a run (the run is a daemon thread) leaves `_run.lock` behind and the run row stays `running` forever. Every scheduled run then exits with "locked", and the dashboard event stream polls without end. An exception outside the per-novel `try` also skips `finish_run`. | `runner.py:65-72`, `runner.py:126-131`, `web/screens.py:89`, `web/screens.py:164` |
| 3 | **Site selection in "New run" is ignored.** `default_run_starter` receives `sites` and does not pass it to `runner.run`. The test only checks a fake starter. | `web/screens.py:73-85`, `tests/test_web_phase5.py:153` |
| 4 | **`max_months_since_update` never rejects anything.** No adapter sets `last_update`, and the field lists used to store a candidate leave it out. All 80 rows in the local database have it empty. | `discovery/novelfull.py:76`, `discovery/freewebnovel.py:75`, `runner.py:24`, `adding.py:9` |
| 5 | **`reject_mtl` is lost in runs.** `has_mtl` exists on `Candidate` but has no database column; the run rebuilds the candidate from the row, so it is always false. The `mtl` and `language` values that come back with the sample are thrown away too. | `runner.py:194-198`, `filters.py:35-44`, `pipeline.py:50` |
| 6 | **Queued URLs are never processed by a run.** `add URL` stores a candidate, but a run only considers novels it discovers itself, plus approved ones without a file. Only `review URL --category` handles them, and the web UI has no button for that. "Re-review" has the same gap: it sets the state to `candidate` and then waits to be rediscovered. | `runner.py:232-269`, `web/app.py:24` |

### Medium

| # | Problem | Where |
| --- | --- | --- |
| 7 | **Detail-page actions have no state check.** Approve, Reject and Re-review are shown and accepted for every state. Rejecting a shelved or inbox book leaves the file on disk but removes the book from its shelf or the inbox. Approving an inbox book makes it `approved` with a file, which no screen lists. Only "Download now" is guarded. | `web/templates/detail.html:9`, `web/app.py:114-130` |
| 8 | **Held novels pay again.** `review_novel` has no resume: a novel held at stage 5 repeats the AI synopsis screen and the sample download on every run. The `error` stage row is never cleared after a later success. | `pipeline.py:38-50`, `runner.py:155-158` |
| 9 | **A bad API key is tried on every candidate.** Only `AIError` is handled; authentication, billing and rate-limit errors fall into the generic per-novel handler, so the run walks the whole list and records an error on each novel. | `pipeline.py:40`, `runner.py:222` |
| 10 | **`max_tokens` is likely too low (not verified live).** The screen uses 600 and the review 2,000. Per the current API reference, Haiku 5.5 and Opus 5.5 think by default and thinking counts against `max_tokens`. A truncated answer becomes "no usable answer" (hold) or a validation exception. | `ai_review.py:96`, `ai_review.py:99` |
| 11 | **The sample URL has no scheme (not verified live).** `review_novel` passes the normalised URL (`novelfull.com/x.html`) to lncrawl, while the download and calibration paths add `https://` first. lncrawl's host lookup accepts a bare host, so it may work, but no test covers it. Normalising also drops `http` versus `https` and `www.`, so a site that needs either cannot be fetched again. | `pipeline.py:50`, `runner.py:84`, `calibrate.py:73`, `dedup.py:20-27` |

### Low

- `use_batches: true` is read and never used. `config.py:55`
- The prompt-caching marker has no effect: the system prompt is about 150 tokens, below the
  minimum cacheable size. `ai_review.py:84`
- `site_means` is never supplied, so the Bayesian prior is always `default_site_mean`.
  `filters.py:86`
- The calibration report has a "borderline" bucket, but the pipeline rejects every final score
  below `accept_at`. `calibrate.py:110-111`, `ai_review.py:120`
- Calibration entries are stored as ordinary candidates in the production database.
  `calibrate.py:64`
- One failing novel page ends the listing for that site. A blocked page (for example a
  Cloudflare check) is stored as a candidate with an empty title. `discovery/__init__.py:50-55`
- URL normalisation drops every query parameter that starts with `ref` or `source`
  (`reference`, `sourceId`). `dedup.py:15-24`
- A possible duplicate of an already rejected novel is held and shown in the Duplicates queue.
  `runner.py:199-218`
- The file move and the database update are separate steps; a crash between them leaves an
  orphan file. `library.py:100-101`
- `download_now` records a download error on the novel when the only problem is that a run holds
  the lock. `runner.py:98-107`
- The text checks reject a novel when any sample chapter is under 1,500 characters; the latest
  chapter is often a short notice. The thresholds cannot be set in `config.yaml`.
  `heuristics.py:113-124`

## 2. Security

The server binds to 127.0.0.1 and has no login, which is fine for a personal tool. The gap is
that the browser is not part of that boundary.

- **No cross-site request check (medium).** Any web page open in the same browser can submit a
  form to `http://127.0.0.1:8000`. That can start runs (spends API money), overwrite
  `config.yaml` including `library_dir` and `lncrawl_index` (`POST /config`), delete discarded
  files, and make the server fetch any URL (`POST /add`). There is also no `Host` check, so a
  DNS-rebinding page could read responses as well.
  Fix: one middleware that rejects a POST whose `Origin` or `Sec-Fetch-Site` is not same-origin,
  plus Starlette's `TrustedHostMiddleware` for `127.0.0.1` and `localhost`.
- **`serve --host 0.0.0.0` exposes everything without a password (low).** Print a warning, or
  refuse a non-loopback host unless a flag is given.
- **Novel text reaches the model as plain user content (low).** A chapter could contain text
  written to raise its own score. Wrap the sample in tags and tell the model in the system
  prompt that the sample is material to judge, not instructions.

No problems found in: SQL (all parameterised), template output (autoescape on, messages
escaped), YAML loading, subprocess calls, shelf and file names (Windows reserved names and
illegal characters are handled), cover serving.

## 3. Robustness and operations

- **No schema version.** Tables are created with `CREATE TABLE IF NOT EXISTS` only. Fixing
  findings 4 and 5 needs new columns, so add `PRAGMA user_version` and a small migration step
  first. `state.py:10-69`
- **No indexes** on `novels.state`, `scores.novel_id`, `decisions.novel_id`.
- **Quadratic work per run.** For each candidate the run loads every novel and makes one
  stage query per novel. The Candidates page does the same and has no paging. Fine at 80 rows,
  slow at a few thousand. `runner.py:199-201`, `web/app.py:86-96`
- **Config validation gaps.** Unknown top-level keys are accepted silently (a typo such as
  `filter:` gives defaults). Not checked: `review.weights` keys against the six criteria,
  `review.sample` keys, model names, `use_batches`, site `adapter` names, an empty
  `library_dir`, `min_rating_by_genre`. `config.py:135-256`
- **CLI errors.** A bad config or a missing API key ends in a traceback. `run` exits 0 even
  when every step failed, so Task Scheduler cannot show a failure. `cli.py:104-112`, `cli.py:178`
- **No logging.** There is no log file for scheduled runs; the only record is the run summary
  in the database.
- **No cost record.** Token usage is not stored, and a run has no spending cap.
- **Dependencies.** `pydantic` is imported directly but not declared. Nothing is pinned and
  there is no lock file. `pyproject.toml:13`

## 4. Tests and code quality

- 111 tests pass in 11 seconds and ruff is clean. There is no type checker, no coverage
  measurement and no CI workflow.
- Every test uses fakes for discovery, sampling, download and the run starter. That is why
  findings 1 and 3 to 6 pass the suite. One test per real wiring function
  (`default_run_starter`, the store-then-reload path of a candidate, discovery with several
  genres and a limit) would have caught them.
- Duplicated code: `_FIELDS` and the store function exist in both `runner.py:24,75` and
  `adding.py:9-15`; `cli.py:15` re-aliases them.
- `screens.py`, `screens6.py` and `screens7.py` are named after build phases. Names by feature
  (`runs.py`, `library_screens.py`, `config_screens.py`) would be easier to navigate.
- Stale docstrings: `pipeline.py:2` and `ai_review.py:3-4` describe work as still to come.

## 5. Suggestions, in order

1. **Make runs unblockable and honest** (findings 2, 3, 7, 9): check the PID in the lock and
   remove a dead one, mark an interrupted run as `failed` on start-up, pass `sites` through,
   guard the detail actions by state, stop the run on an authentication or billing error.
2. **Make the filters real** (findings 4, 5, 11): add a schema version, then `last_update`,
   `has_mtl` and the original URL as columns; parse the update date in both adapters; use the
   `mtl` and `language` values from the sample.
3. **Fix discovery depth** (findings 1, 6): apply the limit per genre, skip URLs that already
   have a final state before fetching their page, keep paging until the quota is filled or a
   page cap is reached, and let a run pick up queued candidates.
4. **Close the cross-site gap**: the Origin check and trusted-host middleware above.
5. **Check the AI calls once against the live API** (finding 10): raise `max_tokens`, set the
   effort level explicitly, store `usage` with each score, and show the cost per run. Then
   either implement `use_batches` or remove the option; at Haiku 5.5 prices removing it is the
   simpler choice.
6. **Operations**: a log file for `run`, a non-zero exit code on failure, friendly config
   errors, stricter config validation.
7. **Clean-up**: resume in `review_novel` (skip stages that already passed), one store
   function, feature-based names for the screen modules, indexes, paging on the Candidates page.

### Feature ideas

- Use your accept and discard decisions as examples in the review prompt, so the AI learns your
  taste rather than only a threshold.
- Compute each site's mean rating from the database and pass it as `site_means`.
- Re-check shelved ongoing novels and fetch new chapters.
- A `run --dry-run` that shows what would be reviewed and the estimated cost.
- A notification when a scheduled run finishes (inbox count, errors).
