"""Command line: discover, add, review, run, status, serve, import-library, calibrate."""
from __future__ import annotations

import argparse
import logging
import os
import sys
from collections import Counter
from logging.handlers import RotatingFileHandler
from pathlib import Path

import yaml

from . import discovery
from .adding import adapter_for, queue_url, store
from .config import ConfigError, add_categories, load_config
from .dedup import normalize_url
from .engine import EngineError
from .filters import Candidate, stage1, uncovered_labels
from .library import LibraryError
from .state import State

_store, _adapter_for = store, adapter_for
log = logging.getLogger(__name__)


def setup_logging(db: str) -> Path:
    """Log to novel_review.log next to the database (5 MB, three old files kept)."""
    path = Path(db).resolve().with_name("novel_review.log")
    logger = logging.getLogger("novel_review")
    logger.setLevel(logging.INFO)
    if not any(isinstance(h, RotatingFileHandler) and h.baseFilename == str(path)
               for h in logger.handlers):
        handler = RotatingFileHandler(path, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logger.addHandler(handler)
    return path


# labels left out of the automatic categories: explicit content, as in the exclude rules
EXPLICIT = {"adult", "smut", "lolicon", "hentai", "ecchi", "harem", "yaoi", "yuri", "shounen ai",
            "shoujo ai", "erotica", "pornographic", "fetish", "milf", "netorare/ntr", "gore"}


def _add_new(config_path: str, labels: list[dict], add: bool = True) -> None:
    """New genres and tags found while browsing become categories of the config."""
    todo = [e["label"] for e in labels if e["label"].lower() not in EXPLICIT]
    if not add:
        if todo:
            print(f"\n{len(todo)} new genres or tags found; run again with --add to add them as categories")
        return
    added = add_categories(config_path, todo) if todo else []
    if added:
        print(f"\nadded {len(added)} categories from new genres and tags: {', '.join(added)}")


def cmd_discover(args, cfg) -> int:
    cat = cfg.categories.get(args.category)
    if cat is None:
        print(f"unknown category {args.category!r}; known: {', '.join(cfg.categories)}")
        return 2
    sites = [(h, s) for h, s in cfg.sites.items() if s.adapter]
    if args.site:
        sites = [x for x in sites if x[0] == args.site]
    seen: list[Candidate] = []
    with State(args.db) as state:
        for host, site in sites:
            print(f"== {host} ({site.adapter}) genres: {', '.join(cat.genres) or 'most-popular'}")
            for c in discovery.discover(host, site.adapter, cat.genres, pages=args.pages,
                                        limit=args.limit, free_only=site.free_only,
                                        rate_limit=site.rate_limit):
                _store(state, c)
                seen.append(c)
                verdict = stage1(c, cfg)
                rating = f"{c.rating}/{c.rating_scale:g} ({c.votes} votes)" if c.rating else "no rating"
                flag = "ok" if verdict.passed else "reject: " + "; ".join(verdict.reasons)
                print(f"{c.title} | {rating} | {', '.join(c.genres)} | {c.chapters} ch | {flag}")
    _add_new(args.config, uncovered_labels(seen, cfg), add=args.add)
    return 0


def cmd_labels(args, cfg) -> int:
    with State(args.db) as state:
        rows = uncovered_labels((Candidate.from_row(r) for r in state.all_novels()), cfg)
    if not rows:
        print("every genre and tag seen so far is in a category or an exclude rule")
    for e in rows:
        print(f"{e['kind']:5} {e['label']} | {e['novels']} novels | {', '.join(sorted(e['sites']))}")
    if args.add:
        _add_new(args.config, rows)
    return 0


def cmd_add(args, cfg) -> int:
    with State(args.db) as state:
        nid, c = queue_url(state, cfg, args.url)
    print(f"queued #{nid}: {c.title}")
    return 0


def _needs_ai(reviewer) -> bool:
    """True, after saying so, when there is no API key for a command that is only about the AI."""
    from .ai_review import NO_KEY
    if getattr(reviewer, "available", True):
        return False
    print(NO_KEY)
    return True


def cmd_calibrate(args, cfg) -> int:

    from . import calibrate, runner
    try:
        entries = calibrate.load_set(args.file, cfg)
    except (OSError, calibrate.CalibrationError) as e:
        print(f"calibration file: {e}")
        return 2
    if not entries:
        print("the calibration file has no novels yet; add about 20 good and 20 bad ones")
        return 2
    with State(args.db) as state:
        reviewer = _reviewer(state, cfg)
        if _needs_ai(reviewer):
            return 2
        results = calibrate.run_calibration(state, cfg, entries, reviewer,
                                            sample_fn=runner.sample_novel, force=args.force)
    print(calibrate.report(results, cfg))
    return 0


def watch_parent(stream, on_gone) -> None:
    """Block until `stream` hits EOF (or breaks), then call on_gone: the parent has exited."""
    if stream is None:  # a windowed build has no stdin; we cannot tell, so keep serving
        log.warning("--exit-with-parent: there is no stdin, so the server will not stop by itself "
                    "when its parent exits")
        return
    try:
        while stream.read(4096):
            pass
    except (OSError, ValueError):
        pass
    on_gone()


def cmd_serve(args, cfg) -> int:
    loopback = args.host in ("127.0.0.1", "localhost", "::1")
    if not loopback and not getattr(args, "allow_remote", False):
        print(f"refusing to serve on non-loopback host {args.host!r} without --allow-remote; "
              "the web UI has no authentication")
        return 2
    import uvicorn

    from . import runner
    from .config import language_configs
    from .web import create_app
    # every language has its own run lock and its own runs: look after each
    cfgs = [cfg, *(c for c in language_configs(args.config).values() if c.language != cfg.language)] \
        if cfg is not None else []
    with State(args.db) as state:
        for c in cfgs:
            runner.recover_interrupted(state, c)
    if not loopback:
        print(f"warning: serving on {args.host} with no password; anyone who can reach this "
              "machine can start runs, change the config and delete files")
    app = create_app(args.db, args.config,
                     allowed_hosts=["127.0.0.1", "localhost", "[::1]"] if loopback else None)
    if not getattr(args, "exit_with_parent", False):
        uvicorn.run(app, host=args.host, port=args.port)
        return 0
    import threading
    # the shell kills us 5 s after closing stdin; finish first even with a request in flight
    server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port,
                                           timeout_graceful_shutdown=3))

    def stop() -> None:
        server.should_exit = True

    threading.Thread(target=watch_parent, args=(sys.stdin, stop), daemon=True).start()
    server.run()
    if cfgs:
        # A run on a thread of this process dies with it; do not leave its lock and 'running' row.
        with State(args.db) as state:
            for c in cfgs:
                runner.release_on_exit(state, c)
    return 0


def cmd_review(args, cfg) -> int:

    from . import pipeline, runner
    if args.category not in cfg.categories:
        print(f"unknown category {args.category!r}; known: {', '.join(cfg.categories)}")
        return 2
    with State(args.db) as state:
        row = state.find_by_url(normalize_url(args.url))
        if row is None:
            print("unknown URL; queue it first with `novel-review add URL`")
            return 2
        reviewer = _reviewer(state, cfg)
        if _needs_ai(reviewer):
            return 2
        # a fresh review: clear any stale stage rows or pending batch entry first
        state.clear_stages(row["id"])
        state.drop_pending(row["id"])
        # the run's sampler: the Russian sites are sampled natively, not through lncrawl
        out = pipeline.review_novel(state, row["id"], args.category, cfg,
                                    reviewer, sample_fn=runner.sample_novel)
        print(f"{row['title']}: {out} ({state.get_novel(row['id'])['reason']})")
    return 0


def cmd_run(args, cfg) -> int:

    from . import runner
    if not cfg.download.library_dir:
        print("download.library_dir is not set in config.yaml")
        return 2
    quotas = dict(cfg.default_quota)
    shared: list[str] = []
    if args.want:
        quotas = {}
        for w in args.want:
            cat, eq, n = w.partition("=")
            if args.total and not eq:
                shared.append(cat)
                continue
            if not n.isdigit():
                print(f"--want expects category=number, or just a category together with --total, got {w!r}")
                return 2
            quotas[cat] = int(n)
    elif args.total:
        quotas, shared = {}, list(cfg.default_quota)
    if args.total is not None:
        try:
            quotas = runner.share_out(args.total, quotas, dict.fromkeys(shared, 0))
        except ValueError as e:
            print(e)
            return 2
    with State(args.db) as state:
        try:
            summary = runner.run(state, cfg, quotas, _reviewer(state, cfg),
                                sites=args.site or None, batch_name=args.name or "", shared=shared)
        except (runner.RunLocked, ValueError) as e:
            print(e)
            return 2
        run = state.get_run(summary.run_id)
    print(summary.text())
    log.info("run #%s %s\n%s", run["id"], run["status"], summary.text())
    return 1 if run["status"] == "failed" else 0


def cmd_status(args, cfg) -> int:
    from . import runner
    with State(args.db) as state:
        runner.recover_interrupted(state, cfg)
        # the latest run of this config's language (an English and a Russian run can both exist)
        row = next(({"id": rid} for (rid,) in state.db.execute("SELECT id FROM runs ORDER BY id DESC")
                    if runner.run_language(state, rid, [cfg]) == cfg.language), None)
        if row is None:
            print("no runs yet")
        else:
            run = state.get_run(row["id"])
            print(f"run #{run['id']}: {run['status']}, started {run['started']}"
                  + (f", finished {run['finished']}" if run["finished"] else ""))
            for cat, (got, wanted) in state.quota_status(run["id"]).items():
                print(f"  {cat}: {got} / {wanted}")
        counts = Counter(n["state"] for n in state.all_novels())
        waiting = state.pending_count()
    print("novels: " + (", ".join(f"{s} {n}" for s, n in sorted(counts.items())) or "none"))
    print(f"inbox: {counts.get('inbox', 0)} waiting for your review")
    if waiting:
        print(f"{waiting} borderline novels waiting for the second-opinion batch "
              "(applied at the start of the next run)")
    return 0


def _reviewer(state, cfg):
    """The AI reviewer, with your own rules (from rejected books and the My rules page) added."""
    from .ai_review import Reviewer, make_client
    from .openrouter import client_for
    return Reviewer(make_client(), cfg,
                    state.active_rules(),
                    free_client=client_for(cfg))


def cmd_compare_screen(args, cfg) -> int:
    """Run a free OpenRouter model over the synopses Haiku has already screened and compare."""
    from . import compare_screen
    from .ai_review import Reviewer
    from .openrouter import KEY_VAR, OpenRouterClient
    model = args.model or cfg.review.free_screen_model
    if not model:
        print("name a model with --model, or set review.free_screen_model in the config")
        return 2
    if cfg.language != "en":
        print("the free screen model is for English runs only")
        return 2
    if not os.environ.get(KEY_VAR):
        print(f"set {KEY_VAR} (an OpenRouter key) first")
        return 2
    with State(args.db) as state:
        reviewer = Reviewer(None, cfg, state.active_rules(),
                            free_client=OpenRouterClient(cooldown=0))
        pairs = compare_screen.compare(
            state, cfg, lambda t, s, c: reviewer.screen_free(t, s, c, model), args.limit,
            args.category, progress=lambda i, n: print(f"\r{i}/{n} screened", end="", flush=True))
    print()
    print(compare_screen.report(pairs, model))
    print(reviewer.usage_text())
    return 0


def cmd_progress(args, cfg) -> int:
    """Current state of the latest run: accepted and rejected books with scores, download progress."""
    from . import progress
    if args.every:
        return progress.watch(args.db, args.every, cfg=cfg)
    with State(args.db) as state:
        print(progress.format_report(progress.snapshot(
            state, language=getattr(cfg, "language", None), cfgs=[cfg] if cfg else [])))
    return 0


def cmd_migrate_library(args, cfg) -> int:
    """Move the books of the old flat library (one _inbox, _read, _discarded and shelf folders for both
    languages) into the folder per language. Shows the list; moves only with --apply."""
    from . import library
    from .config import LANGUAGES
    if not cfg.download.library_dir:
        print("download.library_dir is not set in config.yaml")
        return 2
    with State(args.db) as state:
        plan = library.plan_legacy_move(state, cfg, LANGUAGES)
        if not plan:
            print("nothing to move: no book is in the old layout")
            return 0
        root = Path(cfg.download.library_dir)
        for e in plan:
            dst = f"SKIPPED ({e['skip']})" if e["skip"] else str(e["dst_dir"].relative_to(root))
            print(f"[{e['lang']}] {e['title'][:60]}: {e['src'].relative_to(root)} -> {dst}")
        todo = sum(1 for e in plan if not e["skip"])
        if not args.apply:
            print(f"\n{todo} books would move (inbox books into a 'legacy' batch). "
                  "Nothing was changed; run again with --apply to move them.")
            return 0
        moved, skipped = library.apply_legacy_move(state, cfg, plan)
    print(f"\nmoved {moved}, skipped {skipped}")
    return 0


def cmd_import_library(args, cfg) -> int:
    from . import library
    with State(args.db) as state:
        imported, skipped = library.import_library(state, cfg, args.dir)
    print(f"imported {imported}, skipped {skipped}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="novel-review")
    p.add_argument("--config", default="config.yaml")
    p.add_argument("--db", default="novel_review.db")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("discover", help="list candidates for a category")
    d.add_argument("--category", required=True)
    d.add_argument("--site")
    d.add_argument("--pages", type=int, default=1)
    d.add_argument("--limit", type=int, default=10)
    d.add_argument("--add", action="store_true", help="add new genres and tags to the config as categories")
    d.set_defaults(fn=cmd_discover)
    lb = sub.add_parser("labels", help="genres and tags seen on stored novels that no category covers")
    lb.add_argument("--add", action="store_true", help="add them to the config as categories")
    lb.set_defaults(fn=cmd_labels)
    a = sub.add_parser("add", help="queue any lncrawl-supported novel URL")
    a.add_argument("url")
    a.set_defaults(fn=cmd_add)
    sv = sub.add_parser("serve", help="start the review web UI")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)
    sv.add_argument("--allow-remote", action="store_true",
                    help="allow binding to a non-loopback host (unsafe: no authentication)")
    sv.add_argument("--exit-with-parent", action="store_true",
                    help="exit when stdin closes (for the desktop shell)")
    sv.set_defaults(fn=cmd_serve)
    r = sub.add_parser("review", help="run stages 1-5 on a queued URL (needs ANTHROPIC_API_KEY)")
    r.add_argument("url")
    r.add_argument("--category", required=True)
    r.set_defaults(fn=cmd_review)
    ru = sub.add_parser("run", help="fill category quotas: review, then download (without ANTHROPIC_API_KEY: no AI review)")
    ru.add_argument("--want", action="append", metavar="CATEGORY=N",
                    help="quota per category (repeatable); default: default_quota from config")
    ru.add_argument("--total", type=int, metavar="N",
                    help="books in all: categories given to --want without a number share what the others leave")
    ru.add_argument("--site", action="append", metavar="HOST",
                    help="only discover on this host (repeatable); also skips keyword search")
    ru.add_argument("--name", help="name for this batch (default: the date and the categories)")
    ru.set_defaults(fn=cmd_run)
    ml = sub.add_parser("migrate-library", help="move the old flat library into a folder per language "
                        "(shows the list; --apply moves the files)")
    ml.add_argument("--apply", action="store_true", help="really move the files")
    ml.set_defaults(fn=cmd_migrate_library)
    im = sub.add_parser("import-library", help="register existing EPUBs so they count as duplicates")
    im.add_argument("dir")
    im.set_defaults(fn=cmd_import_library)
    stt = sub.add_parser("status", help="latest run, novels per state and inbox size")
    stt.set_defaults(fn=cmd_status)
    pg = sub.add_parser("progress", help="the latest run now: accepted and rejected books, scores, download progress")
    pg.add_argument("--every", type=float, default=0, metavar="SECONDS",
                    help="repeat every N seconds until the run ends (default: once)")
    pg.set_defaults(fn=cmd_progress)
    cs = sub.add_parser("compare-screen", help="compare a free OpenRouter model with the stored Haiku "
                        "synopsis screens (needs OPENROUTER_API_KEY; no Anthropic calls)")
    cs.add_argument("--model", help="OpenRouter model id (default: review.free_screen_model)")
    cs.add_argument("--limit", type=int, default=50, help="how many stored screens to compare")
    cs.add_argument("--category", help="screen all as this category (default: the book's own)")
    cs.set_defaults(fn=cmd_compare_screen)
    k = sub.add_parser("calibrate", help="compare the AI with your verdicts on a calibration set")
    k.add_argument("file", nargs="?", default="calibration/calibration.yaml")
    k.add_argument("--force", action="store_true", help="re-review entries that already have scores")
    k.set_defaults(fn=cmd_calibrate)
    args = p.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"{args.config}:\n{e}")
        return 2
    except yaml.YAMLError as e:
        print(f"{args.config}: invalid YAML: {e}")
        return 2
    except FileNotFoundError as e:
        if args.cmd != "serve":
            print(f"cannot read config {args.config}: {e}")
            return 2
        cfg = None  # the web UI starts without a config so it can be set up there
    except OSError as e:
        print(f"cannot read config {args.config}: {e}")
        return 2
    if args.cmd in ("run", "serve"):
        setup_logging(args.db)
    try:
        return args.fn(args, cfg)
    except LibraryError as e:
        print(e)
        return 2
    except EngineError as e:
        print(e)
        return 1
    except RuntimeError as e:
        from .ai_review import AIFatal  # here, so that a command without AI does not load it
        if not isinstance(e, AIFatal):
            raise
        print(e)   # a rejected key, or no credit left
        return 2


if __name__ == "__main__":
    sys.exit(main())
