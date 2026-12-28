# Russian books

Russian books have a run of their own, with its own settings in `config.ru.yaml` next to `config.yaml`. The
English run never reads that file. Start a Russian run with **New run** (choose **Russian** under **Language**), or:

```powershell
novel-review --config config.ru.yaml run --want fantasy-ru=3
```

An English and a Russian run can go at the same time: each has its own run lock. They share the database, so a
book already downloaded, read or discarded in either is never fetched again. Russian books go to the `ru/` folder
of the library.

## The sources

The shipped `config.ru.yaml` browses and reviews books on these sites:

| Site | What is browsed |
| --- | --- |
| author.today | all works; add `free_only: true` to browse only free ones |
| litmarket.ru | free books only (`free_only: true`) |
| litnet.com | free books only (`free_only: true`) |
| fanfics.me | originals |
| ficbook.net | originals |
| fb2.top | its catalogue |

author.today has likes rather than ratings, and its listing is read most liked first. Its listing does not show
chapter counts either, so the rating and chapter filters are off (`min_bayesian_rating: 0`, `min_chapters: 0`). 
Russian and English runs have separate categories. The 20 Russian ones are built from the Russian sites' own genres,
and their names end in `-ru`: `fantasy-ru`, `urban-fantasy-ru`, `dark-fantasy-ru`, `academy-ru`, `sci-fi-ru`,
`space-ru`, `litrpg-ru`, `popadantsy-ru`, `apocalypse-ru`, `action-ru`, `adventure-ru`, `history-ru`, `detective-ru`,
`horror-ru`, `mystic-ru`, `humour-ru`, `romance-ru`, `teen-ru`, `modern-prose-ru` and `fanfic-ru`. A site that lacks a
category's genre is passed over for it.

novel-review reads the sample chapters from these sites itself. The text checks look for Russian, and the AI gets
Russian prompts. `category_fit` has a weight of 2 here.

## The download chain

Where a site offers a direct EPUB or FB2 file, it is used before reading the book chapter by chapter.

- **author.today, free work**: downloaded with lncrawl.
- **author.today, paid work** (or a free one lncrawl could not get): a free copy is searched for elsewhere, first
  on samlib.ru, then on litmarket.ru, litnet.com, fanfics.me, ficbook.net and fb2.top. samlib.ru author indexes are
  cached for two weeks in the library's `_cache` folder, and a copy must match the title and volume and hold at
  least 60% of the book's text.
- **litmarket.ru, litnet.com**: the site's own reader; if it gives no full free copy, the same search elsewhere.
- **fanfics.me, ficbook.net, fb2.top**: from the site itself.

Every request to a site is paced. A file over 200 MB is refused.

## FB2 files

FB2 and FB2.ZIP files, from fb2.top or from a direct link, are converted to EPUB. A LitRes preview excerpt is
recognised and refused, as it is not the whole book.

## What is not bypassed

Anti-bot challenges, Cloudflare gates, 18+ login walls and HTTP 403 blocks are detected, and that source is
skipped. novel-review does not try to get past them.

## The manual list

A book the AI accepts that has no free copy anywhere, usually a paid author.today work, goes to the **Manual list**, with its
link, score, a summary and why no file was found. It is not searched for again.

A Russian run balances these against the books it can download: they do not use up the quota for downloaded
books, and in each category the manual list has a cap of its own, the same size as the quota. Once it is full the
run passes over author.today's paid books, and over a free site that has had no copy that many times and more often
than it gave a file. A free site can go a little over the cap with downloads that were already running. The run
summary says how many books went to the list.

If author.today cannot be asked whether a work is free (blocked, rate limited or down) and no other copy is found,
the book does not go to the list: it is recorded as an error and a later run tries again.

To finish a book on the list:

1. Get the file yourself: an `.epub`, `.fb2` or `.fb2.zip`.
2. Open the book's **details** from the list.
3. Choose the file under **Import file** and pick the target batch from the searchable **Batch** dropdown (defaults
   to the book's own batch, or `added by hand`). Files up to 200 MB are accepted. An FB2 is converted to EPUB, and the
   book moves to the inbox, into the chosen batch.

Instead of uploading, you can put the file in your library folder and run `novel-review --config config.ru.yaml
import-library DIR`: a file whose title and author match a book on the list fills that book's row and takes it off the
list. A file that does not match is registered as a new book, and the list entry stays.

If you will not get a book, tick it and press **Dismiss ticked**.

The same **Import file** is on the detail page of any book that has no file yet, so it also works for a book whose
download failed.

## Books you already have

Register Russian EPUB files with the Russian config, so they join the Russian side of the library:

```powershell
novel-review --config config.ru.yaml import-library D:/Books/russian
```
