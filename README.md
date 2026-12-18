# novel-review

A Python tool that runs unattended, finds novels on chosen sites that match chosen categories,
rejects unwanted ones, judges quality with AI **before** downloading, and downloads only the
ones that pass, as EPUB.

**Status:** early development (0.5.0). All six build phases from the plan are coded and tested
offline; real runs still need an `ANTHROPIC_API_KEY`, `lightnovel-crawler` on PATH and a `library_dir`
in `config.yaml`.
See [PLAN.md](https://github.com/pavlovt/novel-review/blob/main/PLAN.md).

## Licence

MIT
