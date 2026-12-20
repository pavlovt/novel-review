"""The OpenRouter free-model screen: the client, the Reviewer fallback, English-only, the compare."""
import json
from types import SimpleNamespace

import pytest

from novel_review import compare_screen
from novel_review.ai_review import Reviewer, ScreenResult
from novel_review.config import load_config
from novel_review.openrouter import (
    OpenRouterClient,
    OpenRouterError,
    OpenRouterUnavailable,
    client_for,
)
from novel_review.state import State

MODEL = "z-ai/glm-5.3:free"


def reply(content, finish="stop", usage=(100, 20)):
    return 200, {}, {"choices": [{"message": {"content": content}, "finish_reason": finish}],
                     "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]}}


class Scripted:
    """Stands in for the HTTP post: answers from a list and records the bodies."""
    def __init__(self, *answers):
        self.answers, self.bodies = list(answers), []

    def __call__(self, url, headers, body, timeout):
        self.bodies.append(dict(body))
        return self.answers.pop(0)


def client(*answers, **kw):
    post = Scripted(*answers)
    sleeps = []
    c = OpenRouterClient("key", post=post, sleep=sleeps.append, min_interval=0, **kw)
    return c, post, sleeps


def screen_json(**kw):
    return json.dumps({"fits_category": True, "exclusions_hit": [], "unsure": False,
                       "reason": "ok", **kw})


def test_parse_reads_json_inside_a_code_fence_and_counts_tokens():
    c, post, _ = client(reply("Sure!\n```json\n" + screen_json(reason="fits") + "\n```"))
    parsed, usage = c.parse(MODEL, "sys", "user", ScreenResult, 500)
    assert parsed.reason == "fits" and (usage.input_tokens, usage.output_tokens) == (100, 20)
    body = post.bodies[0]
    assert body["model"] == MODEL and body["max_tokens"] == 500
    assert "fits_category" in body["messages"][0]["content"]          # the schema is in the prompt
    assert body["messages"][1] == {"role": "user", "content": "user"}


def test_invalid_json_is_retried_once_and_tokens_add_up():
    c, post, _ = client(reply("no idea", usage=(10, 5)), reply(screen_json(), usage=(10, 7)))
    parsed, usage = c.parse(MODEL, "s", "u", ScreenResult, 500)
    assert parsed.fits_category and (usage.input_tokens, usage.output_tokens) == (20, 12)
    assert len(post.bodies) == 2


def test_two_bad_answers_raise_a_per_call_error():
    c, _, _ = client(reply(""), reply("{"))
    with pytest.raises(OpenRouterError) as e:
        c.parse(MODEL, "s", "u", ScreenResult, 500)
    assert not isinstance(e.value, OpenRouterUnavailable)


@pytest.mark.parametrize("status", [401, 402, 404])
def test_key_credit_and_missing_model_end_the_free_screen(status):
    c, _, _ = client((status, {}, {"error": {"message": "nope"}}))
    with pytest.raises(OpenRouterUnavailable):
        c.parse(MODEL, "s", "u", ScreenResult, 500)


def test_per_minute_rate_limit_waits_and_retries():
    c, post, sleeps = client((429, {"Retry-After": "7"}, {"error": {"message": "slow down"}}),
                             reply(screen_json()))
    parsed, _ = c.parse(MODEL, "s", "u", ScreenResult, 500)
    assert parsed.fits_category and sleeps == [7.0] and len(post.bodies) == 2


def test_a_model_that_refuses_response_format_is_asked_again_without_it():
    c, post, _ = client((400, {}, {"error": {"message": "Provider returned error"}}),
                        reply(screen_json()), reply(screen_json()))
    c.parse(MODEL, "s", "u", ScreenResult, 500)
    assert "response_format" in post.bodies[0] and "response_format" not in post.bodies[1]
    c.parse(MODEL, "s", "u", ScreenResult, 500)          # remembered: not sent again
    assert "response_format" not in post.bodies[2]


def test_persistent_rate_limit_fails_the_call_and_then_cools_down():
    limited = (429, {}, {"error": {"message": "Provider returned error"}})
    now = [0.0]
    post = Scripted(*[limited] * 4)
    c = OpenRouterClient("k", post=post, sleep=lambda s: None, clock=lambda: now[0], min_interval=0)
    with pytest.raises(OpenRouterError) as e:
        c.parse(MODEL, "s", "u", ScreenResult, 500)
    assert not isinstance(e.value, OpenRouterUnavailable) and len(post.bodies) == 4
    with pytest.raises(OpenRouterError):                 # cooling down: no new request
        c.parse(MODEL, "s", "u", ScreenResult, 500)
    assert len(post.bodies) == 4


def test_daily_cap_ends_the_free_screen_at_once():
    c, post, sleeps = client((429, {}, {"error": {"message": "free-models-per-day limit"}}))
    with pytest.raises(OpenRouterUnavailable):
        c.parse(MODEL, "s", "u", ScreenResult, 500)
    assert not sleeps and len(post.bodies) == 1


def test_calls_are_spaced_to_the_free_rate_limit():
    now, sleeps = [100.0], []
    c = OpenRouterClient("k", post=Scripted(reply(screen_json()), reply(screen_json())),
                         sleep=sleeps.append, clock=lambda: now[0], min_interval=3.0)
    c.parse(MODEL, "s", "u", ScreenResult, 500)
    now[0] += 1.0
    c.parse(MODEL, "s", "u", ScreenResult, 500)
    assert sleeps == [2.0]


# the Reviewer ------------------------------------------------------------------------------------
CFG = load_config("config.yaml")
CFG.review.free_screen_model = MODEL
RULE = CFG.exclude.rules[0]


class FakeHaiku:
    def __init__(self):
        self.calls = []
        self.messages = SimpleNamespace(parse=self.parse)

    def parse(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(parsed_output=ScreenResult(fits_category=True, reason="haiku"),
                               stop_reason="end_turn", usage=None)


class FakeFree:
    def __init__(self, *outcomes):
        self.outcomes, self.calls = list(outcomes), 0

    def parse(self, model, system, user, fmt, max_tokens):
        self.calls += 1
        out = self.outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return out, SimpleNamespace(input_tokens=50, output_tokens=9)


def free_answer(**kw):
    return ScreenResult(fits_category=True, reason="free", **kw)


def test_screen_uses_the_free_model_and_records_who_answered():
    haiku, free = FakeHaiku(), FakeFree(free_answer(exclusions_hit=["x"]))
    rv = Reviewer(haiku, CFG, free_client=free)
    r = rv.screen("T", "syn", "fantasy")
    assert r.exclusions_hit == ["x"] and r.screened_by == MODEL and not haiku.calls
    assert r.model_dump().keys() == ScreenResult.model_fields.keys()     # the tag is not an answer field
    assert rv.usage[MODEL] == {"input": 50, "output": 9, "cached": 0}


def test_a_failed_free_call_goes_to_haiku_for_that_novel_only():
    haiku, free = FakeHaiku(), FakeFree(OpenRouterError("bad json"), free_answer())
    rv = Reviewer(haiku, CFG, free_client=free)
    first = rv.screen("T", "syn", "fantasy")
    assert first.reason == "haiku" and first.screened_by == CFG.review.screen_model
    assert rv.screen("T", "syn", "fantasy").screened_by == MODEL and len(haiku.calls) == 1


def test_an_unavailable_free_model_stays_off_for_the_rest_of_the_run():
    haiku, free = FakeHaiku(), FakeFree(OpenRouterUnavailable("daily cap"))
    rv = Reviewer(haiku, CFG, free_client=free)
    rv.screen("A", "syn", "fantasy")
    rv.screen("B", "syn", "fantasy")
    assert free.calls == 1 and len(haiku.calls) == 2 and "daily cap" in rv.free_off


def test_without_the_setting_or_the_client_haiku_screens():
    haiku = FakeHaiku()
    cfg = load_config("config.yaml")
    cfg.review.free_screen_model = ""
    Reviewer(haiku, cfg, free_client=FakeFree()).screen("T", "s", "fantasy")
    Reviewer(haiku, CFG).screen("T", "s", "fantasy")
    assert len(haiku.calls) == 2


def test_a_russian_config_never_uses_the_free_model(monkeypatch):
    cfg = load_config("config.ru.yaml")
    cfg.review.free_screen_model = MODEL
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    assert client_for(cfg) is None
    free, haiku = FakeFree(), FakeHaiku()
    Reviewer(haiku, cfg, free_client=free).screen("T", "s", next(iter(cfg.categories)))
    assert free.calls == 0 and len(haiku.calls) == 1


def test_client_for_needs_the_setting_and_a_key(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert client_for(CFG) is None
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    assert isinstance(client_for(CFG), OpenRouterClient)
    cfg = load_config("config.yaml")
    cfg.review.free_screen_model = ""
    assert client_for(cfg) is None


# the comparison ----------------------------------------------------------------------------------
def test_compare_counts_agreements_and_the_two_kinds_of_miss(tmp_path):
    cat = next(iter(CFG.categories))
    with State(tmp_path / "s.db") as st:
        for i, hits in enumerate([[], [RULE], [], [RULE]], 1):
            nid = st.add_novel(url=f"a.com/{i}", site="a.com", title=f"Book {i}",
                               synopsis="A synopsis.", genres=[])
            st.set_stage(nid, "stage2_ai", "reject" if hits else "pass", "r",
                         {"exclusions_hit": hits, "model": "claude-haiku-5-5"})
        free = {"Book 1": [RULE], "Book 2": [RULE], "Book 3": [], "Book 4": []}   # 1 lost, 1 wasted

        def screen(title, synopsis, category):
            return ScreenResult(fits_category=True, exclusions_hit=free[title])
        pairs = compare_screen.compare(st, CFG, screen, category=cat)
    text = compare_screen.report(pairs, MODEL)
    assert "Same decision on 2/4 (50%)" in text
    assert "(a book Haiku let through would be lost): 1" in text
    assert "(the book goes on to a paid review): 1" in text


def test_compare_ignores_rejections_under_rules_that_no_longer_exist(tmp_path):
    with State(tmp_path / "s.db") as st:
        for i, hits in enumerate([["Protagonist is a dropped-rule hero"], [RULE], []], 1):
            nid = st.add_novel(url=f"a.com/{i}", site="a.com", title=f"Book {i}",
                               synopsis="A synopsis.", genres=[])
            st.set_stage(nid, "stage2_ai", "reject" if hits else "pass", "r",
                         {"exclusions_hit": hits, "model": "claude-haiku-5-5"})
        shown = compare_screen.stored_screens(st, CFG, 10)
    assert [n["title"] for n, _, _ in shown] == ["Book 2", "Book 3"]      # the stale one is gone


def test_compare_skips_screens_a_free_model_made_and_stops_when_unavailable(tmp_path):
    with State(tmp_path / "s.db") as st:
        for i, model in enumerate(["claude-haiku-5-5", MODEL, "claude-haiku-5-5"], 1):
            nid = st.add_novel(url=f"a.com/{i}", site="a.com", title=f"Book {i}",
                               synopsis="A synopsis.", genres=[])
            st.set_stage(nid, "stage2_ai", "pass", "r", {"exclusions_hit": [], "model": model})
        seen = []

        def screen(title, synopsis, category):
            seen.append(title)
            raise OpenRouterUnavailable("daily cap")
        pairs = compare_screen.compare(st, CFG, screen)
    assert seen == ["Book 3"] and len(pairs) == 1       # Book 2 was not Haiku's; the cap stopped it
    assert "0 answered" in compare_screen.report(pairs, MODEL)
