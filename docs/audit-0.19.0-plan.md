# Audit 0.19.0: verification and implementation plan

Checked on 2026-12-20 against the code at version 0.20.0 (commit `a566c55`). The audit
(`docs/audit-0.19.0.md`) was written one commit before the Russian sources and 0.20.0 landed, so
line numbers below are the current ones.

## 1. Verification results

Baseline today:

- `ruff check .`: **2 errors** (the audit saw 1). `library.py:69` (I001) is still there, and 0.20.0
  added `tests/test_read.py:96` (RUF059, unused variable). CI is red.
- `pytest -q`: **378 passed** with all outbound network blocked (loopback allowed). The leaking test
  is fixed.
- Python 3.10 was not run here (only 3.15 is installed); finding 1 is confirmed by reading the code.

### Numbered findings

| # | Finding | Verdict | Notes |
| --- | --- | --- | --- |
| 1 | `datetime.UTC` breaks Python 3.10 | Confirmed | `progress.py:14`, `:127` |
| 2 | `/manual` book links are relative 404s | Confirmed | All 859 stored urls have no scheme; 33 books are on the manual list now |
| 3 | `most-popular` fallback fails on novelcool, readnovelfull | Confirmed | `discovery/__init__.py:89`. novelfull and freewebnovel handle it |
| 4 | Imported Russian books count as English | Confirmed | No `site=local` rows in the database yet, so nothing to repair. `web/app.py:175` (new in 0.20.0) has the same flaw |
| 5 | `red_flags` asked for, never used | Confirmed | The comment at `config.yaml:142` promises a rejection that does not exist |
| 6 | Rejection chat and My rules know English categories only | Confirmed | `web/rejection_screens.py` loads `config.yaml` everywhere |
| 7 | Test leaks live HTTP | **Fixed in 0.20.0** | The test now patches `samlib.fetch_epub`. Nothing stops the next such test |
| 8 | `--site` does not limit stored candidates and approved books | Confirmed | `runner.py:584-589`, `:604-607`; no language check on stored candidates either |
| 9 | Re-review keeps old stage rows | Confirmed | `web/app.py:194`, `pipeline.py:44`, `runner.py:471` |
| 10 | Borderline model runs on books that fail anyway | Partly | Only when `unsure_exclusions` is set. With `accept_at == reject_at` this is the only escalation path today, so it still costs money |
| 11 | `collect_batch` names the current model, not the one that ran | Confirmed | `ai_review.py:327` |
| 12 | Zero weights crash; bad `max_queued_chapters_per_site` raises `TypeError` | Confirmed, rare | The division by zero needs all six weights set to 0 |
| 13 | Desktop: no Russian config, version drift, old seed config, error page URL | Mostly confirmed | Version is now four minors behind (0.16.0 vs 0.20.0). The `error.html` problem cannot happen today: both callers run while the window is still on the splash page |
| 14 | Dashboard snapshot has no upper time bound | Partly | Only the latest run per language is ever shown, so what leaks in is later hand actions (undo discard, download now, dismiss), not books of newer runs |
| 15 | Aborted runs leave `.tmp-<id>` folders | Confirmed | `runner.py:673-677` |

### Low severity

| Finding | Verdict |
| --- | --- |
| Ruff I001 | Confirmed, plus one new error |
| `download_now` records a lock refusal as a download error | Confirmed (`runner.py:250-261`) |
| `rename_shelf` path comparison | Mostly wrong. Windows paths compare without regard to case or slash style (checked). A gap remains only for a relative `library_dir` |
| samlib misses Latin names, scans twice | **Fixed in 0.20.0** |
| Candidates count and Russian categories | Confirmed (`web/app.py:149`, `:153`) |
| `POST /add` ignores `config.ru.yaml` | Confirmed |
| Inbox shelf list mixes languages; batch bar drops discarded-only batches | Confirmed (0.20.0 only added a language label) |
| `review --category` not validated | Confirmed |
| `discover` edits `config.yaml` unasked; Cyrillic labels dropped | Confirmed (`cli.py:73`, `config.py:341`) |
| `calibrate` uses English text checks and stores into the main database | Confirmed |
| Stage 4 fetches the sample again on retry | Confirmed, cheap (lncrawl caches chapters) |
| Stale "Opus" wording | Confirmed; the default in `config.py:62` is still `claude-opus-5-5` |

### Security

| Finding | Verdict |
| --- | --- |
| Unchecked `href` on `/manual` | Confirmed. Same fix as finding 2 |
| `os.startfile` on an unchecked path; `delete_discarded` not confined to the library | Confirmed |
| `/dashboard/events?poll_seconds=0` | Confirmed, overstated. It spins only while a run is going and yields on every pass, so it is heavy load, not a full freeze. Any web page can trigger it, because the cross-site guard covers only non-GET requests |
| No password on a non-loopback host | Confirmed (a warning is printed, nothing more) |
| Unbounded ZIP reads | Confirmed (`library.py:323-325`, `:477`) |
| samlib over plain HTTP | Confirmed. Whether the site answers on HTTPS was not tested |
| Tauri CSP off | Confirmed |
| `?msg=` banner text from the URL | Confirmed, harmless |

### Architecture and operations

- Database figures are exact: 11.77 MB, 426 sample rows, 6.37 MB of sample text.
- Confirmed by reading: 6 hour download timeout, no rate limit in discovery, per-candidate reload of
  all novels for the duplicate check, two full table reads per candidates page, no coverage, type
  check or `cargo test` in CI, `reports/` untracked. (`d.db` is already ignored by `*.db`.)
- The log has 38 "page has no title" lines, all from novelcool.
- Not reproduced, plausible: log rotation clash between two processes on Windows; a first-use race
  in `langdetect` when two runs start together.

### Feature sections (4 and 5)

Not bugs, so not verified beyond their premises, which hold: no way to cancel a run, `pages` and
`limit` not exposed, text-check thresholds hardcoded, token use kept only as text. One idea is
already done: the free-only filter (`sites.<host>.free_only`, 0.20.0).

### What the audit does not cover

0.20.0 added about 3,400 lines after the audit: `russian_sources.py`, `fb2.py` and five discovery
adapters. Nobody has audited them. One thing seen in passing: `runner.py:222` branches on whether a
test has patched `samlib.fetch_epub`, which is test scaffolding inside production code.

## 2. Implementation plan

Model choice: Haiku 5.5 for mechanical edits that are fully spelled out; Sonnet 5.5 for well-defined
fixes with tests; Opus 5.5 where a change crosses modules, spends money, or touches threads or Rust;
Fable 5.2 for auditing and for reviewing the risky packages.

Packages run in this order. B, C, D and G touch the same web files, so they must not run at the
same time. I can run alongside anything: it only reads.

| Pkg | Work | Model | Effort | Version |
| --- | --- | --- | --- | --- |
| A | CI green: `timezone.utc` in `progress.py`, the two ruff errors, `reports/` in `.gitignore` | Haiku 5.5 | low | 0.20.1 (shared with B) |
| B | Small fixes, each with a test: 2, 3, 12, 14; `review --category` check; `discover --add` flag and Cyrillic slugs; lock refusal in `download_now`; candidates count; calibrate language; "Opus" wording | Sonnet 5.5 | medium | 0.20.1 |
| C | One rule for a book's language: 4, the language filter, the detail page shelves, the inbox shelf list and batch bar; then Russian categories in rejection chat, My rules, candidates and Add URL (6) | Opus 5.5 | high | patch |
| D | Review pipeline: 5, 9, 10, 11, reuse of stored samples in stage 4 | Opus 5.5 | medium | patch |
| E | Runner: 8, 15, URLs already tried in a run, a rate limit for discovery | Opus 5.5 | high | patch |
| F | Security: checks before `os.startfile` and in `delete_discarded`, clamp and thread for the event stream, ZIP size caps, non-loopback host needs a flag | Sonnet 5.5 | medium | minor (the flag changes behaviour) |
| G | Desktop: versions in step with a test that keeps them so, seed config brought up to date, `config.ru.yaml` seeded and editable on `/config`, CSP, absolute error page URL. Run `cargo test` and a desktop build | Opus 5.5 | medium | minor |
| H | Guard rails: a test fixture that blocks outbound network, a Windows CI job with `cargo test`, coverage report | Sonnet 5.5 | low | none |
| I | Audit the 0.20.0 additions (`russian_sources.py`, `fb2.py`, five adapters, the download path in the runner). Read-only, findings list | Fable 5.2 | high | none |
| J | Review the diffs of C, D and E before they are committed | Fable 5.2 | high | none |

Decisions inside the packages, with the choice I recommend:

- **D, `red_flags`:** store them with the stage 5 result and show them on the detail page; do not
  reject on them (filler and repetition are judgement calls, and the score already reflects them).
  Correct the comment in `config.yaml`.
- **C, books without a batch:** `import-library` puts each book in the "added by hand" batch of the
  config's language, and every screen asks `library.book_language`.
- **F, non-loopback:** refuse to start unless `--allow-remote` is given. A password can come later.

Left out on purpose: the `?msg=` banner, the `rename_shelf` comparison, a type checker in CI (it
would need its own clean-up pass first).

## 3. Features, if wanted

None is started without a go-ahead. All are MINOR bumps.

| Feature | Model | Effort |
| --- | --- | --- |
| Cancel a running job (a stop flag checked between candidates, downloads drained) | Opus 5.5 | high |
| Spend per run and a cost cap (`review.max_cost_usd`) | Opus 5.5 | medium |
| `run --pages`, `--limit`, `--dry-run`, and the same on the New run form | Sonnet 5.5 | medium |
| Attach an EPUB to a manual-list book in the web UI | Sonnet 5.5 | medium |
| Text-check thresholds in the config, relaxed length for the last chapter | Sonnet 5.5 | low |
| Sample retention (drop samples of long-rejected books) | Sonnet 5.5 | medium |
| Batch rename, archive and counts | Sonnet 5.5 | medium |

The ideas in section 5 of the audit (taste examples, chapter updater, OPDS, rule simulator, site
health, notifications, more sources, `doctor`) are not planned here.
