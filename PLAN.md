# Novel downloader & reviewer — plan

Goal: a Python tool that runs unattended, finds novels on chosen sites that match chosen
categories, rejects unwanted ones, judges quality **before** downloading, and downloads only
the ones that pass, as EPUB.

Researched 2026-12-16 against lightnovel-crawler 4.14.0 (`dev` branch), lncrawl-scraper 1.9.0,
WebToEpub (`ExperimentalTabMode` branch), novelfull.com and freewebnovel.com.

> This is the original design, and parts of it are older than the code. Where they differ, the code,
> `config.yaml` and the pages at https://pavlovt.github.io/novel-review/ are right. Known differences:
> the borderline model is `claude-sonnet-5-5` in the shipped configs (the code default, when the key
> is missing, is still `claude-opus-5-5`), and the stage 4 thresholds are in code, not in config.

## Decisions made

| Topic | Decision |
|---|---|
| Licence | MIT for this project (see §1.3 for what that rules out) |
| First discovery sites | novelfull.com and freewebnovel.com |
| Download support | every site lncrawl supports (446 sources, 361 English) |
| Exclusions | both: tag/author/keyword lists **and** plain-English rules checked by AI |
| AI | Haiku 5.5 reviews everything; Opus 5.5 re-reviews only borderline cases |
| Output | EPUB |
| UI | FastAPI + Jinja2 + HTMX + Pico.css, started in phase 4 (see §5) |
| How many | you set a number of books per category for each run; the run stops when it has that many (§3a) |
| Final say | every downloaded book waits in a review inbox; you accept it onto a local shelf you created, or discard it (§3a) |
| Duplicates | a book is never downloaded twice: across sites, across runs, and including ones you discarded (§3b) |

---

## 1. What to reuse

### 1.1 lightnovel-crawler (lncrawl): the download engine, run as a separate program

- On PyPI: `pip install lightnovel-crawler` (Python ≥ 3.9, GPL-3.0-or-later). The site sources
  ship in the wheel **and** are synced at runtime from the repo's `sources/_index.json`, so new or
  fixed sites arrive without us touching anything.
- `sources/_index.json` lists every source with `base_urls`, `language`, `can_search`, `has_mtl`,
  `request_rate_limit`, `is_disabled`. We read this file (data, not code) to know which URLs we
  can download, which sources can search (87 of 446), and which are flagged machine-translated.
- Metadata it returns per novel: `title, author, synopsis, tags, language, is_mtl, cover_url,
  volumes, chapters`. No rating or vote count (the discovery adapters supply those, §2).
- CLI options we use (from `lncrawl/commands/crawl/crawl.py`):
  - `lncrawl crawl URL --noin --first N --format json`: the first N chapters (sample);
  - `--last N`: the latest N chapters (sample from late in the story);
  - `--all --format epub --resume`: the full download;
  - `--rate-limit R`: requests per second for this run (per-site override).
  - `lncrawl search QUERY` (options `--source`, `--limit`, `--concurrency`, `--timeout`): search
    across the searchable sources.

### 1.2 Rate limiting: handled by lncrawl; nothing needed from WebToEpub's code

lncrawl's HTTP layer is the separate package **`lncrawl-scraper`** (Apache-2.0). It:
- paces each site, starting from the source's declared `request_rate_limit`;
- on **429 / Cloudflare 1015 / 503**, reads **`Retry-After`** (seconds or HTTP-date) and slows
  that site to at least that interval; without the header it backs off by a factor, then eases
  back after a run of successes;
- **remembers the learned pace per site across runs**;
- adds random gaps, homepage warm-up and referrers, and handles Cloudflare challenges.

WebToEpub never reads `Retry-After`. It retries on a fixed 15/30/60/120 s schedule, then asks
the user, and learns nothing. The one useful item is its per-site minimum delays (about 70
parsers set `minimumThrottle`, e.g. alphapolis 15 s, uaa 3 s, faloo 2 s), copied as **numbers**
into our `config.yaml` as `--rate-limit` overrides where lncrawl is faster.

We also use `lncrawl-scraper` directly for our own discovery requests (§2), so those get the same
pacing and `Retry-After` handling.

### 1.3 Licence: how the project stays MIT

| Component | Licence | How we use it | OK for MIT? |
|---|---|---|---|
| lightnovel-crawler | GPL-3.0+ | **only as a separate program** (subprocess), never `import lncrawl` | Yes |
| lncrawl-scraper | Apache-2.0 | imported as a library | Yes; keep its licence/NOTICE when distributing |
| anthropic SDK | MIT | imported | Yes |
| FastAPI, Jinja2, HTMX, Pico.css | MIT / BSD | imported / served | Yes |
| WebToEpub | GPL-3.0 | only a few delay numbers as config data | Yes |

Rules that follow from this:
- Never import `lncrawl` and never copy code from it. That includes its `templates/novelfull.py`
  and `templates/freewebnovel.py`: our discovery parsers must be written from the sites' HTML.
- Reading lncrawl's `_index.json` and running its CLI is fine.
- Users install lightnovel-crawler themselves (README: `pipx install lightnovel-crawler`); we
  don't bundle it.

---

## 2. Discovery: where candidates come from

There are three ways in, all feeding the same pipeline.

**a) Site adapters (rich metadata, best quality signals).** These are for the two chosen sites. Both
are built on page layouts shared by other sites (lncrawl's source files show 16 sites using the
novelfull layout, among them novelbin, allnovelfull and readnovelfull, and 6 using the
freewebnovel layout). Our adapters are therefore written per **layout**, and pointing them at a
sister site is a config line. Re-check each sister site before enabling it, because clones drift.

| | novelfull.com | freewebnovel.com |
|---|---|---|
| Genre listing | `/genre/<Name>?page=N` | `/genre/<Name>/N`, also `/genre/<Name>/completed` |
| Other listings | `/most-popular`, `/hot-novel`, `/completed-novel`, `/latest-release-novel` | `/sort/most-popular`, `/sort/completed-novel`, `/sort/latest-release[/english-novel]` |
| On listing item | title, URL, latest chapter number | title, URL, **rating**, genres, origin (Chinese/Korean/English) |
| On novel page | author, genres, status, **rating /10 + number of ratings**, synopsis | author, genres, status, **rating /5 + votes**, chapter count, synopsis |
| Genres | Fantasy, Sci-fi, Xianxia, Wuxia, Harem, System, Reincarnation, … (~44) | similar (~38) |

Neither site has an **apocalypse** genre. Categories are therefore defined as "site genres
**or** search keywords", and the AI synopsis check confirms the fit (§3).

**b) Search for any searchable lncrawl source.** `lncrawl search "<keyword>"` for each category
keyword (e.g. "apocalypse", "zombie", "doomsday") across the 87 searchable sources. It returns only
title and URL. The metadata then comes from `lncrawl crawl URL --first 1 --format json` (tags,
synopsis, chapter count, no rating). Sites reached this way have no rating signal, so they rely
more on the text checks and AI.

**c) Manual URL queue.** Paste any URL from any lncrawl-supported site (UI or `novel-review add
URL`). It skips discovery and goes through the same review stages. This is what "supports all
lncrawl sites" means in practice from day one.

---

## 3. Pipeline: a cheap-to-expensive funnel

Every decision, score and reason is stored in SQLite, so nothing is re-reviewed unless it changed
(e.g. many new chapters were added since a "too short" rejection).

```
discover ─► 1 metadata filter ─► 2 synopsis screen ─► 3 sample download ─► 4 text checks
  (a/b/c)     (free, instant)     (rules + Haiku)      (lncrawl --first/--last)  (free, local)
                                                                                    │
                  6 full EPUB download ◄── 5 AI review: Haiku → Opus if borderline ◄┘
```

### Stage 1: metadata filter (no AI)
- category: site genre in the category's genre list, **or** a keyword hit in title or synopsis;
- exclusions: blocked genres/tags (e.g. Harem, Smut, Yaoi), blocked authors, URLs, title regexes;
- minimum chapters; status (completed/ongoing); for ongoing novels, a recent update;
- **rating with vote count** as a Bayesian average, `(v·R + m·C)/(v + m)`, after rescaling both
  sites to 0–10. `C` is the site mean and `m` the vote prior (e.g. 50), so 5.0 from 1 vote
  (seen on freewebnovel) does not beat 8.8 from 184;
- source flagged `has_mtl` in lncrawl's index → reject if `reject_mtl`;
- duplicates: fuzzy title+author match (`rapidfuzz`), because the same novel sits on novelfull,
  novelbin, freewebnovel and others. Keep the copy from the preferred site in config.

### Stage 2: synopsis screen
- keyword/regex exclusions on title + synopsis (free);
- **Haiku 5.5** on the synopsis (~300 tokens): does it fit the category, and does it break any
  plain-English exclusion rule? Clear "no" → reject; otherwise continue.

### Stage 3: sample download
`--first 3` (the opening) and `--last 1` (a recent chapter, which shows whether the novel has
degraded or been dropped). For long novels, optionally one chapter from the middle, if lncrawl's
range options allow it. This needs checking in phase 0.

### Stage 4: text checks on the sample (local, free)
Reject on: empty, locked or very short chapters; wrong language; ads, watermarks or site junk; duplicate
or repeated paragraphs; machine-translation signs (untranslated CJK characters, a high rate of
unknown words, pronoun/gender flips). The thresholds are fixed in code (`HeuristicsConfig` in `heuristics.py`), not in config, and the
measured values are logged for tuning.

### Stage 5: AI quality review (Haiku first, Opus for borderline)
1. **Haiku 5.5** (`claude-haiku-5-5`) reviews the sample with the fixed rubric. The call returns
   structured JSON (`client.messages.parse()` / `output_config.format`):
   ```json
   {"category_fit": 0-10, "prose": 0-10, "grammar_translation": 0-10, "pacing": 0-10,
    "characters": 0-10, "originality": 0-10, "exclusions_hit": ["..."],
    "red_flags": ["..."], "reason": "one or two sentences"}
   ```
2. Code computes a weighted score. Above `accept_at` → download; below `reject_at` → reject;
   **in between, or any `exclusions_hit` Haiku is unsure about → Opus 5.5** (`claude-opus-5-5`)
   reviews the same sample with the same rubric, and its result decides.
3. Rubric and system prompt go first and are marked for **prompt caching**. Unattended runs go
   through the **Message Batches API** (half price). Opus calls use the server-side `fallbacks`
   option so a refusal falls back instead of failing.

Rough cost per reviewed novel (≈ 4 chapters ≈ 16 k input tokens, ≈ 2 k output):
Haiku ≈ $0.003 (batched ≈ $0.0015); Opus, for the borderline share only, ≈ $0.10 (batched ≈ $0.05).
Prices: Haiku 5.5 $0.10/$0.50, Opus 5.5 $4/$20 per million input/output tokens.

**Calibration set:** about 20 novels you know are good and 20 you know are bad. Run stages 4–5,
mark where you disagree (the UI's review screen, §5), and tune `accept_at`, `reject_at` and the
weights until it matches your taste. Re-run it whenever the prompt or model changes.

### Stage 6: full download
`lncrawl crawl URL --noin --all --format epub --resume [--rate-limit R]` into the **inbox**
folder (`library_dir/<language>/_inbox/<batch>/`, one batch per run); the path is stored in the DB. Later runs can check followed
ongoing novels for new chapters.

### 3a. Quotas, your review, and local shelves

**Quota per category.** A run is started with a target per category, e.g. fantasy 10,
apocalypse 5. You set it in the UI's *New run* form or on the CLI
(`novel-review run --want fantasy=10 --want apocalypse=5`); config holds the defaults used by
scheduled runs.
- The pipeline works candidate by candidate (best-rated first) and stops for a category when
  that many books **passed the AI and were downloaded** in this run. So you only pay for the
  reviews needed to fill the quota, not for every candidate on the site.
- If discovery runs out of candidates first, the run ends with "found 6 of 10" and the reason
  (e.g. most were rejected for rating).
- A book that matches two categories counts toward the first one in config order that still
  needs books.
- Your discards don't automatically trigger replacements. The run summary has a "top up"
  button that starts a new run for the missing number.

**Review inbox (your final say).** Every downloaded book lands in the inbox with its metadata,
the AI scores and reasons, and the sample chapters. For each book you can:
- **Accept onto a shelf**: the EPUB moves to `library_dir/<shelf name>/`;
- **Discard**: the EPUB moves to `library_dir/<language>/_discarded/` (not deleted, so a mistake can be
  undone). A *Delete discarded files* action empties that folder after a confirmation. The DB
  record stays either way, so the book is never fetched again (§3b).
- **Open**: read the full EPUB in a reader, or open it in your default EPUB app.

Every accept or discard is also stored next to the AI's score. This becomes calibration data:
the UI shows where you and the AI disagree, which tells you how to move `accept_at` /
`reject_at`.

**Local shelves.** You create, rename and delete your own shelves in the UI. They are
independent of the site categories: a "fantasy" download can go onto a shelf called
"Cultivation – favourites". Each shelf is a folder on disk, so your EPUB reader or Calibre can use
it directly. A book is on one shelf at a time (it is one file), and moving it between shelves
moves the file. Renaming a shelf renames its folder. A shelf can only be deleted when it is empty.

### 3b. No duplicates

The same novel appears on novelfull, novelbin, freewebnovel and others, sometimes under a
different title or translation. Every check runs against **all** books in the DB: downloaded,
in the inbox, on a shelf, discarded, or rejected earlier.

1. **Same URL** (normalised: scheme, `www.`, trailing slash, tracking params) → skip.
2. **Same work**: compare a normalised key built from the title and author (lower case, no
   punctuation or articles, author's Latin and CJK names both kept, the site's "alternative
   names" included). An exact key match → skip. A fuzzy match (`rapidfuzz`, e.g. ≥ 92) with the
   same author → skip.
3. **Uncertain** (similar title, different or missing author; or similar synopsis) → the
   candidate is held with a *possible duplicate of …* flag and shown side by side in the UI, where
   you choose "same book" or "different book". Your choice is remembered.
4. When the same novel is found on several sites **in the same run**, only one copy is kept: the
   one from the site we hold the fewest books from, so downloads spread evenly over the sites
   (a copy with under 90% of the other's chapters never wins). On equal counts the site with the
   best `preferred` rank in config wins, then the copy with more chapters.

These checks run twice: at stage 1, so no AI money is spent on a duplicate, and again just before
the full download, in case another run took the book in the meantime. Existing EPUBs already on
disk can be imported once (`novel-review import-library DIR`) so they count too.

---

## 4. Configuration (config.yaml)

```yaml
categories:
  apocalypse:
    genres: []                                   # no such genre on either site
    keywords: [apocalypse, post-apocalyptic, doomsday, zombie, end of the world, cataclysm]
    describe: "Set during or after a civilisation-ending event."   # used by the AI
  fantasy:
    genres: [Fantasy, Xianxia, Xuanhuan, Wuxia]
    keywords: []
    describe: "Fantasy setting: magic, cultivation, other worlds."
  sci-fi:
    genres: [Sci-fi]
    keywords: [space, cyberpunk, interstellar]
    describe: "Science fiction."

exclude:
  genres: [Harem, Smut, Yaoi, Shounen Ai]        # stage 1, free
  authors: []
  urls: []
  title_regex: []
  keywords: []                                   # stage 2 on title + synopsis, free
  rules:                                         # stage 2 + 5, checked by AI
    - "Protagonist is reincarnated as a villainess"
    - "Most of the plot is romance rather than the main genre"

filters:
  min_chapters: 50
  status: [completed, ongoing]
  max_months_since_update: 12                    # ongoing only
  min_bayesian_rating: 7.0                       # 0-10 scale
  reject_mtl: true

review:
  sample: {first: 3, last: 1}
  weights: {category_fit: 2, prose: 1.5, grammar_translation: 1.5, pacing: 1, characters: 1, originality: 1}
  accept_at: 7.0
  reject_at: 5.0
  screen_model: claude-haiku-5-5
  borderline_model: claude-opus-5-5
  use_batches: true

sites:
  novelfull.com:      {adapter: novelfull,    preferred: 1}
  freewebnovel.com:   {adapter: freewebnovel, preferred: 2}
  # sister sites, enable after checking: novelbin.com: {adapter: novelfull}
  alphapolis.co.jp:   {rate_limit: 0.07}         # ≈ 1 req / 15 s, from WebToEpub's table

default_quota:                                   # used by scheduled runs; the UI/CLI can override
  fantasy: 5
  apocalypse: 3
  sci-fi: 3

dedup:
  fuzzy_title_min: 92                            # 0-100, rapidfuzz
  ask_below: 92                                  # similar but not certain → "possible duplicate"
  ask_from: 80

download:
  format: epub
  library_dir: D:/Books/novels                   # <lang>/_inbox/<batch>/, <lang>/_read/, <lang>/_discarded/ and <lang>/<shelf>/
```

---

## 5. User interface

**Recommendation: FastAPI + Jinja2 templates + HTMX + Pico.css.** Everything is Python, there is
no JavaScript build step, and every part is MIT/BSD.

- lncrawl itself uses FastAPI with a React single-page app. React means a second language, a
  Node build and a separate API layer. That's worth it for a multi-user public site, not for a
  personal tool.
- HTMX swaps server-rendered HTML fragments into the page, so live job progress (via
  server-sent events), approve/reject buttons and filtering need almost no hand-written
  JavaScript. Pico.css gives decent styling with no classes to learn.
- The same FastAPI app can also return JSON, so a richer front end could be added later
  without changing the back end.

Alternatives I considered and why not:
- **NiceGUI**: pure-Python widgets and quick to build, but it owns the page model, and custom
  layouts like the side-by-side sample reader are harder.
- **Streamlit**: re-runs the whole script on every click, which fits long-running background jobs badly.
- **Textual** (terminal UI): fine, but you'll want to read sample chapters and covers comfortably,
  which a browser does better.

Screens:
1. **Dashboard**: the running job with live progress per category ("fantasy 4 / 10"),
   last runs, counts per stage, and inbox size.
2. **New run**: tick categories and enter how many books for each, choose the sites, start.
   Also shows the run summary afterwards ("found 6 of 10 — why") with the *top up* button.
3. **Review inbox**: downloaded books waiting for you. Each card shows the cover, title, site,
   AI score and reason. Actions: **accept onto shelf ▾ / discard / open**, singly or in bulk.
4. **Novel detail**: metadata, sample chapter text, Haiku and Opus scores with reasons, and
   (for books not yet downloaded) **approve / reject / re-review / download now**.
5. **Shelves**: create, rename and delete your local shelves; browse the books on each and move
   them between shelves.
6. **Possible duplicates**: pairs side by side; you choose "same book" or "different book".
7. **Candidates**: table with filters (category, site, stage, verdict); each row shows why it
   stopped.
8. **AI vs you**: your accept/discard decisions plotted against the AI score, to tune thresholds.
9. **Configuration**: categories (with default quotas), exclusions and thresholds (edits
   config.yaml), plus all lncrawl-supported sites from `_index.json`, showing which have
   discovery adapters.
10. **Add URL**: the manual queue.

**When to start it: phase 4.** Until then the CLI is enough, and the UI would only display an
empty database. Phase 4 (AI review + calibration) is the first point where you need to read
samples next to scores and say "disagree" on dozens of novels. That's painful in a terminal, so
the novel-detail screen is built there first. From phase 1 the code is laid out so the UI is a
thin layer: the pipeline and state DB are a library with no CLI or HTTP code in them.
The inbox, shelves and duplicates screens come in phase 5, together with the full download.

How it runs: `novel-review serve` starts the UI at `http://localhost:8000`. Scheduled runs come from
Windows Task Scheduler calling `novel-review run`. Both use the same SQLite file in WAL mode, and a
lock file stops two pipeline runs from overlapping.

---

## 6. Project layout

```
novel-review/
  LICENSE                 # MIT
  pyproject.toml
  config.yaml
  novel_review/
    cli.py                # run [--want cat=N] | discover | add URL | review URL | status
                          #   | import-library DIR | serve
    config.py             # load + validate config.yaml
    state.py              # SQLite: novels, stage results, scores, overrides, downloads,
                          #   runs + quotas, shelves, duplicate links, your decisions
    dedup.py              # URL / title+author key / fuzzy matching (§3b)
    library.py            # inbox, shelves, discarded: moving EPUB files (§3a)
    sources_index.py      # reads lncrawl's _index.json: supported sites, can_search, has_mtl
    discovery/
      novelfull.py        # novelfull layout (novelfull.com + sister sites)
      freewebnovel.py     # freewebnovel layout
      lncrawl_search.py   # route (b): keyword search via the lncrawl CLI
    filters.py            # stage 1 + stage 2 keyword rules
    engine.py             # the lncrawl CLI wrapper: info(), sample(), download()
    heuristics.py         # stage 4
    ai_review.py          # stage 2 synopsis + stage 5 Haiku/Opus, batches, caching
    pipeline.py           # runs the stages in order, resumable
    web/                  # FastAPI app, Jinja2 templates, static (htmx, pico)
  tests/
    fixtures/             # saved listing/novel pages + sample chapters for offline tests
```

Dependencies: `anthropic`, `lncrawl-scraper`, `pyyaml`, `rapidfuzz`, `langdetect`; from phase 4,
`fastapi`, `uvicorn`, `jinja2`. HTMX and Pico.css are vendored as static files.
`lightnovel-crawler` is installed separately with pipx and found on PATH (or via a config path).

---

## 7. Build phases (each ends with a "done when" check)

0. **Spike lncrawl.** Install with pipx and run `crawl --first 3 --format json`, `--last 1` and
   `search apocalypse` against novelfull and freewebnovel. Record the JSON layout, whether
   `tags`/`synopsis` are filled, whether a middle range is possible, and the run time per sample.
   *Done when* `engine.sample(url)` returns chapter texts for both sites.
1. **State, config, stage 1 filter, duplicate checks**, plus `sources_index.py`.
   *Done when* unit tests on fixture candidates pass and reject as expected, including the same
   novel listed on two sites under slightly different titles.
2. **Discovery adapters** for the novelfull and freewebnovel layouts, tested on saved HTML
   fixtures, plus the manual `add URL` route.
   *Done when* `novel-review discover --category fantasy` lists rated, genre-tagged candidates
   from both sites.
3. **Text checks** (stage 4). *Done when* MTL/junk fixtures are rejected and good ones pass.
4. **AI review** (stages 2 and 5: Haiku, then Opus for borderline) **+ first UI screens**
   (novel detail with approve/reject, candidates list).
   *Done when* the calibration set agrees with your verdicts at a rate you accept.
5. **Full EPUB download + end-to-end `run` with per-category quotas**, idempotent and resumable;
   **review inbox, shelves, possible-duplicates, New run and dashboard screens**; `import-library`.
   *Done when* a run for "fantasy 3, sci-fi 2" stops at exactly those numbers, the books appear in
   the inbox, accepting moves the file to the chosen shelf, and a second run neither reviews nor
   downloads any of them again, discarded ones included.
6. **Discovery route (b)** (lncrawl search for the apocalypse-style keywords across all searchable
   sources), sister sites, config and add-URL screens, Task Scheduler setup.

---

## 8. Still open (can wait until the phase that needs them)
- Library folder location and file naming (phase 5).
- Whether a book should be able to sit on several shelves at once. That would need tags
  instead of folders, or copies of the file (phase 5).
- Whether to keep following ongoing novels and fetch new chapters (after phase 5).
- Which novels go in the calibration set: about 40 titles you already know (phase 4).

---

## 9. Roadmap

- **Site tags for discovery and filtering.** Today only genres are read from the sites; `tags`
  stay empty for the novelfull, freewebnovel and readnovelfull adapters and are filled only by
  lncrawl (noisy, see `docs/phase0-findings.md`).
  Done so far: novelcool.com mixes the site's own tags (Cultivation, Dungeons ...) into its
  genre list; its adapter keeps them in `tags`. `novel-review labels` (and the end of
  `discover`) lists every genre and tag seen on stored novels that no category or exclude rule
  covers, so new categories can be picked from what browsing found.
  1. Find out what each site really offers. The saved novel pages of novelfull, readnovelfull
     and freewebnovel show no tag block; the only tag-like data is the `keywords` meta tag, which
     is the noisy "novel updates / author ..." text lncrawl returns as tags. Check the sites for
     real tag pages or per-novel tags (including other sites worth adding); where there are some,
     read them in the adapter and store them in `tags`, apart from genres.
  2. Config: `categories.<name>.tags` to match on tags like on genres, `exclude.tags` for stage 1,
     and `filters.min_rating_by_tag` next to `min_rating_by_genre`. Tag names compare case-
     insensitively after trimming; junk such as "novel updates" or "author ..." is dropped.
  3. Browse listings by tag where a site has such pages, so a category can find novels
     that carry the tag but not the genre.
  Optional, after step 3: novelupdates.com as a source of ratings, votes, tags and genres only, never of
     books (it hosts no chapters; it links to the translators' own sites). A series there would be
     matched by title and author, with the existing duplicate check, to a novel found on a site we
     can download from, and its tags and rating added to that novel. Open points: plain requests
     get a Cloudflare 403 (lncrawl's scraper got one page through, which cannot be relied on),
     and the site's terms on automated access have not been read. If it blocks us, drop it; the
     rest of this item does not depend on it.
  4. Show tags on the candidate and detail screens and let the config screen list the tags seen
     so far, so they can be picked instead of typed.
  *Done when* a category defined only by tags lists candidates from each site, a tag in
  `exclude.tags` rejects at stage 1 with the tag named as the reason, and fixtures of each
  site that has tags show them parsed.

- **More sites.** Checked against lncrawl's index on 2026-12-19 (about 360 English crawlers, most
  of them single-translator blogs or dead). In use: novelfull.com, freewebnovel.com,
  readnovelfull.com, novelcool.com (its genre pages also list manga, so the adapter
  keeps only items badged "Novel" and refuses genre names the site does not have).
  - libread.com: removed on 2026-12-19. Its listing parses, but lncrawl 4.14's libread source reads
    only the first 40 chapters of a book and reports 40 as the total (seen on 2 of 2 downloads:
    the site lists 3,275 and 5,271 chapters). The engine now refuses an EPUB with under 40% of the
    chapters the site lists, so such a book is caught, but it cannot be completed. Re-enable it
    (`libread.com: {adapter: freewebnovel}` under `sites:`) only after lncrawl's source is fixed.
    The same check protects the other sites.
  - mvlempyr.io: downloads (14 s), but its listing pages are rendered by JavaScript, so there is
    nothing to parse without a browser.
  - Not usable now: scribblehub.com (the home page loads, but the chapter list endpoint
    `wp-admin/admin-ajax.php` shows a Cloudflare "Verify you are human" check, which is why a
    one-chapter crawl timed out), royalroad.com (Cloudflare challenge), novelbin.com and novelfire.net (503/522),
    allnovelfull.com (listing parses, but lncrawl fails with "Failed to parse chapter list" on 3
    of 3 novels).
  - empirenovel.com: lncrawl has no crawler for it (checked its dev branch), and plain requests
    get a Cloudflare 403; nothing to download with.
  - Known limit: freewebnovel and libread listings stop at page 50 (about 1000 novels per genre or
    sort); later pages repeat page 50.
