"""Two volumes of a series are two books, however their numbers are written."""
from types import SimpleNamespace

import pytest

from novel_review import cycles, samlib, volumes
from novel_review.config import Dedup
from novel_review.dedup import check_duplicate

SERIES = "Система Эволюции. Мастер Ловушек"


def book(title, n=1, alt_names=(), synopsis=None):
    return SimpleNamespace(url=f"author.today/work/{n}", title=title, author="Арчер Королино",
                           alt_names=list(alt_names), synopsis=synopsis)


def verdict(a, b, **kw):
    return check_duplicate(book(a, 1, **kw), [book(b, 2, **kw)], Dedup()).kind


@pytest.mark.parametrize(("title", "numbers"), [
    ("Том первый", [1]), ("Книга вторая", [2]), ("Песнь третья", [3]), ("Шаг легиона (часть пятая)", [5]),
    ("Том двадцать первый", [21]), ("Ведьмак 23го века. Том девятнадцатый", [23, 19]),
    ("Том третий. Часть 1", [3, 1]), ("Book Two", [2]), ("Volume Three", [3]), ("Книга один", [1]),
    ("Кодекс Охотника. Книга XIV", [14]), ("Название (18+)", []), ("The One and Only", []),
    ("Четверть века", []),
])
def test_volume_numbers_are_read(title, numbers):
    assert volumes.numbers(title) == numbers


@pytest.mark.parametrize(("a", "b"), [
    ("Том первый", "Том второй"), ("Том пятый", "Том второй"), ("Том первый", "Том 2"),
    ("Том первый. Часть 3", "Том третий. Часть 1"),
])
def test_another_volume_is_never_a_copy(a, b):
    assert samlib.title_score(f"{SERIES}. {a}", f"{SERIES}. {b}") == 0
    assert verdict(f"{SERIES}. {a}", f"{SERIES}. {b}") == "new"


@pytest.mark.parametrize(("a", "b"), [
    ("Том 1", "Том 2"), ("Том 3", "Том 4"), ("(Том 1)", "(Том 2)"), ("2", ""), ("", "Книга вторая"),
])
def test_the_duplicate_check_tells_volumes_apart(a, b):
    assert verdict(f"{SERIES} {a}", f"{SERIES} {b}") == "new"


def test_volumes_with_one_synopsis_are_not_held_as_duplicates():
    assert verdict(f"{SERIES} 2", f"{SERIES} 3", synopsis="Мир изменился навсегда. " * 20) == "new"


def test_a_number_in_words_is_the_same_volume_as_in_digits():
    a, b = f"{SERIES}. Том второй", f"{SERIES}. Том 2"
    assert samlib.title_score(a, b) == 100 and verdict(a, b) == "duplicate"


@pytest.mark.parametrize("other", ["", " 1", ". Том первый", " (18+)"])
def test_a_first_volume_may_go_without_its_number(other):
    assert verdict(SERIES, SERIES + other) != "new"


def test_another_name_of_the_book_still_finds_its_copy():
    a = book("Seventh Time Loop", 1, alt_names=["7th Time Loop"])
    b = book("7th Time Loop", 2)
    assert check_duplicate(a, [b], Dedup()).kind == "duplicate"


def test_uploaded_files_go_to_the_volume_named_in_words():
    parts = [{"title": f"{SERIES}. Том {w}", "url": str(n), "number": n}
             for n, w in enumerate(("первый", "второй", "третий"), 1)]
    assert cycles.match_files([[parts[1]["title"]]], parts, SERIES) == {0: "2"}
