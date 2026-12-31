# Russian books

Russian books have a run of their own, with its own settings in `config.ru.yaml` next to `config.yaml`. The
English run never reads that file. Start a Russian run with **New run** (choose **Russian** under **Language**), or:

```powershell
novel-review --config config.ru.yaml run --want fantasy-ru=3
```

Runs go side by side, in one language or in both. They share the database, so a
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
| flibusta.site | its genre lists, newest first |

author.today has likes rather than ratings, and its listing is read most liked first. Its listing does not show
chapter counts either, so the rating and chapter filters are off (`min_bayesian_rating: 0`, `min_chapters: 0`). 
Russian and English runs have separate categories. The 20 Russian ones are built from the Russian sites' own genres,
and their names end in `-ru`: `fantasy-ru`, `urban-fantasy-ru`, `dark-fantasy-ru`, `academy-ru`, `sci-fi-ru`,
`space-ru`, `litrpg-ru`, `popadantsy-ru`, `apocalypse-ru`, `action-ru`, `adventure-ru`, `history-ru`, `detective-ru`,
`horror-ru`, `mystic-ru`, `humour-ru`, `romance-ru`, `teen-ru`, `modern-prose-ru` and `fanfic-ru`. A site that lacks a
category's genre is passed over for it.

novel-review reads the sample chapters from these sites itself. The text checks look for Russian, and the AI gets
Russian prompts. `category_fit` has a weight of 2 here.

## Cycles

Many Russian books are parts of a cycle (series). novel-review keeps the books of a cycle together as one entry, marked
*cycle, 12 books*, and decides about them together:

- The review reads chapters of the **first book** (of the second or third when the first is wholly paid), and the
  cycle is accepted or rejected as a whole. It counts as one book towards the number a run looks for.
- All its books are downloaded into **one folder**, named in reading order: `01 - Title.epub`, `02 - Title.epub`, and so
  on. The dashboard shows which book of how many is being downloaded.
- When the first book has no free copy, the cycle goes to the [manual list](#the-manual-list) and nothing of it is
  downloaded. When only later books have none, you get the rest, and the cycle is listed under **Cycles with missing
  books** there.
- Books you already had as single ones stay as they are, and are not downloaded again with the cycle. A cycle whose first
  book you had rejected or discarded is rejected.
- **Check for new chapters** on the Favorites page also looks for new books in every cycle you have, favorite or not,
  and downloads them into its folder. It gets the latest book again when chapters were added to it. The cycle's own
  page has **Check for new books**, and **Look for the missing books again** for those that were not found before.

Each site shows its cycles differently, and all of them are read:

| Site | Where the cycle is found |
| --- | --- |
| author.today | the link on the book's card; the numbered list on the cycle's page, over all its pages |
| litmarket.ru | the link on the book's card; the book list that the cycle's page loads |
| litnet.com | the mark on the book's card; the cycle's list at the site's data address |
| ficbook.net | the series link on the book's card |
| fanfics.me | the series link on the book's own page |
| fb2.top | the series link on the book's own page; the list there is newest first and is turned round |

flibusta.site is the exception: its books are not put into cycles, so every book there is an entry of its own.

If a site cannot be read at that moment, the book is not judged alone: it is recorded as an error and tried again.

## The download chain

Where a site offers a direct EPUB or FB2 file, it is used before reading the book chapter by chapter.

- **author.today, free work**: downloaded with lncrawl.
- **author.today, paid work** (or a free one lncrawl could not get): a free copy is searched for elsewhere, first
  on samlib.ru, then on litmarket.ru, litnet.com, fanfics.me, ficbook.net and fb2.top. samlib.ru author indexes are
  cached for two weeks in the library's `_cache` folder, and a copy must match the title and volume and hold at
  least 60% of the book's text.
- **litmarket.ru, litnet.com**: the site's own reader; if the book is paid or not complete there, the same search
  elsewhere. The free fragment of a paid book is never taken for the book.
- **fanfics.me, ficbook.net, fb2.top**: from the site itself.
- **flibusta.site**: the book's FB2 file, converted to EPUB, else the site's own EPUB; a book that was
  added to the site as EPUB is taken as that file. A book the site no longer
  offers as a file (withdrawn, or kept only as PDF or DjVu) and a file with LitRes excerpt marks have no copy.
  It is not searched for copies of other sites' books.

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
the book does not go to the list: it is recorded as an error and a later run tries again. The same goes for a free
author.today work whose download failed.

To finish a book on the list:

1. Get the file yourself: an `.epub`, `.fb2` or `.fb2.zip`.
2. Open the book's **details** from the list.
3. Choose the file under **Import file** and pick the target batch from the searchable **Batch** dropdown (defaults
   to the book's own batch, or `added by hand`). Files up to 200 MB are accepted. An FB2 is converted to EPUB, and the
   book moves to the inbox, into the chosen batch.

For a cycle, choose **all your files at once** under **Import files**. Each is matched with a book of the cycle by its title
or its number; a file that matches none is kept in the folder under its own name, and the message says so. Books that are
still missing can be uploaded later in the same place, or dismissed under **Cycles with missing books**. Files uploaded
together may be up to 1 GB in all.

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
