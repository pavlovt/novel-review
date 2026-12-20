# novel-review audit (2026-12-20, version 0.19.0)

**Scope:** Full read-only audit of `src/novel_review/` (all core, discovery, and web modules + 22 Jinja2 templates), `desktop/` (Tauri 2 Rust shell, PyInstaller spec, seed config, UI), `scripts/`, `.github/workflows/ci.yml`, `config.yaml`, `config.ru.yaml`, `tests/`, plus read-only inspection of the local `novel_review.db` (859 novels, 13 runs) and `novel_review.log`.

**Verification baseline (observed today):**
- **Ruff (`ruff check .`):** **1 failure** — `src/novel_review/library.py:69` (`I001` import comment spacing), which currently breaks CI.
- **Pytest (`pytest -q`):** **357 passed, 1 failed** — `tests/test_russian.py::test_an_english_run_does_not_stop_or_close_the_russian_one` failed offline because it leaks live network requests (details below).
- **Progress since the v0.8.0 audit (`docs/audit.md`):** Almost all v0.8.0 blockers (PID-checked locks, schema migrations + indexes, CSRF + `TrustedHostMiddleware`, discovery paging, Message Batches, token usage reporting, prompt-injection fencing, logging, state-guarded detail actions, feature-named web modules) have been cleanly implemented. The architecture remains remarkably readable and well-decoupled.

---

## 1. Bugs & Regressions

### High Severity

1. **Python 3.10 compatibility is broken (CI matrix failure)**
   - **Where:** `src/novel_review/progress.py:14` & `src/novel_review/progress.py:127` vs `pyproject.toml:12` & `.github/workflows/ci.yml:11`
   - **Details:** `progress.py` imports `from datetime import UTC, datetime`, which was introduced in Python 3.11. `pyproject.toml` declares `requires-python = ">=3.10"` and GitHub Actions tests `python: ["3.10", "3.13"]`. Importing `progress` (or `novel_review.web`) crashes with `ImportError` on Python 3.10. Use `timezone.utc` as in `state.py` and `filters.py`.

2. **Every book link on `/manual` is a broken 404 relative URL**
   - **Where:** `src/novel_review/web/run_screens.py:314-321`, `src/novel_review/web/templates/manual.html:14`
   - **Details:** `novels.url` is stored scheme-less (`author.today/work/14466`, verified in `novel_review.db`), while `manual.html` renders `<a href="{{ b.url }}">`. Clicking any book navigates to `http://127.0.0.1:8000/author.today/work/14466` (404) instead of `https://author.today/work/14466`. `test_manual_list_page_and_dismiss` missed this because it inserted a full `https://` URL directly into `State.add_novel`. Use `dedup.fetch_url(n)` and verify an `http(s)` scheme.

3. **Keyword-only categories (`genres: []`, e.g. `apocalypse`) break on `novelcool` and `readnovelfull`**
   - **Where:** `src/novel_review/discovery/__init__.py:61`, `src/novel_review/discovery/novelcool.py:14-32`, `src/novel_review/discovery/readnovelfull.py:14-20`
   - **Details:** When a category has `genres: []`, `discover()` falls back to `["most-popular"]`.
     - `novelcool.listing_url` only accepts `SORTS = ("popular", ...)` and raises `ValueError("novelcool has no genre page 'most-popular'")`, so `novelcool` yields zero candidates for `apocalypse`.
     - `readnovelfull.listing_url` checks `SORTS = ("most-popular-novel", ...)`, so `"most-popular"` falls through to the nonexistent `/genres/most-popular?page=1` URL instead of `/novel-list/most-popular-novel?page=1`.

4. **Russian books imported via `import-library` are misclassified as English (`en`)**
   - **Where:** `src/novel_review/library.py:64-70`, `src/novel_review/library.py:338-367`, `src/novel_review/web/run_screens.py:168-179`
   - **Details:** `import_library` inserts novels with `url=file:///...`, `site="local"`, and `batch_id=NULL`, even when invoked with `--config config.ru.yaml` (the exact workflow recommended on `/manual`). Later, `book_language()` falls back to `novel_language()`, which returns `"en"` for `"local"`. Accepting an imported Russian EPUB onto a Russian shelf fails with a language mismatch, and discarding/marking it read moves it into `en/_discarded` or `en/_read`. Also, `only_lang()` in the web UI ignores `batch_id` and only checks `novel_language()`, mis-filtering imported Russian books under `All`/`English`.

5. **`red_flags` is paid for on every review, documented as rejecting, yet completely discarded**
   - **Where:** `config.yaml:142`, `src/novel_review/ai_review.py:104-108`, `src/novel_review/ai_review.py:250-256`, `src/novel_review/pipeline.py:73-80`
   - **Details:** `REVIEW_SYSTEM` instructs Claude to populate `red_flags` ("plagiarism, filler, abandoned story, ads, repetition"), and `config.yaml` comments state *"exclusions, red flags and stages 1-4 can still reject"*. However, `Reviewer.decide()` never checks `r.red_flags`, `ReviewResult.criteria()` omits it, and neither `scores` nor `stage_results` stores it.

6. **Rejection chat & My Rules cannot target Russian categories**
   - **Where:** `src/novel_review/web/rejection_screens.py:47-51`, `:103-105`, `:156`, `:181`, `:216`
   - **Details:** All routes load only `config.yaml` (English). Rejecting a Russian book fails to match its category, sends only English categories to Claude, and refuses any Russian category scope (`fantasy-ru`, `litrpg-ru`, etc.) when saving or editing a rule.

7. **Offline unit test leaks live HTTP traffic to `author.today` and `samlib.ru`**
   - **Where:** `tests/test_russian.py:329-342`
   - **Details:** `test_an_english_run_does_not_stop_or_close_the_russian_one` does not monkeypatch `runner.samlib.fetch_epub`. Running `pytest` hits live endpoints on every test run, and fails when offline/firewalled (`{'fantasy-ru': (0, 1)}` instead of `(1, 1)`).

### Medium Severity

8. **`--site` / New-run site filter does not restrict stored `candidate` or `approved` novels**
   - **Where:** `src/novel_review/runner.py:576-581`, `src/novel_review/runner.py:595-600`
   - **Details:** `only` (`sites` filter) is applied only inside the discovery loop (line 602). Stored `approved` and `candidate` rows from *other* sites are still downloaded/reviewed on page 1. Stored candidates are also not filtered by `novel_language(r, [cfg]) == cfg.language`, allowing cross-language bleed if a keyword overlaps.

9. **Re-review does not clear prior stage rows (`stage2_ai`, `manual`, `error`)**
   - **Where:** `src/novel_review/web/app.py:24-25`, `src/novel_review/web/app.py:185`, `src/novel_review/pipeline.py:43-44`, `src/novel_review/runner.py:463`
   - **Details:** Clicking **Re-review** sets `state='candidate'` without clearing `stage_results`. Because `pipeline.py:44` skips `stage2_ai` if a prior `"pass"` exists, newly added synopsis exclusion rules are bypassed. Similarly, stale `manual` or `error` stage rows persist permanently (blocking downloads even if a book is re-approved, or displaying outdated error badges).

10. **Borderline model escalation triggers even on already-rejected low-scoring books**
    - **Where:** `src/novel_review/ai_review.py:271-276`
    - **Details:** `if rv.reject_at <= total < rv.accept_at or r.unsure_exclusions:` escalates to `borderline_model` even when `total < rv.reject_at` (e.g., score 2.0) or when another clear exclusion was already hit, wasting Sonnet/Opus calls on books that fail regardless.

11. **`collect_batch` attributes results to the *current* config's `borderline_model`, not the model that actually ran**
    - **Where:** `src/novel_review/ai_review.py:327`, `:344`, `:354`
    - **Details:** Switching `borderline_model` (e.g. from Opus to Sonnet in v0.18.0) while a batch is in flight causes `collect_batch` to record the new model name instead of `msg.model` from the API response.

12. **Zero-weight config crashes `weighted_score` with `ZeroDivisionError`**
    - **Where:** `src/novel_review/config.py:219`, `src/novel_review/ai_review.py:128-131`
    - **Details:** `config.py` permits weight `0` for every criterion without checking `sum(weights) > 0`. Also, `src/novel_review/config.py:272` does `if download.max_queued_chapters_per_site < 0:` without type-checking first, raising `TypeError` instead of `ConfigError` on strings/`null`.

13. **Desktop app cannot run Russian workflows out of the box & has version/config drift**
    - **Where:** `desktop/src-tauri/src/lib.rs:488-503`, `desktop/src-tauri/tauri.conf.json:4`, `desktop/src-tauri/Cargo.toml:3`, `desktop/default-config.yaml:6-11`
    - **Details:**
      - `config.ru.yaml` is neither bundled nor seeded by Tauri, and `/config` only edits `config.yaml`, so desktop users cannot configure or start Russian runs without manually editing `%APPDATA%\novel-review`.
      - Desktop version is stuck at `0.16.0` (Python package is `0.19.0`).
      - `desktop/default-config.yaml` omits `apocalypse`, `exclude`, `review.weights`, and uses lowercase `[fantasy]` / `[sci-fi]`.
      - `desktop/src-tauri/src/lib.rs:410` resolves `error.html` relative to `win.url()` — if the window has already navigated to `http://127.0.0.1:<port>/`, `base.join("error.html")` points to a 404 on the Python server instead of `http://tauri.localhost/error.html`.

14. **Dashboard "Right now" snapshot leaks newer runs' books into older finished runs**
    - **Where:** `src/novel_review/progress.py:79-81`
    - **Details:** `WHERE state = 'approved' OR (updated >= ? AND state IN ('downloaded','inbox','rejected'))` has no `AND updated <= run['finished']` upper bound when viewing a finished run, mixing books from later runs or later manual actions into that run's summary.

15. **Interrupted runs leak `.tmp-<nid>` download directories**
    - **Where:** `src/novel_review/runner.py:433`, `src/novel_review/runner.py:484`, `src/novel_review/runner.py:663-667`
    - **Details:** `tmp` directories are cleaned up only in `finish_download()`, not in the `except BaseException:` abort handler, leaving orphaned `.tmp-*` folders inside `<lang>/_inbox/`.

### Low Severity

- **Ruff lint failure in CI:** `src/novel_review/library.py:69` has 3 spaces before `# runner imports this module` (`I001`).
- **`download_now` marks a novel with an `error` stage when blocked by a lock:** `src/novel_review/runner.py:249-256` catches `RunLocked` in the same `except Exception` block as download failures; clicking "Download now" while a run is active records a bogus error on the novel.
- **`rename_shelf` path comparison on Windows is fragile:** `src/novel_review/library.py:291` checks `Path(fp).parent == old` without `.resolve()`, which can silently skip updating `file_path` if path casing or slash styles differ (`D:/Books` vs `d:\Books`).
- **`samlib.find_authors` misses Latin pseudonyms and double-checks single-word names:** `src/novel_review/samlib.py:101-110` only maps Cyrillic letters (`_LETTERS`), so Latin-named authors on `author.today` always fail; line 138 (`words[-1:] + words[:1]`) scans the same index twice for single-word names.
- **`Candidates` pagination count mismatch & missing Russian categories:** `src/novel_review/web/app.py:117-149` sets `"total": len(novels)` before stage/verdict filtering (instead of `len(shown)`) and only populates categories from `config.yaml`.
- **`POST /add` ignores `config.ru.yaml` adapters:** `src/novel_review/web/config_screens.py:74-76` loads only `config.yaml`, so adding an `author.today` URL falls back to slow `lncrawl info` instead of `discovery.authortoday`.
- **Inbox shelf dropdown mixes languages & batch bar omits discarded-only batches:** `src/novel_review/web/run_screens.py:347-358` & `src/novel_review/web/templates/inbox.html:10` show all shelves (both `en` and `ru`) on every card; selecting a mismatched shelf triggers an error on submit. Also, batches whose inbox items were all discarded vanish from the batch bar.
- **`cmd_review` does not validate `--category`:** `src/novel_review/cli.py:167-178` crashes with a raw `KeyError` on an unknown category name.
- **`cmd_discover` silently mutates `config.yaml`:** `src/novel_review/cli.py:73` auto-appends uncovered genres to `config.yaml` without a `--add` flag (unlike `cmd_labels`), and `src/novel_review/config.py:335` strips non-ASCII characters so Cyrillic genres are silently dropped.
- **`calibrate.py` ignores `cfg.language`:** `src/novel_review/calibrate.py:75` passes `hcfg` as `None` (English heuristics) even when calibrating a Russian config, and still pollutes the main production DB with calibration candidates.
- **Stage 4 does not resume from cached `samples`:** `src/novel_review/pipeline.py:55-66` re-crawls chapters via `lncrawl` on retry after a transient `stage5` `AIError`, even though the sample chapters are already saved in the `samples` table.
- **Stale "Opus" copy across code/UI:** `src/novel_review/config.py:59`, `src/novel_review/runner.py:59`, `src/novel_review/ai_review.py:273`, and `src/novel_review/cli.py:229` still say "Opus" even though `borderline_model` is now `claude-sonnet-5-5`.

---

## 2. Security Issues

Overall security posture is **good for a local desktop/CLI tool** (parameterized SQL throughout, Jinja2 autoescaping, `yaml.safe_load`, shell-free subprocesses, CSRF `Origin`/`Sec-Fetch-Site` middleware, `TrustedHostMiddleware` on loopback, Tauri `withGlobalTauri: false` + empty capabilities + strict `nav_decision`). The remaining gaps:

| Severity | Issue | Where | Mitigation |
| --- | --- | --- | --- |
| **Medium** | **Unsafe `href` rendering on `/manual` (and potential `javascript:` URL injection):** `<a href="{{ b.url }}">` outputs DB URLs directly into `href` without scheme validation. If a scraped listing or `add` ever injects a non-`http(s)` URI, clicking it executes in the WebView/browser context. | `src/novel_review/web/templates/manual.html:14` | Build URL via `fetch_url(n)` and enforce `urlsplit(u).scheme in ("http", "https")` before rendering as a link. |
| **Medium** | **`os.startfile(novel["file_path"])` without path/extension validation:** Clicking **Open** executes the Windows default handler for whatever `file_path` is in SQLite. If `file_path` were ever corrupted or poisoned to a `.exe`/`.bat`/`.lnk`/`http://`, `os.startfile` would launch it. | `src/novel_review/web/run_screens.py:69-73`, `:389-393` | Verify `Path(fp).suffix.lower() == ".epub"` and `Path(fp).resolve().is_relative_to(library_root.resolve())` before `startfile`. Apply the same root-containment check to `delete_discarded` (`src/novel_review/library.py:247-249`). |
| **Medium** | **Unbounded SSE polling DoS + event-loop blocking:** `/dashboard/events?poll_seconds=0` allows any caller (or a crafted link/tab) to spin an infinite zero-delay loop executing synchronous SQLite queries directly inside an `async def` generator, freezing the entire FastAPI server. | `src/novel_review/web/run_screens.py:224-243` | Clamp `poll_seconds = max(1.0, min(poll_seconds, 60.0))` and offload `dashboard_ctx()` with `asyncio.to_thread`. |
| **Medium** | **No authentication when exposed beyond loopback (`--host 0.0.0.0`):** Only prints a console warning while exposing full config overwrite (`library_dir`, `lncrawl_index`), file deletion, `os.startfile`, arbitrary URL fetching, and paid Anthropic API runs. | `src/novel_review/cli.py:140-145` | Require an explicit `--allow-remote` flag + optional bearer/session token or HTTP Basic Auth when binding non-loopback. |
| **Low** | **Unbounded ZIP member reads (EPUB zip-bomb risk):** `read_epub_meta()` and `cover_image()` call `z.read(name)` directly without checking `z.getinfo(name).file_size`. A crafted EPUB from a scraped site could exhaust memory when viewing `/inbox` or importing. | `src/novel_review/library.py:323-325`, `:477` | Enforce sane size caps (e.g., 1 MB for XML/OPF, 15 MB for cover images) before reading from `ZipFile`. |
| **Low** | **Plaintext HTTP downloads from `samlib.ru`:** `BASE = "http://samlib.ru"` fetches HTML and up to 200 MB EPUBs over unencrypted HTTP (vulnerable to MITM tampering). | `src/novel_review/samlib.py:26` | Prefer HTTPS if supported (or document the plaintext trade-off explicitly). |
| **Low** | **Tauri CSP is disabled (`"csp": null`)**: Even though `withGlobalTauri: false` and `permissions: []` limit blast radius, disabling CSP removes defense-in-depth in WebView2. | `desktop/src-tauri/tauri.conf.json:13` | Set a strict CSP (`default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'`). |
| **Low** | **Reflected banner spoofing via `?msg=` / `?err=`:** Auto-escaped (no XSS), but external links can display arbitrary red/green status banners on any UI page. | `src/novel_review/web/run_screens.py:164-166` | Acceptable for a personal tool, or replace with signed/in-memory flash cookies. |

---

## 3. Architecture, Performance & Operational Improvements

1. **Database growth & `samples` retention (`novel_review.db` already 11.8 MB at 859 novels)**
   - **Observed:** `samples` holds 426 chapters totaling **6.37 MB** (over half the DB). At 10,000 novels, the DB will exceed 100 MB, slowing backups and queries.
   - **Suggestion:** Add a retention/pruning policy (e.g., compress stored chapter text with `zlib`, or prune samples of books rejected >30 days ago / already read & discarded via a `novel-review vacuum` or automatic cleanup).

2. **`lncrawl` cache disk bloat & 6-hour download timeout**
   - `src/novel_review/engine.py:230-252` copies finished EPUBs out of `lncrawl`'s cache while leaving `lncrawl`'s own output/chapter cache on disk indefinitely. Add optional post-copy cleanup of `lncrawl`'s artifact or a cache-size warning, and lower the default 6-hour timeout (or add a stall/no-progress detector using `progress.chapter_progress`).

3. **`novelcool.com` silent failures & repeated re-fetches in production logs**
   - **Observed in `novel_review.log`:** Dozens of `novelcool.com` pages logged `page has no title, ignored` (likely rate limiting / anti-bot challenge or alternate markup), and the same URL (`Nine-Star-Hegemon-Body-Arts.html`) was fetched repeatedly within 2 minutes.
   - **Suggestion:** Track URLs already attempted/failed within a run (in-memory `seen_urls` set passed to `skip`) so failed or multi-genre-overlapping URLs aren't fetched multiple times in one run, and add exponential backoff / per-site rate limit support to `discovery.make_scraper` (currently `Site.rate_limit` is only passed to `lncrawl download`, never to discovery!).

4. **Windows multi-process log rotation hazard**
   - `src/novel_review/cli.py:34`: `RotatingFileHandler` fails with `PermissionError` on Windows when `novel-review serve` (Desktop app) and scheduled `novel-review run` rotate `novel_review.log` simultaneously. Use separate log files (`server.log` vs `run.log`) or a Windows-safe handler.

5. **Thread-safety of `langdetect` during parallel EN + RU runs**
   - `src/novel_review/heuristics.py:9-11`, `:197`: `langdetect` uses module-global mutable state (`DetectorFactory`). Running English and Russian runs concurrently inside two threads of `novel-review serve` calls `detect()` simultaneously. Guard `detect()` with a `threading.Lock()`.

6. **Quadratic / N+1 queries on `/` and `/inbox` and `runner.consider`**
   - `src/novel_review/web/app.py:121-143` fetches `st.all_novels()` twice and loads *every* `stage_results` row in the DB on every page request.
   - `src/novel_review/runner.py:521-522` loads all `known_for_dedup` rows and `decided_pairs()` from SQLite on *every single candidate* in the loop, doing O(N²) fuzzy comparisons. Preloading and incrementally appending in memory + indexing normalized titles/prefixes will make large libraries 10–50× faster.

7. **Cross-platform / CI & Test Quality Improvements**
   - Fix `tests/test_russian.py:329` to mock `samlib.fetch_epub` (or add a pytest autouse fixture blocking outbound sockets so no test can ever accidentally hit the network).
   - Add `pytest-cov` and a static type checker (`mypy` or `pyright`) to CI (`.github/workflows/ci.yml`).
   - Add a `cargo test` job (Windows runner) to CI for `desktop/src-tauri/src/lib.rs` so the Rust shell is tested automatically.
   - Add `reports/` to `.gitignore` (currently untracked in `git status`) and remove leftover scratch DB `d.db` if unneeded.

---

## 4. Missing Features (Gaps in Existing Workflows)

1. **In-UI `config.ru.yaml` editor & first-run seeding:** Users can start Russian runs from `/run`, yet cannot view, edit, or initialize `config.ru.yaml` from `/config` or the Desktop app. Add a tab switcher (`English config.yaml` / `Russian config.ru.yaml`) on `/config` and seed `config.ru.yaml` in the Tauri shell.
2. **Stop / Cancel a running job cleanly:** Neither the web UI nor the CLI has a **Cancel run** button. Right now, stopping a run requires killing the process or closing the entire desktop app. A cooperative `threading.Event` / cancel file checked between candidates + graceful drain of in-flight downloads would solve this cleanly.
3. **Configurable `heuristics` thresholds & latest-chapter exemption:** `src/novel_review/heuristics.py:146-156` hardcodes `min_chars=1500` and `max_junk_hits=2`. Exposing them in `config.yaml` (and relaxing `min_chars` for the `last` chapter, which is frequently an author's announcement/epilogue) prevents false rejections of good novels.
4. **Spend tracking & per-run cost budget cap:** Token totals are only serialized as a text string in `runs.summary` (`src/novel_review/runner.py:672`). Storing structured token counts + estimated USD cost per run/month in SQLite and supporting `review.max_cost_usd` would prevent surprise API bills on large quotas.
5. **CLI `run --pages` / `--limit` / `--dry-run`:** `pages=5, limit=30` in `runner.run` are not exposed on the CLI or `/run` form, and there is no `--dry-run` mode to preview how many candidates would be screened and estimate API cost before spending money.
6. **Batch management & completion tracking:** Batches can be created and filtered, but cannot be renamed, archived/marked completed, or shown with progress counts (e.g., *"Batch `2026-12-20 fantasy 60`: 12 in inbox, 4 shelved, 3 read, 1 discarded"*).
7. **Manual-list import directly in the web UI:** `/manual` currently tells the user to drop files in a folder and run CLI `novel-review import-library DIR`. Adding an EPUB upload / "Attach EPUB file" action directly on each `/manual` row (which moves the file into the right language/batch inbox and clears the manual stage) would complete the desktop experience without needing a terminal.

---

## 5. High-Value Feature Ideas for `novel-review`

1. **Taste-learning few-shot examples from your real decisions:** You already store `decisions` (`accept`/`read` vs `discard`/`reject`) plus `rejections` (`tags`, `note`) and `samples`. Including 3–5 compact examples of novels you loved vs. discarded in the stage-5 prompt (or periodically generating a "reader taste profile" summary) would align the AI far better than a single numeric threshold.
2. **Ongoing novel tracker / chapter updater:** Many shelved books have `status = "ongoing"`. A scheduled `novel-review update-shelved` command (or UI button) could re-check shelved ongoing novels, report how many new chapters are available, and re-download updated EPUBs (optionally moving them back to a "New chapters" inbox).
3. **Reader / Kindle / Kobo / Calibre export integration:**
   - One-click **Send to Calibre** (via `calibredb add`) or **Copy batch to USB e-reader / Send-to-Kindle** directly from a batch or shelf.
   - Built-in **OPDS feed** (`/opds`) on the FastAPI server so mobile e-reader apps (KOReader, Moon+ Reader, PocketBook) on the same LAN can browse and pull books directly from shelves/inbox (paired with optional Basic Auth).
4. **In-app sample & EPUB quick-preview reader:** `/novel/{id}` already renders sample chapters in `<details><pre>`. Adding clean typography/reading mode and a lightweight Table of Contents + first-chapter preview for inbox EPUBs lets you decide Accept/Reject right inside the app without launching an external reader for every book.
5. **Rule impact simulator ("Test rule against past books"):** Since `samples` and synopses are already stored for previously accepted and rejected books, adding a **"Test this rule"** button on `/rules` (or during rejection chat) to run a proposed rule against 10–20 past accepted books would catch overly broad rules *before* they silently reject good books in future runs.
6. **Site health & failure dashboard:** Given real-world flakiness (like the `novelcool.com` empty-title failures seen in `novel_review.log` and `libread` truncation), track per-site success rates, HTTP errors, average download speed (chapters/sec), and average AI score per site. Surface unhealthy sites on the Dashboard so you can disable or re-prioritize them early.
7. **Run completion notifications (Windows Toast / Webhook):** For unattended scheduled runs or multi-hour background runs, send a Windows desktop notification (or optional Telegram/Discord webhook) summarizing *"Run #14 finished: 12 books added to inbox, 3 on manual list, $0.42 spent"*.
8. **More discovery & free Russian/English adapters:**
   - **Royal Road** (huge English web-novel catalog with clean ratings, tags, follower counts, and high prose quality compared to aggregator sites) and **ScribbleHub**.
   - Additional free Russian sources alongside `samlib.ru` (e.g. **author.today free-only filter** `?cost=free`). In fact, adding an optional **free-only filter on `author.today`** (`cost=free`) would drastically reduce the number of books landing on the manual list!
9. **Backup / Export & Library Integrity Check (`novel-review doctor`):** A single diagnostic command / UI screen that checks: `lncrawl` version & PATH, `ANTHROPIC_API_KEY` / `OPENROUTER_API_KEY` validity, missing EPUBs whose DB `file_path` no longer exists on disk, orphaned EPUBs on disk not in the DB, orphaned `.tmp-*` folders, and stuck `pending_reviews` batches.

---

### Recommended Priority Order

1. **Immediate fixes (CI & data correctness):** Fix `datetime.UTC` in `progress.py`, Ruff spacing in `library.py:69`, mock `samlib.fetch_epub` in `tests/test_russian.py:329`, fix broken `/manual` links (`fetch_url` + scheme check), and fix `import_library` language/batch assignment.
2. **Core pipeline accuracy:** Fix `novelcool`/`readnovelfull` `"most-popular"` fallback, wire or remove `red_flags`, respect `sites` filter on stored candidates/approved books, clear stale stage rows on Re-review, and guard `weighted_score` / `max_queued_chapters_per_site` validation.
3. **Security hardening:** Validate `.epub` + `library_dir` containment in `open_file`/`delete_discarded`, clamp `poll_seconds` & offload SSE DB reads to a thread, add ZIP member size caps, and set Tauri CSP.
4. **Russian & Desktop parity:** Add `config.ru.yaml` seeding + `/config` editor, allow Russian category scopes in Rejection Chat & My Rules, and sync Desktop version (`0.19.0`) & `default-config.yaml`.
