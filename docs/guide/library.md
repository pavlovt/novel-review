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
    Cultivation favourites/             <- a shelf
  ru/
    (the same)
  _run.lock                             <- held while an English run is going
  _run.ru.lock                          <- held while a Russian run is going
  _cache/                               <- used by the Russian downloads
```

`config.yaml` and `config.ru.yaml` can name the same `library_dir`: each language uses its own folder in it.

## Batches

Every run is a batch. Its books are kept together in one inbox folder, so you can read a batch one book at a time.

- The date always comes first, so the batches sort in order. A name already taken gets ` (2)`.
- Name a batch in the **New run** form or with `novel-review run --name`.
- A book keeps the batch of the run that first looked at it, wherever its file goes later. **Undo** and
  **Back to inbox** put it back in that batch's folder.
- Manage batches (create, rename, delete empty batches, and move books between batches of the same language) on the
  **Batches** screen.
- `_read` and `_discarded` are flat. The Batches, Inbox, Shelves and Already read screens filter by language and batch.

## The inbox

A downloaded book lands in `<lang>/_inbox/<batch>/`. The **Inbox** link in the header is hidden by default
(`ui.show_inbox: false`) in favour of **Batches**, though `/inbox` still works directly. From either screen you
copy a book onto a shelf, mark it read, or discard or reject it. Every decision is stored next to the AI's score,
and the **AI vs you** screen compares the two.

## Shelves

A shelf is a folder in the language's folder, independent of the categories: a fantasy download can go onto a
shelf called "Cultivation favourites".

- Create, rename and delete shelves on the **Shelves** screen. Renaming a shelf renames its folder.
- A shelf belongs to one language and holds only that language's books.
- Shelf names are unique across both languages. A name must be a valid folder name and must not start with `_`.
- Copying a book onto a shelf copies its EPUB from the batch folder so one book can sit on multiple shelves while
  staying in its batch. **Move** moves that copy to another shelf of the same language, and **Remove** deletes the
  shelf copy without removing the book from its batch.
- A shelf can only be deleted when its folder is empty.

## Read and discarded

**Already read** moves the file to `<lang>/_read/`. **Discard** and **Reject…** move it to `<lang>/_discarded/`.
All three delete the book's shelf copies; a copy that cannot be deleted (open in a reader) is reported and stays on
its shelf until you [remove it](web-ui.md#shelves). The book's own file is never deleted by these, so a mistake
can be undone:

- **Undo** on a discarded book, and **Back to inbox** on a read one, move it back to its batch's inbox folder.
- **Delete discarded files...** on the Inbox screen deletes the files in `_discarded` after a confirmation. It
  only deletes EPUB files inside the library.

Read, discarded and deleted books stay in the database. They are never fetched again, and a copy of them on
another site counts as a duplicate. The database is shared by both languages.

## Books you already have

`novel-review import-library DIR` registers the EPUB files in a folder, so the duplicate check knows them:

```powershell
novel-review import-library D:/Books/old-epubs
novel-review --config config.ru.yaml import-library D:/Books/russian
```

The files stay where they are. Title and author are read from each file. A file in a `_discarded` folder, one
already known, one that cannot be read, or a duplicate of a known book is skipped. The others join the
"added by hand" batch of the config's language, so import Russian books with `config.ru.yaml`. A file in an
`_inbox` folder is registered as in the inbox, any other as shelved, on its shelf if it sits in a shelf folder of
the library. A file that matches a book waiting on the [manual list](russian.md#the-manual-list) by title and author
fills that book's row instead, and the book leaves the list.

## Moving a library made before 0.19

Before 0.19 the library had one `_inbox`, `_read`, `_discarded` and set of shelves for both languages. The
database updates by itself; the files are moved with:

```powershell
novel-review migrate-library            # lists what it would move, changes nothing
novel-review migrate-library --apply    # moves the files
```

Inbox books go to the `legacy` batch of their language. A shelf that mixes both languages is left where it is.
