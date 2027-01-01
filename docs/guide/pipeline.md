# Pipeline

A run takes candidates from the sites, best rated first, and sends each one through six stages, from the
cheapest to the costliest. A candidate that fails a stage is rejected there and costs nothing more. Every
verdict, score and reason is stored, and the novel's detail page in the web UI shows them stage by stage.

```
discover ─► 1 metadata filter ─► 2 synopsis screen ─► 3 sample chapters ─► 4 text checks
              (free)              (keywords + AI)       (3 first, 1 last)     (free)
                                                                                  │
                    6 full EPUB download ◄── 5 AI review of the sample ◄──────────┘
```

## Stage 1: metadata filter

Free, on the data the site's listing gives. A candidate is rejected when:

- no category matches: none of its genres or tags is in a category's `genres`, and no category keyword is in its
  title or synopsis;
- one of its genres or tags is in `exclude.genres`, or its author, URL or title is excluded;
- it has fewer than `filters.min_chapters` chapters, its status is not in `filters.status`, or it is ongoing and
  has not been updated for `filters.max_months_since_update` months;
- its source is flagged machine-translated and `filters.reject_mtl` is on;
- its rating is too low.

The rating is a Bayesian average on a 0-10 scale, so a 5.0 from one vote does not beat an 8.8 from 184 votes:

```
(votes × rating + vote_prior × site_mean) / (votes + vote_prior)
```

The site mean is computed from the novels stored for that site, or `filters.default_site_mean` when it is not
known. The result must reach `filters.min_bayesian_rating`. A genre listed in `filters.min_rating_by_genre` sets
its own minimum instead, and a book with such a genre and no rating is rejected. A value the site does not give,
such as a missing chapter count, never rejects.

Before stage 2, the candidate is also checked for [duplicates](#duplicates), so no AI money goes to a book you
already have.

## Stage 2: synopsis screen

First the free part: a word from `exclude.keywords` in the title or synopsis rejects. Keywords match whole words,
in any case; one ending in `*` also matches longer words, which helps for Russian endings.

Then the screen model (`review.screen_model`) reads the title and synopsis and checks them against the exclusion
rules: `exclude.rules` from the config and your own rules from **My rules** on the Config page. A book that clearly breaks
a rule is rejected, with the rule as the reason. A book that does not seem to fit its category is not rejected
here: a good book is welcome anyway.

## Stage 3: sample chapters

The first `review.sample.first` chapters (default 3) and the last `review.sample.last` (default 1) are fetched. The
last chapter shows whether a long novel got worse or was dropped. English sites are sampled through lncrawl, the
Russian sites by novel-review itself. The sample is kept whatever the verdict, so you can read it on the detail
page.

The AI review reads at most 150,000 characters of it. An ordinary sample is far below that, but some sites give a
whole book as one chapter: of such a chapter the review reads the opening and the end.

## Stage 4: text checks

Free, on the sample. A book is rejected for an empty or very short chapter, a short sample, the wrong language,
untranslated Chinese, Japanese or Korean characters, ads, watermarks and site junk, duplicate paragraphs, repeated
sentences, a high rate of unknown words, or pronouns that flip between he and she. The measured values are stored
with the verdict.

## Stage 5: AI review

The screen model reads the sample and scores six criteria from 0 to 10: `category_fit`, `prose`,
`grammar_translation`, `pacing`, `characters` and `originality`. The score is their weighted mean, with the
weights from `review.weights`; a criterion with no weight counts 1, and a weight of 0 leaves it out. The shipped
English config gives `category_fit` 0, `prose` and `grammar_translation` 1.5, and the rest 1.

The model also reports which exclusion rules the book breaks. Then:

- a clear exclusion hit rejects;
- a score under `reject_at` rejects;
- a score at or above `accept_at`, with no hit, accepts;
- a score from `reject_at` up to `accept_at`, or an exclusion the model is unsure about, goes to the borderline
  model (`review.borderline_model`) with the same sample. Its verdict decides.

The shipped configs set both `accept_at` and `reject_at` to 4.0. There is then no band in between, and the
borderline model runs only for an unsure exclusion. `reject_at` may not be higher than `accept_at`.

The model can also list red flags. They are shown on the detail page but never reject on their own: the score
already reflects them.

### Borderline books in a batch

With `review.use_batches: true`, the default, a borderline book is not sent to the borderline model at once. It
waits, and at the end of the run all waiting books go to that model as one Message Batch: half price, answered
within 24 hours. A waiting book counts toward the run's quota, so a large quota does not review more candidates
than it needs.

The run waits for the answers before it ends, downloads the accepted books and goes on finding what is still
missing. It shows how many books it waits for, and **Pause** and **Stop** work meanwhile. If you stop it, or no
answer comes within 25 hours or the batch cannot be asked for about 10 minutes, it ends without them and the next
run applies them first. `novel-review status` shows how many books wait. An entry that gets no usable answer goes
into another batch, up to three times. Set `use_batches: false` to review everything at once, at full price.

If the AI cannot be reached, the book is held, not rejected, and a later run tries again.

### Without an API key

A run looks for the key when it starts. Without one it goes on, but skips the AI synopsis screen and the AI review:
every book that passes the metadata filter, the keyword screen, the duplicate check and the text checks is
downloaded, until the run has the number of books you asked for. Their AI review reads "not reviewed by AI (no API
key): for you to judge", and you keep or reject each one on the **Runs** page. The run's summary and the dashboard
say that the key is missing. Books that wait for a batch answer are left for a run that has a key.

A key that Anthropic rejects, or an account without credit, still stops the run with an error.

## Stage 6: full download

The accepted book is checked for duplicates once more, in case another run took it in the meantime, and then
downloaded as EPUB into the inbox folder of the run's batch. English books are downloaded with lncrawl; Russian
books as [Russian books](russian.md) describes. Downloads from different sites run at the same time, one at a
time per site, while the review of the next candidate goes on.

A rejected book that you [approve](web-ui.md) goes back into the run that rejected it: no duplicate check, the same
folder, and it counts for that run.

A slow site cannot take the whole quota: while `download.max_queued_chapters_per_site` chapters (default 3000)
already wait on a site, the run takes no more books from it.

A category is done when its quota of books has been downloaded. If the sites run out of candidates first, the
summary says `found 2 of 5` and names the main reasons for the rejections.

## Duplicates

The same novel sits on several sites, sometimes under another title. Each candidate is compared with every novel
in the database, whatever its state: in the inbox, read, discarded or rejected.

- The same URL is a duplicate.
- The same title and author is a duplicate. Titles are compared with their alternative names, ignoring case and
  punctuation.
- A similar title, at least `dedup.fuzzy_title_min` (default 92 of 100), with the same author is a duplicate.
- A title similar from `dedup.ask_from` (default 80), or a similar synopsis, is a possible duplicate. The book is
  held and shown on the **Possible duplicates** screen, where you answer "same book" or "different book". Your
  answer is remembered. A book that only looks like a rejected one is not asked about.

When one run finds the same novel on several sites, it keeps one copy: the one from the site it holds the fewest
books from, so downloads spread over the sites. A copy with under 90% of the other's chapters never wins. On equal
counts the site with the better `preferred` rank wins, then the copy with more chapters.

To make books you already have count, register them with
[`novel-review import-library`](cli.md#import-library).
