from novel_review.heuristics import HeuristicsConfig, check_chapters

CFG = HeuristicsConfig(min_chars=300, min_total_chars=600)

_GOOD_SENTS = [
    "The rain had not stopped since morning, and Mara stood at the window watching the street fill with water.",
    "She thought about the letter her brother had left on the table before the fog swallowed him.",
    "Down in the square, a cart rolled past and the driver shouted something nobody could hear over the storm.",
    "When the door finally opened, Tomas shook the water from his coat and looked at her with tired eyes.",
    "He said that the harbor was closed, that no ship would sail before the week was out, and that they should wait.",
    "Mara did not answer at first because she was counting the coins in her purse and doubting every plan she had made.",
    "Then she took the key from the hook, and together they went down the narrow stairs into the cellar.",
]


def good(i: int) -> str:
    s = _GOOD_SENTS
    return [
        " ".join(s[0:2]) + "\n\n" + " ".join(s[2:4]),
        " ".join(s[4:6]) + "\n\n" + s[6],
    ][i % 2]


def test_good_prose_passes():
    r = check_chapters([good(0), good(1)], CFG)
    assert r.passed, (r.reasons, r.metrics)
    assert r.metrics["language"] == "en"


def test_empty_and_short():
    assert not check_chapters([], CFG).passed
    r = check_chapters([good(0), ""], CFG)
    assert "empty chapter" in r.reasons
    r = check_chapters(["Too short."], CFG)
    assert not r.passed and any("short" in x for x in r.reasons)


def test_locked_chapter_junk():
    locked = (
        good(0)
        + "\n\nThis chapter is locked. Please visit www.novelsite.com and support us on Patreon."
    )
    r = check_chapters([locked, good(1) + "\n\nRead the latest chapters at boxnovel.com"], CFG)
    assert "ads/watermark/site junk" in r.reasons


def test_wrong_language():
    es = (
        "La lluvia no había parado desde la mañana y Mara miraba por la ventana cómo se llenaba la calle de agua. "
        "Pensaba en la carta que su hermano había dejado sobre la mesa antes de desaparecer entre la niebla. "
    ) * 4
    r = check_chapters([es, es], CFG)
    assert any("wrong language" in x for x in r.reasons)


def test_duplicate_paragraphs():
    p = good(0).split("\n\n")[0]
    r = check_chapters([p + "\n\n" + p + "\n\n" + p + "\n\n" + good(1)] * 2, CFG)
    assert "duplicate paragraphs" in r.reasons


def test_mtl_cjk():
    mtl = good(0) + "\n\n" + "他说：“你好，这是一个很长的句子，没有被翻译。”" * 5
    r = check_chapters([mtl, good(1)], CFG)
    assert "untranslated CJK characters" in r.reasons


def test_mtl_pronoun_flips_and_unknown_words():
    flips = " ".join(
        "He took her sword and she said his name while her brother lost himself in hers."
        for _ in range(14)
    )
    r = check_chapters([flips + " " + good(0)] * 2, CFG)
    assert "pronoun/gender flips" in r.reasons
    gibberish = " ".join(
        "Xianling Zhuoqiu Mingdao Fengyun Taixu Qingyuan Beiming" for _ in range(60)
    )
    r = check_chapters([gibberish, gibberish], CFG)
    assert "high unknown-word rate" in r.reasons
