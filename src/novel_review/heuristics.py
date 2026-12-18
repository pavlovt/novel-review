"""Stage 4: free local text checks on the sample chapters."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from langdetect import DetectorFactory, LangDetectException, detect

DetectorFactory.seed = 0

CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
WORD_RE = re.compile(r"[A-Za-z']+")
SENT_RE = re.compile(r"(?<=[.!?])\s+")
JUNK_RES = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"https?://",
        r"\bwww\.\S+\.\w{2,}",
        r"\b\w+\.(?:com|net|org|co|io)\b",
        r"read (?:the )?(?:latest|more|newest) (?:chapters?|novels?)",
        r"(?:translat(?:ed|or)|proofread|edited) by\b",
        r"\b(?:patreon|discord|ko-?fi)\b",
        r"please (?:visit|support|bookmark|vote)",
        r"\b(?:novelfull|webnovel|wuxiaworld|lightnovelpub|readlightnovel|boxnovel)\b",
        r"this chapter is (?:locked|not available)|unlock (?:this|the) chapter|\bpaywall\b",
        r"\badvertisement\b|\bsponsored\b",
    )
]
MALE = {"he", "him", "his", "himself"}
FEMALE = {"she", "her", "hers", "herself"}
# Frequent English function words; real prose is ~40-50% of these.
COMMON = {
    "the",
    "a",
    "an",
    "and",
    "or",
    "but",
    "of",
    "to",
    "in",
    "on",
    "at",
    "by",
    "for",
    "with",
    "from",
    "as",
    "is",
    "are",
    "was",
    "were",
    "be",
    "been",
    "it",
    "its",
    "this",
    "that",
    "these",
    "those",
    "i",
    "you",
    "we",
    "they",
    "not",
    "no",
    "so",
    "if",
    "then",
    "than",
    "when",
    "while",
    "what",
    "who",
    "which",
    "there",
    "had",
    "has",
    "have",
    "do",
    "did",
    "does",
    "will",
    "would",
    "could",
    "should",
    "can",
    "into",
    "out",
    "up",
    "down",
    "over",
    "about",
    "after",
    "before",
    "said",
    "all",
    "one",
    "my",
    "your",
    "our",
    "their",
    "me",
    "us",
    "them",
    *MALE,
    *FEMALE,
}


@dataclass
class HeuristicsConfig:
    min_chars: int = 1500  # per chapter
    min_total_chars: int = 4000
    language: str = "en"
    max_cjk_ratio: float = 0.002
    max_junk_hits: int = 2
    max_duplicate_paragraph_ratio: float = 0.15
    max_repeated_sentence_ratio: float = 0.2
    min_common_word_ratio: float = 0.25  # proxy for unknown-word rate
    max_pronoun_mix_ratio: float = 0.3  # sentences mixing he and she, among sentences with pronouns
    min_pronoun_sentences: int = 10  # below this the pronoun check is skipped


@dataclass
class HeuristicsResult:
    passed: bool
    reasons: list[str] = field(default_factory=list)
    metrics: dict[str, float | str | int] = field(default_factory=dict)


def _paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n|\n", text) if p.strip()]


def check_chapters(chapters: list[str], config: HeuristicsConfig | None = None) -> HeuristicsResult:
    cfg = config or HeuristicsConfig()
    reasons: list[str] = []
    m: dict[str, float | str | int] = {}

    texts = [c or "" for c in chapters]
    lengths = [len(t.strip()) for t in texts]
    full = "\n\n".join(texts)
    m["chapters"] = len(texts)
    m["total_chars"] = sum(lengths)
    m["min_chapter_chars"] = min(lengths, default=0)
    if not texts or all(n == 0 for n in lengths):
        return HeuristicsResult(False, ["empty: no text"], m)
    if any(n == 0 for n in lengths):
        reasons.append("empty chapter")
    elif m["min_chapter_chars"] < cfg.min_chars:
        reasons.append(f"short chapter ({m['min_chapter_chars']} chars)")
    if m["total_chars"] < cfg.min_total_chars:
        reasons.append(f"short sample ({m['total_chars']} chars)")

    # language
    try:
        m["language"] = detect(full)
    except LangDetectException:
        m["language"] = "unknown"
    if m["language"] != cfg.language:
        reasons.append(f"wrong language ({m['language']})")

    # untranslated CJK
    m["cjk_ratio"] = round(len(CJK_RE.findall(full)) / max(len(full), 1), 5)
    if m["cjk_ratio"] > cfg.max_cjk_ratio:
        reasons.append("untranslated CJK characters")

    # junk
    m["junk_hits"] = sum(len(r.findall(full)) for r in JUNK_RES)
    if m["junk_hits"] > cfg.max_junk_hits:
        reasons.append("ads/watermark/site junk")

    # duplicates
    paras = [p for p in _paragraphs(full) if len(p) > 20]
    dup = sum(n - 1 for n in Counter(paras).values() if n > 1)
    m["duplicate_paragraph_ratio"] = round(dup / max(len(paras), 1), 3)
    if m["duplicate_paragraph_ratio"] > cfg.max_duplicate_paragraph_ratio:
        reasons.append("duplicate paragraphs")
    sents = [s.strip().lower() for s in SENT_RE.split(full) if len(s.strip()) > 25]
    sdup = sum(n - 1 for n in Counter(sents).values() if n > 1)
    m["repeated_sentence_ratio"] = round(sdup / max(len(sents), 1), 3)
    if m["repeated_sentence_ratio"] > cfg.max_repeated_sentence_ratio:
        reasons.append("repeated sentences")

    # machine translation signs
    words = [w.lower() for w in WORD_RE.findall(full)]
    m["common_word_ratio"] = round(sum(w in COMMON for w in words) / max(len(words), 1), 3)
    if cfg.language == "en" and words and m["common_word_ratio"] < cfg.min_common_word_ratio:
        reasons.append("high unknown-word rate")

    mixed = pron = 0
    for s in SENT_RE.split(full):
        toks = set(WORD_RE.findall(s.lower()))
        male, female = bool(toks & MALE), bool(toks & FEMALE)
        pron += male or female
        mixed += male and female
    m["pronoun_sentences"] = pron
    m["pronoun_mix_ratio"] = round(mixed / pron, 3) if pron else 0.0
    if pron >= cfg.min_pronoun_sentences and m["pronoun_mix_ratio"] > cfg.max_pronoun_mix_ratio:
        reasons.append("pronoun/gender flips")

    return HeuristicsResult(not reasons, reasons, m)
