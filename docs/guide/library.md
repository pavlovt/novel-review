# Library

The library is a folder you choose, `download.library_dir`. novel-review keeps it as plain folders of EPUB files,
so any EPUB reader or Calibre can use it. The database remembers where each book is and what you decided.

## The folder layout

Each language has its own folder, and in it one folder per batch:

```
D:/Books/novels/
  en/
    _inbox/
      2026-12-20 fantasy 5, sci-fi 3/   <- one run, named after the date and the categories
      2026-12-22 Winter picks/          <- a run you gave a name
      legacy/                           <- books from before batches (migrate-library)
      added by hand/                    <- books no run found: Add URL, Download now, imports
    _read/                              <- books you have read
    _discarded/                         <- books you discarded
  ru/
    (the same)
  _run.lock                             <- held while an English run is going
  _run.ru.lock                          <- held while a Russian run is going
  _cache/                               <- used by the Russian downloads
```

`config.yaml` and `config.ru.yaml` can name the same `library_dir`: each language uses its own folder in it.

A [cycle](russian.md#cycles) of Russian books is one folder where a book is one file: `Cycle - Author/01 - Title.epub`,
`02 - Title.epub`, and so on. It moves as a whole when you mark it read, discard it or change its run.

## Batches

Every run is a batch. Its books are kept together in one inbox folder, so you can read a batch one book at a time.

- The date always comes first, so the batches sort in order. A name already taken gets ` (2)`.
- Name a batch in the **New run** form or with `novel-review run --name`.
- A book keeps the batch of the run that first looked at it, wherever its file goes later. **Undo** and
  **Back to inbox** put it back in that batch's folder.
- Manage batches (create, rename, delete empty batches, and move books between batches of the same language) on the
  **Batches** screen.
- `_read` and `_discarded` are flat. The Batches, Inbox and Already read screens filter by language and batch.

## The inbox

A downloaded book lands in `<lang>/_inbox/<batch>/`. The **Inbox** link in the header is hidden by default
(`ui.show_inbox: false`) in favour of **Batches**, though `/inbox` still works directly. From either screen you
add a book to your favorites, mark it read, or discard or reject it. Every decision is stored next to the AI's score,
and the AI vs you page (`/ai-vs-you`, not in the menu) compares the two.

## Favorites

Favorites are the books you really like. Marking a book as a favorite copies and moves nothing: the file stays
where it is, in its batch or in `_read`.

- A book in the inbox or one you have already read can be a favorite, and it stays one when you mark it read or
  take it back to the inbox.
- You make your own **categories** and subcategories (two levels) on the [Favorites](web-ui.md#favorites) screen.
  They are shared by both languages, and a book can be in several. Deleting a category deletes its subcategories
  too, but never a book, and the books stay favorites.
- Deleting a favorite (**Discard**, **Reject…** or **Delete book…**) asks first. If you confirm, it leaves
  Favorites and its file moves to `_discarded`. **Undo** brings the file back, not the favorite mark.

### New chapters

**Check for new chapters** asks the source of every favorite how many chapters it lists now, and compares that
with the count saved for your file. The report says which books have new chapters and how many, and which
sources could not be checked. A check downloads nothing and leaves the saved counts as they are, except that a
count which was older than your file is raised to the chapter your file already reaches.

**Download new chapters** fetches the book again and replaces your file only if the new one holds more. The saved
count moves only by what arrived, so anything missing is reported again. Close the book in your reader first.

Some books cannot be counted:

| Book | Why |
| --- | --- |
| added from a file (`import-library`) | it has no source |
| from fb2.top | the site counts pages, not chapters |
| from a site that is down or blocks the request | the report names the reason |

For a book whose count was never known (some Russian sites), the first check records what the site lists, and
later checks count the chapters added since then. If a check reports chapters your file already has, press
**I already have them**.

## Read and discarded

**Already read** moves the file to `<lang>/_read/`. A book marked as read before it had a file is downloaded
straight to that folder; the Already read screen has a button for the ones still without a file (for example because a run
was going). A run never downloads a book you already have, whichever run it came from and whether or not you have read it. **Discard** and **Reject…** move it to `<lang>/_discarded/`.
The file is never deleted by these, so a mistake can be undone:

- **Undo** on a discarded book, and **Back to inbox** on a read one, move it back to its batch's inbox folder.
- **Delete discarded files...** on the Inbox screen deletes the files in `_discarded` after a confirmation. It
  only deletes EPUB files inside the library.

Read, discarded and deleted books stay in the database. They are never fetched again, and a copy of them on
another site counts as a duplicate. The database is shared by both languages.

## Coming from shelves (before 0.25)

Favorites replaces shelves. The database updates by itself the first time the new version opens it: each shelf
becomes a category, the books on it become favorites in that category, and a book that was only on a shelf is
listed in the inbox. The copies in the old shelf folders are left on disk. You can delete them by hand, except
a file that is still the book's own (the one the book's page opens).

## Books you already have

`novel-review import-library DIR` registers the EPUB files in a folder, so the duplicate check knows them:

```powershell
novel-review import-library D:/Books/old-epubs
novel-review --config config.ru.yaml import-library D:/Books/russian
```

The files stay where they are. Title and author are read from each file. A file in a `_discarded` folder, one
already known, one that cannot be read, or a duplicate of a known book is skipped. The others join the
"added by hand" batch of the config's language, so import Russian books with `config.ru.yaml`. Each is listed
in the inbox. A file that matches a book waiting on the [manual list](russian.md#the-manual-list) by title and author
fills that book's row instead, and the book leaves the list.

## Moving a library made before 0.19

Before 0.19 the library had one `_inbox`, `_read`, `_discarded` and set of shelf folders for both languages. The
database updates by itself; the files are moved with:

```powershell
novel-review migrate-library            # lists what it would move, changes nothing
novel-review migrate-library --apply    # moves the files
```

Inbox books go to the `legacy` batch of their language.
