"""Volume numbers in book titles, however they are written: digits, Roman numerals or words.
Two volumes of a series have nearly the same title, so every comparison of titles has to read them."""
from __future__ import annotations

import re

_ROMAN = re.compile(r"(?=[ivxl])x?l?x{0,3}(?:ix|iv|v?i{0,3})")
_ORDINAL_STEMS = ("перв", "втор", "трет", "четверт", "пят", "шест", "седьм", "восьм", "девят", "десят",
                  "одиннадцат", "двенадцат", "тринадцат", "четырнадцат", "пятнадцат", "шестнадцат",
                  "семнадцат", "восемнадцат", "девятнадцат", "двадцат")
_ORDINALS = {stem + end: n for n, stem in enumerate(_ORDINAL_STEMS, 1)
             for end in (("ий", "ья", "ье") if stem == "трет" else ("ый", "ой", "ая", "ое"))}
_TENS = {"двадцать": 20, "тридцать": 30, "сорок": 40}
# plain numbers are common words ("The One"): they are a volume only after one of these
_VOLUME_WORDS = {"том", "книга", "часть", "book", "volume", "vol", "part"}
_CARDINALS = {w: n for names in ("один два три четыре пять шесть семь восемь девять десять",
                                 "one two three four five six seven eight nine ten")
              for n, w in enumerate(names.split(), 1)}


def _arabic(word: str) -> str:
    """'iii' -> '3': volumes are numbered either way, and 'Книга II' is not 'Книга III'."""
    if not _ROMAN.fullmatch(word):
        return word
    values = [{"i": 1, "v": 5, "x": 10, "l": 50}[c] for c in word]
    return str(sum(-v if any(v < w for w in values[i + 1:i + 2]) else v for i, v in enumerate(values)))


def key(title: str) -> str:
    """The words of a title, lower case, with every number written in digits."""
    text = (title or "").casefold().replace("ё", "е").replace("'", "").replace("\u2019", "")
    out: list[str] = []
    for word in re.findall(r"[^\W_]+", re.sub(r"\d+\s*\+", " ", text)):   # "18+" is an age mark
        if word in _ORDINALS:
            n = _ORDINALS[word]
            if out and out[-1] in _TENS and n < 10:
                n += _TENS[out.pop()]
            word = str(n)
        elif word in _CARDINALS and out and out[-1] in _VOLUME_WORDS:
            word = str(_CARDINALS[word])
        else:
            word = _arabic(word)
        out.append(word)
    return " ".join(out)


def numbers(title: str) -> list[int]:
    """The numbers in a title, in order: 'Том третий. Часть 1' -> [3, 1]."""
    return [int(n) for n in re.findall(r"\d+", key(title))]


def same(a: str, b: str) -> bool:
    """Whether two titles can name one volume. A first volume often goes without its number."""
    def told(title: str) -> list[int]:
        found = numbers(title)
        while found and found[-1] == 1:
            found.pop()
        return found
    return told(a) == told(b)
