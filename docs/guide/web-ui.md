# Web UI

`novel-review serve` starts it at http://127.0.0.1:8000. The desktop app shows the same screens in its own window.
The menu at the top of every page: Dashboard, Runs, New run, Favorites, Candidates, Already read, Duplicates,
Manual list, Add URL, Config, Log and [Help](#help). The **Inbox** link is hidden by default; set
`ui.show_inbox: true` in `config.yaml` (or toggle **Show Inbox link in the header** on the **Config** page) to
show it again. The `/inbox` URL still works directly.

A long run name is shortened in the dropdowns; point at it to see all of it, and a search there looks at the full name.

Every change is a plain form: press a button, and the page comes back with a line saying what was done, or why
not.

## Dashboard

The page the app opens on. If there is no Anthropic API key, a warning at the top says that runs download books
[without an AI review](pipeline.md#without-an-api-key).

What is going on now, updated live while a run is `running` or `paused`.

- **Current run**: only active runs (`running` or `paused`) appear at the top, one panel each, the newest first (when no
  run is active, it links to **New run**). Click a panel's title to fold or open it. With one run going its panel starts open; with
  more, they start folded, and a folded panel still shows the books found, the downloads, the failures and what the run is
  doing. The dashboard remembers what you folded or opened, and the buttons work on a folded run too. Each panel shows:
  - live activity (which site and page is being discovered, or which book and review stage is running now), start
    time and elapsed duration, batch link, site filter, per-category quota progress bars, and summary counters;
  - **Pause**, **Resume** and **Stop** buttons for runs controlled by this server. **Pause** holds the run at
    checkpoints and stops queued downloads from starting; **Stop** finishes the run with status `stopped`,
    keeps already downloaded books, and does not record cancelled queued downloads as errors;
  - **Change categories**: see below;
  - **Books in this run** (what is being reviewed or downloaded first, what is done last), **Failed** books (when and
    why each one failed, and when it is tried again) and **Rejected** books, each with a status
    badge, review details when available (AI score, model, review text, criteria, red flags, or stage reason /
    current reviewing stage), and unambiguous download status (`Downloaded (in inbox)`, `Downloading` with a
    chapter progress bar when available, `Queued (not started)`, `Waiting`, `Only if accepted`, `manual list`,
    or `Not downloaded`). Each list folds with a click on its title. **Rejected** has the newest first: a long one
    shows its newest 50, and the ones before them in a fold of their own below. Runs that go side by side each list
    the books they took up themselves;
  - **Sites with problems** (a site the run leaves alone, and why) and **What happened last**, the latest events.
- **Change categories** opens a page where you change how many books an unfinished run looks for, add categories of its
  language from the same dropdown as on New run or take some out (×), or set a total that the categories without a number share. A run that is going takes the change up by itself; a stopped or paused one uses it when you
  continue it. A number cannot be lower than the books already accepted, counting those still being downloaded, so
  a category with accepted books cannot be taken out. When nothing is left to find, the run becomes finished. A finished run
  cannot be changed.
- **When something fails**: a book that fails is tried once more at the end of the run, and again by the next runs, six
  times in all. Books that failed earlier are taken up before new ones. After three failures in a row a site is left alone for 10 minutes, then for 20, and then for the rest of
  the run; its books keep their tries. A site whose security certificate is not valid is not used at all in that run.
  Lists of books are counted separately: after three lists in a row that could not be read, a site's lists are left alone for 10 minutes, then for 20 each time, and its books go on.
- **No connection to the Anthropic API**, or an API that is overloaded or limits the requests, is not a book's failure: the run waits and tries the same book again, after 15
  seconds at first and then less often. Pause and Stop work meanwhile. After about an hour without a connection the run
  stops, and **Continue** takes it up again.
- **A computer that sleeps** during a download: the time asleep does not count toward the download's time limit.
- **Try the failed books again in this run** puts them back into the run they belong to, on top of its numbers, whether
  the run is going or over. Their site did not give them, so the run first looks for each on your other sites (the same
  title and author, with at least 90% of the chapters) and tries it from there; a book that no other site has, and a
  cycle, is tried on its own site again. They are reviewed first, and the accepted ones are downloaded. The button shows only when
  the run has such books, so books that fail again bring it back, until they have had their six tries.
- **Replace the failed books with new ones**, next to it, gives up on those books and has the run look for one new book
  in place of each. The places the run still lacks are used first; its numbers go up only by what is left. A replaced
  book is not tried by any run until you press **Let the next run try all of them again**.
- **Failed books**: each one with what it waits for (a run with its language and category, or, for a book that no run
  can try now, the reason, such as its site being switched off), the reasons for the failures counted, and a button that
  gives the ones that failed too often back to later runs.
- The line at the top shows when the page was last updated, and warns when the updates stop.
- **Latest run**: read-only summary of the latest run per language — its status, times, the quota per category
  (`got / wanted`) and the summary. A run that ended without all its
  books (failed, stopped or short) has a **Continue** button here and under **Recent runs**: the same run goes on, in the
  same folder and with the same sites, for the books still missing. Closing the app leaves a run paused, with
  **Continue** in its panel.
- **Runs side by side**: a new run starts at once, whatever other runs there are, going or paused, and leaves them
  as they are. The runs never work on the same book, and take turns downloading from a site, so two runs on one
  site are not faster than one. Each still lists and samples the site's books by itself, so the site gets more
  requests than from one run. Downloads outside a run (**Download now**, favorites, read books) wait until no run
  is going or paused.
- **Recent runs** and the number of novels in each state.

## Log

What the app did, newest first: every step of a run, every call of the downloader with how long it took, and every
failure with its full text. **Only problems** leaves out the rest. It shows the end of `novel_review.log`, which is next
to the database.

## New run

Choose a **Language** (`English` or `Russian`; changing it clears selected categories and updates available sites),
pick one or more categories from the searchable multi-select dropdown, and say how many books you want:

- **A number for each category** (the defaults come from `default_quota`). Without a total, every category needs one.
- **A total number of books.** The categories you leave empty share it as equally as possible; the form shows the shares
  while you type. A category that runs out of books passes the missing ones on to the others, so the end result may be
  less equal, but reaches the total.
- **Both**: a category you give a number keeps it, and the empty ones share what is left. No number can be higher than
  the total, and if every category has a number, they must add up to it.

Tick sites to use only those; none ticked means all sites of that language. A batch name is
optional: without one the batch is named after the date and the categories. **Start run** starts it and opens the
dashboard.

An English and a Russian run can go at the same time; two of one language cannot.

## Inbox

Every downloaded book waits here, with its cover, site, AI score and reason, and a badge per stage. A language
selector and a batch selector narrow the list. For each book:

- **Add to favorites** marks it as a [favorite](#favorites); the file stays where it is.
- **Already read** moves it to the read folder. It is never fetched again. A book that has no file yet is downloaded to
  that folder, with live progress. Read books can be favorites too.
- **Open** opens the EPUB in your default EPUB app (Windows).
- **Reject…** asks what was wrong, moves the book to Discarded, and can turn your answer into a rule. See
  [Rejecting a book](#rejecting-a-book).

Tick several books to add them to favorites, mark them read, or **Discard (no reason)** them at once. If any of
them is a favorite, you are asked to confirm before anything is deleted.

**Discarded** lists the discarded books. **Undo** puts one back in the inbox, in its own batch's folder.
**Delete discarded files...** asks for a confirmation and then deletes their EPUB files. The books stay in the
database, so they are never fetched again.

## Rejecting a book

The reject form has eight reasons to tick, such as "weak prose" or "content I don't want", and a box for your own
words. After **Reject and continue**, the chat page offers **Ask Claude about it** or **Skip**.

Claude asks up to three questions, then proposes a rule. You can edit it, choose whether it applies to every
category or one, and **Save rule**, choose **No rule**, or tell Claude what to change. A saved rule appears under
**My rules** on the Config page. The chat stays linked from the book in Discarded.

## My rules

A section of the **Config** page. Extra exclusion rules for every synopsis screen and review. A book that clearly breaks one is rejected, with the
rule as the reason. Each rule has its text, its category (or every category) and a **chapters only** box: such a
rule is not checked on the synopsis, only on the sample chapters. **Save** keeps an edit, **Switch off** keeps a
rule without using it, and **Delete…** asks first. **Add a rule** writes one yourself.

## Favorites

The books you like, with your own categories.

- **Check for new chapters** asks every favorite's source how many chapters it lists. It shows how many books are
  done, which one it is on and the time taken, then a report: the books with new chapters and how many, those
  whose own count is not known, those that could not be checked and why. It also looks for new books of every
  [cycle](russian.md#cycles) you have, and downloads those.
- **Download all new chapters**, or **Download new chapters** on one book, replaces your file with a newer one.
  **I already have them** clears a count that is wrong.
- **Categories**: create a category, or a subcategory inside one; rename or delete them under **Rename or delete
  categories**. Click a category to see its books (a category shows its subcategories' books too), and tick a
  book's categories under its **Categories**.
- Each book also has **Open**, **Remove from favorites** and **Delete book…**, which asks before deleting.

See [New chapters](library.md#new-chapters) for how the counts work.

## Batches

All batches (newest first, including empty ones), with a language filter (`All`, `English`, `Russian`).
Each batch heading is foldable and **folded by default**; click a batch name to show or hide its books. An
empty batch shows **No books**.

Each batch lists all books assigned to it **except** manual-list books and **Already read** books:

- **Inbox / downloaded books**: the same cards, stage badges, favorite marks, per-book actions (**Add to favorites**,
  **Already read**, **Open**, **Reject…**), and per-batch bulk actions as **Inbox**, plus **Move** to move
  books to another batch of the same language (moving inbox EPUB files between `_inbox/<batch>/` folders on disk).
- **Discarded**: discarded books with **Undo** and **Move**.
- **Rejected & other**: AI-rejected and other non-manual books with their state, AI score, reason, detail-page
  actions (**Approve**, **Reject**, **Re-review**, **Already read**, **Download now**), and **Move**.

You can also **Create batch**, **Rename** a batch (renaming its inbox folder and updating stored file paths; not while its run is working),
and **Delete** an empty batch (no books assigned, no files in its folder, and no active (`running` or `paused`) run using it).

## Already read

The books you have read. **Add to favorites** marks one you liked, **Open** opens it, and **Back to inbox** takes it off the list. A book marked read
before it had a file has **Not read after all**, which sends it back to the candidates to be reviewed again.

## Manual list

Russian books the AI accepted that have no free copy to download. Each has its link, score, a summary and why no
file was found. Get the file yourself, then open the book's **details** and upload it with **Import file**.
A [cycle](russian.md#cycles) is one entry, and its files are uploaded together with **Import files**.
**Dismiss ticked** removes the books you are done with; they are not searched for again. **Cycles with missing books**
lists the cycles you have without some of their books. See [Russian books](russian.md#the-manual-list).

## Possible duplicates

Two books side by side, with author, site, chapters and synopsis. **Same book** records it; when the newer of the
two is in the inbox it is discarded, and when it is still waiting it is rejected. **Different book** records that
too. Your answers are remembered for later checks.

## Candidates

At `/candidates`. Every novel in the database, 200 to a page, with its state, its rating on the site and the verdicts of the stages it reached. Filter by
run (`legacy` also has the books from before runs were kept), state, site, category, the last stage reached, its verdict, or a word in the title.
A book you decided on yourself is marked **confirmed rejected** or **confirmed approved** (the latter also after its
download). The state filter can list those, or the rejected books you have not confirmed yet. Re-review clears the mark.

## Novel detail

One book: its state and reason, the metadata, the synopsis, the sample chapters the review read, a table per
stage with the measured values and red flags, the AI scores per model and criterion, and your decisions.

The buttons depend on the state. Before a book has a file:

| Button | Offered when | What it does |
| --- | --- | --- |
| Approve | candidate, rejected | marks it approved; the next run that wants its category downloads it. A book that a run rejected goes back into that run and is downloaded now (see below) |
| Reject | candidate, approved | marks it rejected |
| Confirm rejection | rejected, not yet confirmed | records that you agree. The book stays rejected in every way and is marked **confirmed rejected**, so you know you have already looked at it |
| Re-review | rejected, approved | clears the stage results and makes it a candidate again, to be reviewed afresh by a run or `novel-review review` |
| Already read | candidate, approved, rejected | marks it read, so it is never fetched |
| Not read after all | read | back to the candidates |
| Download now | candidate, approved, rejected | downloads it now into the inbox, without a review or a duplicate check. A book that a run rejected goes back into that run |

**Download now** counts as your approval. The page shows its progress and then the result.

**A book that a run rejected** goes back into that run with **Approve** or **Download now**: it is downloaded at once,
without a review or a duplicate check, into the run's folder, and the run lists it and counts it. It fills a place the
run was missing, or else comes on top of its numbers. While a run of the book's language is going, that run takes it
into its download queue (a paused run when you resume it). If the app is closed before the download is done, the next
run downloads it, and it still counts for its own run. **Reject** takes it out of the run again. A book you rejected
yourself when no run was going belongs to no run.

For any other book, **Download now** is refused while a run of the book's language is going.

A book with no file also has **Import file**: upload an `.epub`, `.fb2` or `.fb2.zip` you got yourself, up to
200 MB, and pick the target batch from the searchable **Batch** dropdown (defaults to the book's own batch, or
`added by hand`). An FB2 is converted to EPUB, and the book goes to that batch's folder in the inbox.

A book with a file has the favorite, inbox, read or discarded buttons for its state, and its cover.

## AI vs you

This page is not in the menu: open `/ai-vs-you` yourself. How often the AI agrees with you. Each of your decisions on a book with an AI score counts: accepting, approving
or marking as read is a keep; discarding or rejecting is a drop. The page shows how many decisions the current
`review.accept_at` gets right, a plot of the scores, and the agreement for every threshold from 4.0 to 9.0, so you
can see where to move it. It always uses `review.accept_at` from `config.yaml`, also for Russian books.

## Add URL

Queues one novel URL, like `novel-review add`. It uses the config that has an adapter for the site, so an
author.today URL goes to the Russian config. The new book opens from a link and is a candidate.
The address of a [cycle](russian.md#cycles)'s page queues the whole cycle; for litnet.com, paste one of its books instead.

## Config

**Sites** comes first: where your books come from, and how many of them still need each site.

- **Turn off** keeps a site's settings, and no run uses it from the next one on. **Turn off and move its books** also
  looks for its accepted and read books that have no file, and for your favorites, on your other sites: the same title
  and author, with at least 90% of the chapters. Their reviews are kept, and the file comes from the new site. A run
  does the same by itself for an accepted book when its site stops working.
- **Find new sites** tests the sites the downloader knows: whether a site answers, whether one of the layouts reads its
  book lists, and whether the first and last chapter of a book can really be downloaded. Each usable site gets an
  **Add** button; the others are listed with the reason. **Check my sites** tests the ones you have.

Moving and finding work for the English sites; a Russian book already looks for its file on several sites.

The page also shows the **Show Inbox link in the header** toggle (`ui.show_inbox`, off by default), plus the categories,
exclusions and main thresholds of `config.yaml` or `config.ru.yaml`, and an editor for the file. **Save** checks
the YAML and the config first and refuses with the list of problems; the old file is kept as `.bak`. A Russian
config must say `language: ru`. With `lncrawl_index` set, the page also lists every site lncrawl supports and which
of them have an adapter.

## Help

How to use the app, on one page: starting and following a run, deciding about the books, rules, favorites, Russian
books, settings and where the files are. It leaves out installing and the command line, and works without a connection.
