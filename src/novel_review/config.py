"""Load and validate config.yaml (PLAN section 4)."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

CRITERIA = ("category_fit", "prose", "grammar_translation", "pacing", "characters", "originality")
LANGUAGES = ("en", "ru")   # the languages the text checks and AI prompts know
ADAPTERS = (
    "novelfull", "freewebnovel", "readnovelfull", "novelcool", "authortoday",
    "litmarket", "litnet", "fanfics", "ficbook", "fb2top", "novelfullnet", "madara",
    "flibusta", "lixnov",
)  # the site layouts in discovery.LAYOUTS


class ConfigError(ValueError):
    """Raised with all problems found, one per line."""


@dataclass
class Category:
    name: str
    genres: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    describe: str = ""


@dataclass
class Exclude:
    genres: list[str] = field(default_factory=list)
    authors: list[str] = field(default_factory=list)
    urls: list[str] = field(default_factory=list)
    title_regex: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    rules: list[str] = field(default_factory=list)


@dataclass
class Filters:
    min_chapters: int = 0
    status: list[str] = field(default_factory=lambda: ["completed", "ongoing"])
    max_months_since_update: int | None = None
    min_bayesian_rating: float = 0.0
    # genre/tag (any case) -> stricter minimum rating; a novel with a rating below it, or none, is out
    min_rating_by_genre: dict[str, float] = field(default_factory=dict)
    vote_prior: float = 50
    default_site_mean: float = 7.0
    reject_mtl: bool = True


@dataclass
class Review:
    sample: dict[str, int] = field(default_factory=lambda: {"first": 3, "last": 1})
    weights: dict[str, float] = field(default_factory=dict)
    accept_at: float = 7.0
    reject_at: float = 5.0
    screen_model: str = "claude-haiku-5-5"
    borderline_model: str = "claude-opus-5-5"
    # an OpenRouter model (e.g. a ":free" one) for the stage 2 synopsis screen; "" = use screen_model.
    # Only English configs use it; needs OPENROUTER_API_KEY, and falls back to screen_model on trouble.
    free_screen_model: str = ""
    use_batches: bool = True


@dataclass
class Site:
    adapter: str | None = None
    preferred: int | None = None
    rate_limit: float | None = None
    free_only: bool = False
    enabled: bool = True     # false: no run uses the site, and its settings are kept


@dataclass
class Dedup:
    fuzzy_title_min: float = 92
    ask_below: float = 92
    ask_from: float = 80


@dataclass
class Download:
    format: str = "epub"
    library_dir: str = ""
    # A run stops taking more books from a site while this many chapters already wait there (a
    # book is always allowed on an idle site). A slow site then cannot fill the whole quota and
    # stretch the run over hours. 0 turns the limit off.
    max_queued_chapters_per_site: int = 3000


@dataclass
class Search:
    enabled: bool = False
    sources_limit: int = 15   # lncrawl --concurrency: how many sources are searched at once
    per_query_limit: int = 5  # lncrawl --limit: results kept per keyword


@dataclass
class UI:
    show_inbox: bool = False


@dataclass
class Config:
    categories: dict[str, Category]
    exclude: Exclude
    filters: Filters
    review: Review
    sites: dict[str, Site]
    default_quota: dict[str, int]
    dedup: Dedup
    download: Download
    search: Search = field(default_factory=Search)
    ui: UI = field(default_factory=UI)
    lncrawl_index: str = ""  # optional path to lncrawl's sources/_index.json
    language: str = "en"     # language of the books this config looks for (config.ru.yaml: ru)
    off_sites: dict[str, Site] = field(default_factory=dict)   # the sites with `enabled: false`


def _num(errors: list[str], where: str, value: Any, lo: float, hi: float | None = None) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        errors.append(f"{where}: must be a number")
    elif value < lo or (hi is not None and value > hi):
        errors.append(f"{where}: must be between {lo} and {hi if hi is not None else 'infinity'}")


def errors_for(errors: list[str], where: str) -> list[str]:
    return [e for e in errors if e.startswith(where)]


def _str_list(errors: list[str], where: str, value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        errors.append(f"{where}: must be a list of strings")
        return []
    return value


def _section(errors: list[str], raw: dict, name: str) -> dict:
    value = raw.get(name)
    if value is None:
        return {}
    if not isinstance(value, dict):
        errors.append(f"{name}: must be a mapping")
        return {}
    return value


def _unknown(errors: list[str], where: str, data: dict, allowed: set[str]) -> None:
    for key in data.keys() - allowed:
        errors.append(f"{where}: unknown key '{key}'")


def _build(cls, data: dict):
    """Build a dataclass from the keys it knows (unknown ones are reported separately)."""
    return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


def parse_config(raw: Any) -> Config:
    """Validate a parsed YAML mapping and build a Config; raise ConfigError on problems."""
    errors: list[str] = []
    if not isinstance(raw, dict):
        raise ConfigError("config must be a YAML mapping")
    _unknown(errors, "config", raw, set(Config.__dataclass_fields__))

    categories: dict[str, Category] = {}
    for name, c in _section(errors, raw, "categories").items():
        c = c or {}
        if not isinstance(c, dict):
            errors.append(f"categories.{name}: must be a mapping")
            continue
        _unknown(errors, f"categories.{name}", c, {"genres", "keywords", "describe"})
        cat = Category(
            str(name),
            _str_list(errors, f"categories.{name}.genres", c.get("genres")),
            _str_list(errors, f"categories.{name}.keywords", c.get("keywords")),
            str(c.get("describe") or ""),
        )
        if not cat.genres and not cat.keywords:
            errors.append(f"categories.{name}: needs at least one genre or keyword")
        categories[cat.name] = cat
    if not categories:
        errors.append("categories: at least one category is required")

    ex = _section(errors, raw, "exclude")
    _unknown(errors, "exclude", ex, set(Exclude.__dataclass_fields__))
    exclude = Exclude(**{k: _str_list(errors, f"exclude.{k}", ex.get(k)) for k in
                         Exclude.__dataclass_fields__})
    for pat in exclude.title_regex:
        try:
            re.compile(pat)
        except re.error as e:
            errors.append(f"exclude.title_regex: bad pattern {pat!r}: {e}")

    fl = _section(errors, raw, "filters")
    _unknown(errors, "filters", fl, set(Filters.__dataclass_fields__))
    filters = _build(Filters, fl)
    _num(errors, "filters.min_chapters", filters.min_chapters, 0)
    _num(errors, "filters.min_bayesian_rating", filters.min_bayesian_rating, 0, 10)
    _num(errors, "filters.vote_prior", filters.vote_prior, 0)
    _num(errors, "filters.default_site_mean", filters.default_site_mean, 0, 10)
    if filters.max_months_since_update is not None:
        _num(errors, "filters.max_months_since_update", filters.max_months_since_update, 0)
    if (not isinstance(filters.status, list) or not filters.status
            or set(filters.status) - {"completed", "ongoing"}):
        errors.append("filters.status: must be a non-empty list of completed/ongoing")
    if not isinstance(filters.reject_mtl, bool):
        errors.append("filters.reject_mtl: must be true or false")
    if not isinstance(filters.min_rating_by_genre, dict):
        errors.append("filters.min_rating_by_genre: must be a mapping")
    else:
        for genre, need in filters.min_rating_by_genre.items():
            _num(errors, f"filters.min_rating_by_genre.{genre}", need, 0, 10)

    rv = _section(errors, raw, "review")
    _unknown(errors, "review", rv, set(Review.__dataclass_fields__))
    review = _build(Review, rv)
    _num(errors, "review.accept_at", review.accept_at, 0, 10)
    _num(errors, "review.reject_at", review.reject_at, 0, 10)
    if (isinstance(review.accept_at, (int, float)) and isinstance(review.reject_at, (int, float))
            and review.reject_at > review.accept_at):
        errors.append("review: reject_at must not exceed accept_at")
    if not isinstance(review.weights, dict):
        errors.append("review.weights: must be a mapping")
    else:
        for k, w in review.weights.items():
            if k not in CRITERIA:
                errors.append(f"review.weights: unknown criterion '{k}' (known: {', '.join(CRITERIA)})")
            else:
                _num(errors, f"review.weights.{k}", w, 0)
        if not errors_for(errors, "review.weights") and sum(
                review.weights.get(k, 1.0) for k in CRITERIA) <= 0:
            errors.append("review.weights: the weights of the criteria must add up to more than 0")
    if not isinstance(review.sample, dict) or not all(
            isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in review.sample.values()):
        errors.append("review.sample: must map first/last to non-negative integers")
    else:
        _unknown(errors, "review.sample", review.sample, {"first", "last"})
        if not review.sample.get("first", 3) and not review.sample.get("last", 1):
            errors.append("review.sample: first and last cannot both be 0")
    for k in ("screen_model", "borderline_model"):
        v = getattr(review, k)
        if not isinstance(v, str) or not v.strip():
            errors.append(f"review.{k}: must be a model name")
    if not isinstance(review.free_screen_model, str):
        errors.append("review.free_screen_model: must be a model name, or empty for none")
    if not isinstance(review.use_batches, bool):
        errors.append("review.use_batches: must be true or false")

    sites: dict[str, Site] = {}
    for host, s in _section(errors, raw, "sites").items():
        s = s or {}
        if not isinstance(s, dict):
            errors.append(f"sites.{host}: must be a mapping")
            continue
        _unknown(errors, f"sites.{host}", s, set(Site.__dataclass_fields__))
        sites[str(host).lower()] = _build(Site, s)
        if s.get("adapter") is not None and s["adapter"] not in ADAPTERS:
            errors.append(f"sites.{host}.adapter: unknown adapter '{s['adapter']}' "
                          f"(known: {', '.join(ADAPTERS)})")
        if s.get("preferred") is not None:
            _num(errors, f"sites.{host}.preferred", s["preferred"], 1)
        if s.get("rate_limit") is not None:
            _num(errors, f"sites.{host}.rate_limit", s["rate_limit"], 0.0001)
        if "free_only" in s and not isinstance(s["free_only"], bool):
            errors.append(f"sites.{host}.free_only: must be true or false")
        if not isinstance(s.get("enabled", True), bool):
            errors.append(f"sites.{host}.enabled: must be true or false")

    quota = _section(errors, raw, "default_quota")
    for name, n in quota.items():
        if name not in categories:
            errors.append(f"default_quota.{name}: not a defined category")
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            errors.append(f"default_quota.{name}: must be a non-negative integer")

    dd = _section(errors, raw, "dedup")
    _unknown(errors, "dedup", dd, set(Dedup.__dataclass_fields__))
    dedup = _build(Dedup, dd)
    for k in Dedup.__dataclass_fields__:
        _num(errors, f"dedup.{k}", getattr(dedup, k), 0, 100)
    nums = [dedup.ask_from, dedup.ask_below, dedup.fuzzy_title_min]
    if (all(isinstance(n, (int, float)) for n in nums)
            and not dedup.ask_from <= dedup.ask_below <= dedup.fuzzy_title_min):
        errors.append("dedup: need ask_from <= ask_below <= fuzzy_title_min")

    dl = _section(errors, raw, "download")
    _unknown(errors, "download", dl, set(Download.__dataclass_fields__))
    download = _build(Download, dl)
    mq = download.max_queued_chapters_per_site
    if isinstance(mq, bool) or not isinstance(mq, int) or mq < 0:
        errors.append("download.max_queued_chapters_per_site: must be 0 (no limit) or a positive integer")
    if download.format != "epub":
        errors.append("download.format: only 'epub' is supported")

    sr = _section(errors, raw, "search")
    _unknown(errors, "search", sr, set(Search.__dataclass_fields__))
    search = _build(Search, sr)
    if not isinstance(search.enabled, bool):
        errors.append("search.enabled: must be true or false")
    for k in ("sources_limit", "per_query_limit"):
        v = getattr(search, k)
        if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 25:
            errors.append(f"search.{k}: must be an integer between 1 and 25")

    ui_raw = _section(errors, raw, "ui")
    _unknown(errors, "ui", ui_raw, set(UI.__dataclass_fields__))
    ui = _build(UI, ui_raw)
    if not isinstance(ui.show_inbox, bool):
        errors.append("ui.show_inbox: must be true or false")

    lncrawl_index = raw.get("lncrawl_index") or ""
    if not isinstance(lncrawl_index, str):
        errors.append("lncrawl_index: must be a path string")
        lncrawl_index = ""

    language = raw.get("language") or "en"
    if language not in LANGUAGES:
        errors.append(f"language: must be one of {', '.join(LANGUAGES)}")
        language = "en"

    if errors:
        raise ConfigError("\n".join(errors))
    return Config(categories, exclude, filters, review, {h: s for h, s in sites.items() if s.enabled}, dict(quota), dedup, download,
                  off_sites={h: s for h, s in sites.items() if not s.enabled}, search=search, ui=ui, lncrawl_index=lncrawl_index, language=language)


def load_config(path: str | Path = "config.yaml") -> Config:
    with open(path, encoding="utf-8") as f:
        return parse_config(yaml.safe_load(f))


def language_configs(path: str | Path = "config.yaml") -> dict[str, Config]:
    """The configs next to each other by language: the given one, plus `config.<language>.yaml` in
    its folder (config.ru.yaml). One that cannot be loaded is left out."""
    path = Path(path)
    found: dict[str, Config] = {}
    candidates = [path] + [path.with_name(f"config.{lang}.yaml") for lang in LANGUAGES]
    for p in candidates:
        if p.is_file() and (p == path or p.resolve() != path.resolve()):
            try:
                c = load_config(p)
            except (OSError, ConfigError, yaml.YAMLError):
                continue
            found.setdefault(c.language, c)
    return found


def add_categories(path: str | Path, labels: list[str]) -> list[str]:
    """Append a category for each genre or tag label (name: its slug, genres: [label]) to the
    categories section of the config file, keeping its comments and line endings. A label whose
    slug is already a category is skipped. The result is checked before it is written. Returns
    the names added."""
    with open(path, encoding="utf-8", newline="") as f:
        text = f.read()
    nl = "\r\n" if "\r\n" in text else "\n"
    existing = set((yaml.safe_load(text) or {}).get("categories") or {})
    new: dict[str, str] = {}
    for label in labels:
        name = re.sub(r"[^\w]+", "-", label.casefold()).strip("-_")
        if name and name not in existing and name not in new:
            new[name] = label
    if not new:
        return []
    block = "".join(f"  {n}:{nl}    genres: [{json.dumps(label)}]{nl}"
                    f"    describe: {json.dumps(f'Novels labelled {label} on the sites.')}{nl}"
                    for n, label in new.items())
    lines = text.splitlines(keepends=True)
    start = next(i for i, ln in enumerate(lines) if ln.startswith("categories:"))
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"\S", lines[i])), len(lines))
    while end > start + 1 and not lines[end - 1].strip():   # keep the blank line before the next section
        end -= 1
    lines[end:end] = [block]
    out = "".join(lines)
    parse_config(yaml.safe_load(out))                        # raises ConfigError, nothing is written
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(out)
    return list(new)


def update_ui_yaml(text: str, show_inbox: bool) -> str:
    """Update or insert `ui.show_inbox` in a YAML config text while preserving comments and line endings."""
    nl = "\r\n" if "\r\n" in text else "\n"
    val = "true" if show_inbox else "false"
    lines = text.splitlines(keepends=True)
    start = next((i for i, ln in enumerate(lines) if re.match(r"^ui\s*:", ln)), None)
    if start is None:
        out = text
        if out and not out.endswith(("\n", "\r\n")):
            out += nl
        return out + f"{nl}ui:{nl}  show_inbox: {val}{nl}"

    header = lines[start].rstrip("\r\n")
    rest = header.split(":", 1)[1].strip()
    if rest and not rest.startswith("#"):
        # Inline mapping (e.g. `ui: {show_inbox: false}` or `ui: {}`)
        comment = ""
        m_comment = re.search(r"(\s+#.*)$", header)
        if m_comment:
            comment = m_comment.group(1)
        parsed = yaml.safe_load(text)
        ui_map = parsed.get("ui") if isinstance(parsed, dict) and isinstance(parsed.get("ui"), dict) else {}
        updated = dict(ui_map)
        updated["show_inbox"] = bool(show_inbox)
        block = [f"ui:{comment}{nl}"] + [
            f"  {k}: {json.dumps(v) if not isinstance(v, bool) else ('true' if v else 'false')}{nl}"
            for k, v in updated.items()
        ]
        lines[start:start + 1] = block
        return "".join(lines)

    end = next((i for i in range(start + 1, len(lines)) if re.match(r"\S", lines[i])), len(lines))
    for i in range(start + 1, end):
        m = re.match(r"^(\s+show_inbox\s*:\s*)([^#\r\n]*?)(\s*(?:#.*)?)(?:\r?\n)?$", lines[i])
        if m:
            line_nl = "\r\n" if lines[i].endswith("\r\n") else ("\n" if lines[i].endswith("\n") else "")
            lines[i] = f"{m.group(1)}{val}{m.group(3)}{line_nl}"
            return "".join(lines)

    lines[start] = header + nl
    lines.insert(start + 1, f"  show_inbox: {val}{nl}")
    return "".join(lines)


def _sites_block(lines: list[str]) -> tuple[int, int]:
    """First line after `sites:` and the line after the section's last entry."""
    start = next((i for i, ln in enumerate(lines) if re.match(r"^sites\s*:\s*(#.*)?$", ln.rstrip())), None)
    if start is None:
        raise ConfigError("the `sites:` section is missing, or written on one line: change it in the text below")
    end = last = start + 1
    while end < len(lines) and (not lines[end].strip() or lines[end][0] in " \t#"):
        end += 1
        if lines[end - 1][:1] in " \t" and not lines[end - 1].lstrip().startswith("#") and lines[end - 1].strip():
            last = end
    return start + 1, last


def set_site_enabled(text: str, host: str, enabled: bool) -> str:
    """Switch one site of a YAML config on or off, keeping comments and everything else."""
    lines = text.splitlines(keepends=True)
    first, end = _sites_block(lines)
    entry = re.compile(rf"""^(\s+)["']?{re.escape(host)}["']?\s*:(.*?)(\r?\n)?$""", re.IGNORECASE)
    at = next((i for i in range(first, end) if entry.match(lines[i])), None)
    if at is None:
        raise ConfigError(f"{host} is not in the `sites:` section")
    indent, rest, nl = entry.match(lines[at]).groups()
    nl, value = nl or "\n", "true" if enabled else "false"
    if "{" in rest:
        if re.search(r"\benabled\s*:", rest):
            rest = re.sub(r"\benabled\s*:\s*[^,}\s]+", f"enabled: {value}", rest, count=1)
        else:
            rest = re.sub(r"\s*}", ("" if re.search(r"{\s*}", rest) else ", ") + f"enabled: {value}}}", rest, count=1)
        head = lines[at][:lines[at].index(":", len(indent) + len(host)) + 1]
        lines[at] = head + rest + nl
        return "".join(lines)
    child = at + 1
    while child < end and (not lines[child].strip() or len(lines[child]) - len(lines[child].lstrip()) > len(indent)):
        if re.match(r"\s+enabled\s*:", lines[child]):
            lines[child] = re.sub(r"(enabled\s*:\s*)[^\s#]+", rf"\g<1>{value}", lines[child])
            return "".join(lines)
        child += 1
    lines.insert(at + 1, f"{indent}  enabled: {value}{nl}")
    return "".join(lines)


def add_site(text: str, host: str, adapter: str) -> str:
    """Add a site after the last one of a YAML config."""
    if adapter not in ADAPTERS or not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", host):
        raise ConfigError(f"not a site that can be added: {host}")
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    first, end = _sites_block(lines)
    model = next((m.group(1) for ln in lines[first:end] if (m := re.match(r"^(\s+)[^\s#]", ln))), "  ")
    if lines and not lines[end - 1].endswith("\n"):
        lines[end - 1] += nl
    lines.insert(end, f"{model}{host}: {{adapter: {adapter}}}{nl}")
    return "".join(lines)
