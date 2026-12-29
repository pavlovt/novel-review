"""Stage rows and the review pipeline: red flags kept, re-review starts afresh, a second opinion
only where it can change the outcome, the batch model credited, stored samples reused."""
import copy
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from novel_review import pipeline, runner
from novel_review.ai_review import Reviewer, Verdict
from novel_review.state import State
from novel_review.web import create_app
from novel_review.web.run_screens import pipeline_stages
from tests.test_ai_review import CFG, FIT, FakeClient, H, novel, review_result
from tests.test_batches import FakeBatches, succeeded
from tests.test_batches import reviewer as batch_reviewer
from tests.test_heuristics import good
from tests.test_runner import FakeReviewer, cand, world  # noqa: F401 - the fixture

FORM = {"content-type": "application/x-www-form-urlencoded"}
HAIKU, OPUS = "claude-haiku-5-5", "claude-opus-5-5"


# a sample of two chapters, so the test texts pass the text checks
CFG2 = copy.deepcopy(CFG)
CFG2.review.sample = {"first": 1, "last": 1}


def two_chapters(url, first, last):
    return None, [SimpleNamespace(text=good(i), serial=i + 1, title=f"Ch {i + 1}") for i in range(2)]


# --- red flags (finding 5) ----------------------------------------------------------------
def test_red_flags_of_the_deciding_model_are_stored_and_shown(tmp_path):
    s = State(tmp_path / "t.db")
    nid = novel(s)
    c = FakeClient({HAIKU: [FIT, review_result(6, red_flags=["filler"])],
                    OPUS: [review_result(8, red_flags=["repetition", "ads"])]})
    out = pipeline.review_novel(s, nid, "fantasy", CFG2, Reviewer(c, CFG2), two_chapters, H)
    assert out == "approved"                                   # red flags never reject on their own
    assert s.get_stage(nid, "stage5")["data"]["red_flags"] == ["repetition", "ads"]
    row = next(x for x in pipeline_stages(s, s.get_novel(nid)) if x["key"] == "stage5")
    assert row["flags"] == ["repetition", "ads"] and ("red_flags", "repetition, ads") in row["data"]


def test_a_batch_answer_stores_its_red_flags(tmp_path):
    s = State(tmp_path / "t.db")
    nid = novel(s)
    r = review_result(8, red_flags=["filler"])
    pipeline.apply_batch_answer(s, nid, Verdict("accept", 8.0, OPUS, "ok", [(OPUS, r, 8.0)]))
    assert s.get_stage(nid, "stage5")["data"]["red_flags"] == ["filler"]


def test_old_stage5_rows_without_red_flags_still_display(tmp_path):
    s = State(tmp_path / "t.db")
    nid = novel(s)
    s.set_stage(nid, "stage5", "pass", "good", {"total": 8.0, "model": HAIKU})
    s.set_stage(nid, "stage2_ai", "pass", "ok", {"exclusions_hit": []})
    rows = {x["key"]: x for x in pipeline_stages(s, s.get_novel(nid))}
    assert rows["stage5"]["flags"] == [] and ("total", "8.00") in rows["stage5"]["data"]
    assert ("exclusions_hit", "none") in rows["stage2_ai"]["data"]


def test_red_flags_appear_on_the_detail_page_and_in_the_inbox_badge(tmp_path):
    db = tmp_path / "t.db"
    with State(db) as st:
        nid = novel(st)
        st.set_stage(nid, "stage5", "pass", "good", {"total": 8.0, "model": HAIKU,
                                                     "red_flags": ["filler"]})
        st.set_state(nid, "inbox", file_path=str(tmp_path / "a.epub"))
    client = TestClient(create_app(db, tmp_path / "config.yaml"))
    assert "(red flags: filler)" in client.get(f"/novel/{nid}").text
    assert "(red flags: filler)" in client.get("/inbox").text


# --- re-review and stale rows (finding 9) -------------------------------------------------
def test_clear_stages_all_or_named(tmp_path):
    s = State(tmp_path / "t.db")
    a, b = novel(s), novel(s, url="https://novelfull.com/y.html", title="Other")
    for nid in (a, b):
        for stage in ("stage1", "manual", "error"):
            s.set_stage(nid, stage, "hold")
    s.clear_stages(a, ["manual", "error"])
    assert s.get_stage(a, "stage1") and not s.get_stage(a, "manual") and not s.get_stage(a, "error")
    s.clear_stages(a)
    assert not s.get_stage(a, "stage1")
    assert all(s.get_stage(b, k) for k in ("stage1", "manual", "error"))   # the other novel keeps its rows


@pytest.fixture
def web(tmp_path):
    db = tmp_path / "t.db"
    with State(db) as st:
        nid = novel(st)
        st.add_score(nid, HAIKU, {"prose": 7}, 7.0, "fine")
        st.save_samples(nid, [(1, "Ch 1", "text")])
        for stage in ("stage1", "stage2_ai", "stage4", "stage5", "manual", "error", "dedup"):
            st.set_stage(nid, stage, "pass")
        st.add_pending(nid, "prompt")
    loaded = []
    client = TestClient(create_app(db, tmp_path / "config.yaml",
                                   downloader=lambda d, c, n: loaded.append(n)))
    return client, db, nid, loaded


def act(client, nid, action):
    return client.post(f"/novel/{nid}/action", content=f"action={action}", headers=FORM,
                       follow_redirects=False)


def test_re_review_clears_every_stage_row_and_the_pending_entry(web):
    client, db, nid, _ = web
    with State(db) as st:
        st.set_state(nid, "rejected")
    assert act(client, nid, "re-review").status_code == 303
    with State(db) as st:
        assert st.get_novel(nid)["state"] == "candidate"
        assert st.db.execute("SELECT COUNT(*) FROM stage_results WHERE novel_id=?", (nid,)).fetchone()[0] == 0
        assert not st.is_pending(nid)
        assert st.get_scores(nid) and st.samples(nid) and st.decisions(nid) == []   # history stays


@pytest.mark.parametrize("action", ["approve", "download"])
def test_approve_and_download_clear_manual_and_error_rows(web, action):
    client, db, nid, loaded = web
    assert act(client, nid, action).status_code == 303
    with State(db) as st:
        assert not st.get_stage(nid, "manual") and not st.get_stage(nid, "error")
        assert st.get_stage(nid, "stage5")                           # the review itself stays
    assert loaded == ([nid] if action == "download" else [])


def test_re_review_runs_the_synopsis_screen_again(tmp_path):
    s = State(tmp_path / "t.db")
    nid = novel(s)
    s.set_stage(nid, "stage2_ai", "pass", "old pass")
    s.set_stage(nid, "stage4", "pass")
    s.save_samples(nid, [(i, "", good(i)) for i in (1, 2)])
    s.clear_stages(nid)                                      # what the re-review action does
    calls = []

    def sample(url, first, last):
        calls.append(url)
        return two_chapters(url, first, last)
    c = FakeClient({HAIKU: [FIT, review_result(8)]})
    assert pipeline.review_novel(s, nid, "fantasy", CFG2, Reviewer(c, CFG2), sample, H) == "approved"
    assert len(c.calls) == 2 and len(calls) == 1              # screened and sampled afresh


def test_download_now_clears_an_earlier_error(world):  # noqa: F811
    nid = world.state.add_novel(url="novelfull.com/dragon-throne-saga.html", site="novelfull.com",
                                title="Dragon Throne Saga", genres=["Fantasy"], chapters=200)
    world.state.set_state(nid, "approved")
    world.state.set_stage(nid, "error", "hold", "network down")
    runner.download_now(world.state, world.cfg, nid, world.download, lock_path=world.lock)
    assert world.state.get_novel(nid)["state"] == "inbox" and not world.state.get_stage(nid, "error")


def test_a_run_download_clears_an_earlier_error(world):  # noqa: F811
    world.books = [cand("Dragon Throne Saga", "Fantasy")]
    nid = world.state.add_novel(url="novelfull.com/dragon-throne-saga.html", site="novelfull.com",
                                title="Dragon Throne Saga", author="Writer of dragon-throne-saga",
                                genres=["Fantasy"], chapters=200)
    world.state.set_state(nid, "approved")
    world.state.set_stage(nid, "error", "hold", "network down")
    world.run({"fantasy": 1}, FakeReviewer())
    assert world.state.get_novel(nid)["state"] == "inbox" and not world.state.get_stage(nid, "error")


# --- second opinion only where it can change the outcome (finding 10) ---------------------
def review(first, cfg=CFG, defer=False):
    c = FakeClient({HAIKU: [first], OPUS: [review_result(8)]})
    return Reviewer(c, cfg).review("T", "fantasy", ["ch1"], defer=defer), c


@pytest.mark.parametrize("defer", [False, True])
def test_low_score_with_an_unsure_exclusion_is_not_escalated(defer):
    v, c = review(review_result(3, unsure_exclusions=True), defer=defer)
    assert v.decision == "reject" and len(c.calls) == 1


@pytest.mark.parametrize("defer", [False, True])
def test_a_clear_exclusion_hit_is_not_escalated_even_when_borderline(defer):
    v, c = review(review_result(6, exclusions_hit=["harem"]), defer=defer)
    assert v.decision == "reject" and "harem" in v.reason and len(c.calls) == 1


def test_an_unsure_exclusion_hit_on_a_score_that_could_pass_gets_a_second_opinion():
    # the prompt has the model list the rule it doubts AND set unsure_exclusions
    first = review_result(8.5, exclusions_hit=["harem"], unsure_exclusions=True)
    v, c = review(first)
    assert v.model == OPUS and len(c.calls) == 2
    v, c = review(first, defer=True)
    assert v.decision == "pending" and len(c.calls) == 1
    v, c = review(review_result(3, exclusions_hit=["harem"], unsure_exclusions=True))
    assert v.decision == "reject" and len(c.calls) == 1        # under reject_at: nothing to settle


@pytest.mark.parametrize("first", [review_result(9, unsure_exclusions=True), review_result(6)])
def test_unsure_on_a_passing_score_and_the_band_escalate(first):
    v, c = review(first)
    assert v.model == OPUS and len(c.calls) == 2
    v, c = review(first, defer=True)
    assert v.decision == "pending" and len(c.calls) == 1


def test_without_a_band_only_an_unsure_exclusion_escalates():
    cfg = copy.deepcopy(CFG)
    cfg.review.accept_at = cfg.review.reject_at = 5.0
    v, c = review(review_result(6, unsure_exclusions=True), cfg)
    assert v.model == OPUS and len(c.calls) == 2
    v, c = review(review_result(6), cfg)
    assert v.decision == "accept" and len(c.calls) == 1
    v, c = review(review_result(4, unsure_exclusions=True), cfg)
    assert v.decision == "reject" and len(c.calls) == 1


# --- the batch credits the model that answered (finding 11) -------------------------------
def test_collect_batch_names_the_model_the_api_reports():
    entry = succeeded(1, review_result(8))
    entry.result.message.model = "claude-opus-4-9"            # the config changed meanwhile
    plain = succeeded(2, review_result(8))                    # a fake without the attribute
    r = batch_reviewer(FakeBatches([entry, plain]))
    out = r.collect_batch("batch_1")
    assert out[1].model == "claude-opus-4-9" and out[1].results[0][0] == "claude-opus-4-9"
    assert out[2].model == OPUS
    assert set(r.usage) == {"claude-opus-4-9 (batch)", f"{OPUS} (batch)"}


# --- stage 4 reuses the stored sample on a retry ------------------------------------------
def test_a_stage5_retry_reuses_the_stored_sample(tmp_path):
    s = State(tmp_path / "t.db")
    nid = novel(s)
    calls = []

    def sample(url, first, last):
        calls.append(url)
        return two_chapters(url, first, last)
    c = FakeClient({HAIKU: [FIT, None]})                      # stage 5 gives no answer
    assert pipeline.review_novel(s, nid, "fantasy", CFG2, Reviewer(c, CFG2), sample, H) == "candidate"
    c = FakeClient({HAIKU: [review_result(8)]})
    assert pipeline.review_novel(s, nid, "fantasy", CFG2, Reviewer(c, CFG2), sample, H) == "approved"
    assert len(calls) == 1
    assert c.calls[0]["messages"][0]["content"].count("<sample_chapter") == 2


def test_a_book_shorter_than_the_sample_is_not_fetched_again(tmp_path):
    s = State(tmp_path / "t.db")
    nid = novel(s)
    calls = []

    def sample(url, first, last):        # a book with fewer chapters than the sample asks for
        calls.append(url)
        return None, [SimpleNamespace(text=good(0) + "\n\n" + good(1))]
    outs = []
    for answers in ([FIT, None], [review_result(8)]):
        c = FakeClient({HAIKU: answers})
        outs.append(pipeline.review_novel(s, nid, "fantasy", CFG2, Reviewer(c, CFG2), sample, H))
    assert outs == ["candidate", "approved"] and len(calls) == 1      # it has all its chapters


def test_a_sample_of_another_size_is_fetched_again(tmp_path):
    s = State(tmp_path / "t.db")
    nid = novel(s)
    calls = []

    def sample(url, first, last):
        calls.append((first, last))
        return None, [SimpleNamespace(text=good(0) + "\n\n" + good(1))]
    bigger = copy.deepcopy(CFG2)
    bigger.review.sample = {"first": 2, "last": 1}
    pipeline.review_novel(s, nid, "fantasy", CFG2, Reviewer(FakeClient({HAIKU: [FIT, None]}), CFG2), sample, H)
    pipeline.review_novel(s, nid, "fantasy", bigger, Reviewer(FakeClient({HAIKU: [review_result(8)]}), bigger),
                          sample, H)
    assert calls == [(1, 1), (2, 1)]
