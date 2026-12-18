# Phase 0 findings: lncrawl spike

Tested 2026-12-18 with lightnovel-crawler 4.14.0, installed with
`python -m pipx install --python C:\Python313\python.exe lightnovel-crawler` (Python 3.15 was
the default here; 3.13 was used for safety). Executable: `~/.local/bin/lncrawl.exe`, which is
not on PATH by default, so `engine.find_lncrawl` also checks that directory.
Samples: Lord of the Mysteries on novelfull.com and freewebnovel.com. No blocking seen.

## Output layout

- `lncrawl crawl URL --noin --format json ...` prints `json (N KB): <path>` on stdout. The path
  is `%APPDATA%\LNCrawl\novels\<novel-id>\artifacts\<Title>.json.zip`. rich wraps that path at
  80 columns unless `COLUMNS=1000` is set (the engine sets it).
- Zip contents: `meta.json`, `cover.jpg`, `<vol>/<nnnnn>.json` per chapter (UTF-8 with BOM).
- `meta.json`: domain, url, title, authors (string), synopsis (HTML), tags (list), language, mtl,
  chapter_count, volume_count, cover_url, popularity (always 0), volumes[].chapters[].
- Chapter JSON: serial, title, url, content (HTML), is_done.
- The cache is cumulative per novel id: the zip also holds chapters from earlier runs
  (a `--first 3` after a `--last 1` returns all four). The engine picks by serial rank.
- Chapter serials come from the site's own list and can be offset from the real chapter number.

## Metadata quality

| Field | novelfull | freewebnovel |
|---|---|---|
| synopsis | filled (HTML) | filled (HTML, with a "Read ... online for free" prefix) |
| tags | empty `[]` | filled, but noisy ("novel updates", "author ...") |
| authors | filled | empty (author ends up in tags) |

So stage 1 cannot rely on lncrawl tags; discovery adapters must supply genres.

## Options

- `--first N` and `--last N` can be combined in one run (works, rc 0).
- No middle range: `crawl --help` offers only `--all/--first/--last/--resume/--refresh/--rate-limit`.
  Stage 3's optional middle-chapter sample is not possible; use `--last` only.
- No metadata-only mode: `info()` runs `--first 1`.
- `lncrawl search apocalypse --limit 5`: 26 s over 48 sources; results grouped by title with a URL
  per mirror and a status line. It returned novelbuddy.* and novelfrance.fr only, no tags and no
  novelfull/freewebnovel (`--source novelfull` says "No searchable sources available"). Several
  sources failed (DNS, certificate, Cloudflare challenge on f-w-o.com) without breaking the run.

## Run time per sample (first 3 + last 1)

- novelfull: about 5-7 s per crawl (first fresh run 7 s).
- freewebnovel: about 90-100 s (slow chapter-list fetch), even for `--last 1`.

## Not tested

`engine.download` (full EPUB) was not run live: it is covered by mocked tests only.
