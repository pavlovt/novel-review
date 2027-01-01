# Configuration

novel-review reads one YAML file: `config.yaml` in the current folder, or the file `--config` names. Russian books
have their own file, `config.ru.yaml`, next to it. Both are checked when a command starts: an unknown key, a wrong
type or a value out of range stops it with every problem listed. The **Config** screen of the web UI edits both
files, checks them the same way before saving, and keeps the old one as `config.yaml.bak`.

The defaults below are the values the code uses when a key is missing. Where the shipped `config.yaml` sets
something else, that is said.

## categories

A category is what you ask a run for. A novel belongs to it when one of its genres or tags is in `genres` (in
any case), or one of the `keywords` is in its title or synopsis.

```yaml
categories:
  fantasy:
    genres: [Fantasy, Xianxia, Xuanhuan, Wuxia]
    keywords: []
    describe: "Fantasy setting: magic, cultivation, other worlds."
  sci-fi:
    genres: [Sci-fi]
    keywords: [space, cyberpunk, interstellar]
    describe: "Science fiction."
```

- `genres`: the site genres to browse and to match. With none, the sites' most popular list is browsed.
- `keywords`: whole words, in any case. A keyword ending in `*` also matches longer words: `апокалипс*` matches
  `апокалипсиса`.
- `describe`: one sentence the AI reads to judge `category_fit`.

Every category needs at least one genre or keyword. `novel-review discover --add` and `novel-review labels --add`
add new genres and tags they find as categories.

## exclude

What you never want. All are lists, empty by default.

| Key | Checked | Matches |
| --- | --- | --- |
| `genres` | stage 1, free | a genre or tag, in any case |
| `authors` | stage 1, free | the author, in any case |
| `urls` | stage 1, free | the novel's URL |
| `title_regex` | stage 1, free | a regular expression on the title, in any case |
| `keywords` | stage 2, free | a whole word in the title or synopsis |
| `rules` | stages 2 and 5, AI | a sentence in plain English |

The shipped `config.yaml` excludes the genres `Yaoi` and `Shounen Ai`, and has one rule:

```yaml
exclude:
  genres: [Yaoi, Shounen Ai]
  rules:
    - "Most of the plot is romance rather than the main genre. A little romance next to the action,
       sci-fi or fantasy is fine; reject only when the love story drives most of the plot"
```

Rules you add under **My rules** on the Config page are used next to these. They live in the database, not in the file.

## filters

Stage 1 limits. See [Pipeline](pipeline.md#stage-1-metadata-filter).

| Key | Default | Shipped `config.yaml` |
| --- | --- | --- |
| `min_chapters` | 0 | 50 |
| `status` | `[completed, ongoing]` | the same |
| `max_months_since_update` | `null` (off) | `null` |
| `min_bayesian_rating` | 0 (0-10 scale) | 7.0 |
| `min_rating_by_genre` | `{}` | `{Comedy: 6.0}` |
| `vote_prior` | 50 | 50 |
| `default_site_mean` | 7.0 | 7.0 |
| `reject_mtl` | `true` | `true` |

`max_months_since_update` applies to ongoing novels only. `min_rating_by_genre` replaces `min_bayesian_rating`
for a book with that genre or tag; with several, the strictest applies. A book below that minimum, or with no
rating at all, is rejected at stage 1: the AI review never sees it.

## review

| Key | Default | Shipped `config.yaml` |
| --- | --- | --- |
| `sample` | `{first: 3, last: 1}` | the same |
| `weights` | every criterion 1 | `{category_fit: 0, prose: 1.5, grammar_translation: 1.5, pacing: 1, characters: 1, originality: 1}` |
| `accept_at` | 7.0 | 4.0 |
| `reject_at` | 5.0 | 4.0 |
| `screen_model` | `claude-haiku-5-5` | the same |
| `borderline_model` | `claude-opus-5-5` | `claude-sonnet-5-5` |
| `use_batches` | `true` | `true` |
| `free_screen_model` | `""` (off) | `""` |

- `sample`: how many chapters stage 3 fetches from the start and the end. Both cannot be 0.
- `weights`: the six criteria are `category_fit`, `prose`, `grammar_translation`, `pacing`, `characters` and
  `originality`. Weights must not be negative, and must add up to more than 0.
- `accept_at`, `reject_at`: on 0-10. `reject_at` must not exceed `accept_at`. Equal values mean no borderline band.
- `screen_model` screens synopses and does the first review. `borderline_model` gives the second opinion.
- `use_batches`: send the second opinions as one half-price batch at the end of the run, which then waits for the
  answers (up to a day). `false` asks for each at once, at full price.
- `free_screen_model`: an optional other model for the stage 2 screen of English runs, with its own API key. Leave
  it empty to use `screen_model`. The README describes it.

To tune `accept_at`, compare the AI with your own decisions on the AI vs you page (`/ai-vs-you`, not in the menu), or run
[`novel-review calibrate`](cli.md#calibrate).

## sites

The sites to browse, by host name.

```yaml
sites:
  novelfull.com:      {adapter: novelfull,    preferred: 1}
  freewebnovel.com:   {adapter: freewebnovel, preferred: 2}
  readnovelfull.com:  {adapter: readnovelfull, preferred: 3}
  lixnov.com:         {adapter: lixnov,       preferred: 4, rate_limit: 3}
  novelcool.com:      {adapter: novelcool,     preferred: 5, enabled: false}   # down in December 2026 (504, expired certificate)
  alphapolis.co.jp:   {rate_limit: 0.07}
```

- `adapter`: how to read the site's listings. Only a site with an adapter is browsed. The adapters are
  `novelfull`, `freewebnovel`, `readnovelfull`, `novelcool`, `authortoday`, `litmarket`, `litnet`, `fanfics`,
  `ficbook`, `fb2top`, `flibusta`, `novelfullnet` (novelfull's addresses with freewebnovel's pages), `madara` (the
  WordPress theme of many translation sites) and `lixnov`. lixnov.com has ten genres (Fantasy, Romance, Urban,
  Action, Historical, Sci-fi, Mystery, Comedy, Adult, Other): a category with none of them gets no books from it.
  lncrawl has no crawler for lixnov.com, so novel-review installs its own into lncrawl's data folder
  (`sources/novel_review/lixnov.py`) before each lncrawl run.
- `enabled`: `false` switches a site off and keeps its settings. The **Config** page has a button for it.
- `preferred`: 1 or more, lower is better. It breaks ties between two copies of one novel.
- `rate_limit`: passed to lncrawl when downloading from that site. `0.07` is about one request every 15 seconds.
  A site without an adapter can still have one, for books you add by URL.
- `free_only`: browse only free books. Used by the Russian sites.

## default_quota

How many books per category a run gets when you give no quota: a scheduled run, or `novel-review run` without
`--want`. The **New run** form starts from these numbers too.

```yaml
default_quota:
  fantasy: 5
  sci-fi: 3
```

Each name must be a category, each number a whole number of 0 or more.

## dedup

How alike two titles must be, from 0 to 100, for the [duplicate check](pipeline.md#duplicates).

| Key | Default |
| --- | --- |
| `fuzzy_title_min` | 92: a title this similar, with the same author, is a duplicate |
| `ask_from` | 80: a title this similar is a possible duplicate, which you decide |
| `ask_below` | 92: accepted and checked, but not used yet; only `ask_from` and `fuzzy_title_min` decide |

They must keep `ask_from <= ask_below <= fuzzy_title_min`.

## download

| Key | Default |
| --- | --- |
| `format` | `epub`, the only format |
| `library_dir` | empty: must be set before a run |
| `max_queued_chapters_per_site` | 3000; 0 turns the limit off |

`library_dir` holds a folder per language. Both config files can name the same folder: English books go into its
`en/` folder and Russian ones into `ru/`. See [Library](library.md).

## ui

| Key | Default | |
| --- | --- | --- |
| `show_inbox` | `false` | show the **Inbox** link in the header navigation bar (also toggleable on the **Config** screen) |

## search, lncrawl_index, language

- `search`: a second way to find books, by searching each category keyword through lncrawl. It gives no ratings.
  Off by default: `{enabled: false, sources_limit: 15, per_query_limit: 5}`. `sources_limit` is how many sources
  are searched at once and `per_query_limit` the results kept per keyword, each from 1 to 25.
- `lncrawl_index`: the path to lncrawl's `sources/_index.json`. The search uses it, and with it the **Config**
  screen lists every site lncrawl supports.
- `language`: `en` (the default) or `ru`. It decides the text checks, the AI prompts, and the library folder.

## config.ru.yaml

The same sections, with `language: ru`. The English run never reads it; choosing **Russian** on the **New run**
screen and `novel-review --config config.ru.yaml ...` do. Its category names end in `-ru` so they never clash with the
English ones. The differences from `config.yaml`:

```yaml
language: ru
filters:
  min_chapters: 0              # the listing does not show chapter counts
  min_bayesian_rating: 0       # the sites have likes, not ratings
  reject_mtl: false
review:
  weights: {category_fit: 2, prose: 1.5, grammar_translation: 1.5, pacing: 1, characters: 1, originality: 1}
sites:
  author.today: {adapter: authortoday, preferred: 1}
  litmarket.ru: {adapter: litmarket, preferred: 2, free_only: true}
  litnet.com:   {adapter: litnet, preferred: 3, free_only: true}
  fanfics.me:   {adapter: fanfics, preferred: 4}
  ficbook.net:  {adapter: ficbook, preferred: 5}
  fb2.top:      {adapter: fb2top, preferred: 6}
  flibusta.site: {adapter: flibusta, preferred: 7}
download:
  library_dir: D:/Books/novels # the same folder as config.yaml
```

It excludes the genre `Эротика` and adds a rule against text generated by a neural network. Its rules are
in English, like those of `config.yaml`. See [Russian books](russian.md).
