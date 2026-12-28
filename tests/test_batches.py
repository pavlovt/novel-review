from types import SimpleNamespace

import pytest

from novel_review import pipeline, runner
from novel_review.ai_review import Reviewer, ReviewResult, Verdict
from novel_review.heuristics import HeuristicsConfig
from novel_review.state import State
from tests.test_ai_review import CFG, FIT, FakeClient, review_result
from tests.test_heuristics import good
from tests.test_runner import FakeReviewer, World, cand

H = HeuristicsConfig(min_chars=300, min_total_chars=600)


class FakeBatches:
    def __init__(self, results=None, status="ended"):
        self.created, self.status, self._results = [], status, results or []
        self.retrieved = []

    def create(self, requests):
        self.created.append(requests)
        return SimpleNamespace(id=f"batch_{len(self.created)}")

    def retrieve(self, batch_id):
        self.retrieved.append(batch_id)
        return SimpleNamespace(processing_status=self.status)

    def results(self, batch_id):
        return iter(self._results)


def succeeded(nid, result: ReviewResult, usage=(1000, 200)):
    text = result.model_dump_json()
    msg = SimpleNamespace(content=[SimpleNamespace(type="thinking", text=""),
                                   SimpleNamespace(type="text", text=text)], stop_reason="end_turn",
                          usage=SimpleNamespace(input_tokens=usage[0], output_tokens=usage[1],
                                                cache_read_input_tokens=0))
    return SimpleNamespace(custom_id=str(nid), result=SimpleNamespace(type="succeeded", message=msg))


def reviewer(batches):
    return Reviewer(SimpleNamespace(messages=SimpleNamespace(batches=batches)), CFG)


def test_submit_batch_builds_one_cheap_opus_request_per_novel():
    b = FakeBatches()
    assert reviewer(b).submit_batch({7: "prompt A", 9: "prompt B"}) == "batch_1"
    reqs = b.created[0]
    assert [r["custom_id"] for r in reqs] == ["7", "9"]
    p = reqs[0]["params"]
    assert p["model"] == "claude-opus-5-5" and p["max_tokens"] == 16000
    assert p["messages"] == [{"role": "user", "content": "prompt A"}]
    assert p["output_config"]["effort"] == "high"
    assert p["output_config"]["format"]["type"] == "json_schema"
    assert "category_fit" in p["output_config"]["format"]["schema"]["properties"]


def test_collect_batch_waits_while_processing():
    b = FakeBatches(status="in_progress")
    assert reviewer(b).collect_batch("batch_1") is None


def test_collect_batch_turns_results_into_verdicts_and_retries():
    errored = SimpleNamespace(custom_id="3", result=SimpleNamespace(type="errored"))
    garbage = succeeded(4, review_result(8))
    garbage.result.message.content[1].text = "not json"
    refused = succeeded(5, review_result(8))
    refused.result.message.stop_reason = "refusal"
    b = FakeBatches([succeeded(1, review_result(8)), succeeded(2, review_result(9, exclusions_hit=["romance"])),
                     errored, garbage, refused, succeeded(6, review_result(6.5))])
    r = reviewer(b)
    out = r.collect_batch("batch_1")
    assert out[1].decision == "accept" and out[1].model == "claude-opus-5-5"
    assert out[1].results[0][0] == "claude-opus-5-5" and out[1].total == 8
    assert out[2].decision == "reject" and "romance" in out[2].reason
    assert out[6].decision == "reject"                       # opus decides, below accept_at
    assert all(isinstance(out[n], str) for n in (3, 4, 5))   # a reason to retry
    assert r.usage["claude-opus-5-5 (batch)"]["input"] == 5000     # five entries gave an answer to count


def test_pipeline_defers_a_borderline_novel_and_keeps_it_a_candidate(tmp_path):
    with State(tmp_path / "t.db") as s:
        nid = s.add_novel(url="https://novelfull.com/x.html", site="novelfull.com", title="T",
                          author="A", synopsis="s", genres=["Fantasy"], chapters=300,
                          rating=8.8, votes=500, rating_scale=10, status="ongoing")
        c = FakeClient({"claude-haiku-5-5": [FIT, review_result(6)]})
        sample = lambda url, first, last: (None, [SimpleNamespace(text=good(0)), SimpleNamespace(text=good(1))])
        out = pipeline.review_novel(s, nid, "fantasy", CFG, Reviewer(c, CFG), sample, H, defer=True)
        assert out == "pending" and s.get_novel(nid)["state"] == "candidate"
        assert [x["model"] for x in s.get_scores(nid)] == ["claude-haiku-5-5"]
        assert s.get_stage(nid, "stage5")["verdict"] == "hold" and "second-opinion" in s.get_stage(nid, "stage5")["reason"]
        assert s.is_pending(nid) and s.pending_unsubmitted()[nid]


class BatchReviewer(FakeReviewer):
    """Defers borderline books; the batch answers come from `answers`."""
    def __init__(self, borderline=(), answers=None):
        super().__init__()
        self.borderline, self.answers, self.submitted, self.defer_flags = set(borderline), answers or {}, [], []
        self.collected = []

    def review(self, title, category, chapters, defer=False):
        self.defer_flags.append(defer)
        if defer and title in self.borderline:
            return Verdict("pending", 6.0, "haiku", "borderline", [("haiku", review_result(6), 6.0)],
                           prompt=f"prompt for {title}")
        return super().review(title, category, chapters)

    def submit_batch(self, items):
        self.submitted.append(dict(items))
        return f"batch_{len(self.submitted)}"

    def collect_batch(self, batch_id):
        self.collected.append(batch_id)
        return self.answers.get(batch_id)

    def usage_text(self):
        return "AI tokens: haiku in 10 / out 2"


def opus(decision, total, reason="ok"):
    return Verdict(decision, total, "opus", reason, [("opus", review_result(total), total)])


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, [cand("Dragon Throne Saga", "Fantasy", 9.5), cand("Silver Moon Cultivator", "Fantasy", 9.4)])
    yield w
    w.state.close()


def test_run_submits_one_batch_and_a_later_run_applies_the_answer(world):
    rv = BatchReviewer(borderline=["Dragon Throne Saga"])
    s1 = world.run({"fantasy": 2}, rv)
    nid = world.state.find_by_url("novelfull.com/dragon-throne-saga.html")["id"]
    assert rv.defer_flags and all(rv.defer_flags)
    assert rv.submitted == [{nid: "prompt for Dragon Throne Saga"}]       # one batch, at the end
    assert s1.quotas["fantasy"] == (1, 2) and s1.pending == {"fantasy": 1}
    assert "1 waiting for the second-opinion batch" in s1.text() and "AI tokens: haiku" in s1.text()
    assert world.state.get_novel(nid)["state"] == "candidate" and world.state.is_pending(nid)

    rv.answers["batch_1"] = {nid: opus("accept", 8.0)}                     # next day, scheduled run
    world.books = []
    s2 = world.run({"fantasy": 1}, rv)
    novel = world.state.get_novel(nid)
    assert novel["state"] == "inbox" and s2.quotas["fantasy"] == (1, 1)   # applied, then downloaded
    assert not world.state.is_pending(nid) and rv.submitted == [{nid: "prompt for Dragon Throne Saga"}]
    assert world.state.get_stage(nid, "stage5")["verdict"] == "pass"
    assert [x["model"] for x in world.state.get_scores(nid)] == ["haiku", "opus"]


def test_pending_novel_is_not_reviewed_again_and_waits_while_the_batch_runs(world):
    rv = BatchReviewer(borderline=["Dragon Throne Saga"])
    world.run({"fantasy": 1}, rv)
    reviewed = list(rv.reviewed)
    world.run({"fantasy": 1}, rv)                       # batch_1 still processing: collect_batch -> None
    assert rv.collected == ["batch_1"] and len(rv.submitted) == 1
    assert rv.reviewed.count("Dragon Throne Saga") == reviewed.count("Dragon Throne Saga") <= 1


def test_opus_rejection_rejects_the_novel(world):
    rv = BatchReviewer(borderline=["Dragon Throne Saga"])
    world.run({"fantasy": 1}, rv)
    nid = world.state.find_by_url("novelfull.com/dragon-throne-saga.html")["id"]
    rv.answers["batch_1"] = {nid: opus("reject", 5.5, "weak prose")}
    world.run({"fantasy": 1}, rv)
    assert world.state.get_novel(nid)["state"] == "rejected"
    assert "weak prose" in world.state.get_novel(nid)["reason"]


def test_a_decision_you_made_meanwhile_wins_over_the_batch(world):
    rv = BatchReviewer(borderline=["Dragon Throne Saga"])
    world.run({"fantasy": 1}, rv)
    nid = world.state.find_by_url("novelfull.com/dragon-throne-saga.html")["id"]
    world.state.set_state(nid, "rejected", "reject by user")
    rv.answers["batch_1"] = {nid: opus("accept", 8.5)}
    world.run({"fantasy": 1}, rv)
    assert world.state.get_novel(nid)["state"] == "rejected" and not world.state.is_pending(nid)
    assert [x["model"] for x in world.state.get_scores(nid)] == ["haiku", "opus"]   # still recorded


def test_failed_batch_entries_are_resubmitted_up_to_three_times(world):
    rv = BatchReviewer(borderline=["Dragon Throne Saga"])
    world.run({"fantasy": 1}, rv)
    nid = world.state.find_by_url("novelfull.com/dragon-throne-saga.html")["id"]
    for n in (1, 2):
        rv.answers[f"batch_{n}"] = {nid: "the batch entry expired"}
        world.run({"fantasy": 1}, rv)
        assert len(rv.submitted) == n + 1 and world.state.is_pending(nid)
    rv.answers["batch_3"] = {nid: "the batch entry expired"}
    world.run({"fantasy": 1}, rv)
    assert not world.state.is_pending(nid) and len(rv.submitted) == 3
    assert "expired" in world.state.get_stage(nid, "stage5")["reason"]


def test_without_use_batches_everything_stays_synchronous(world):
    world.cfg.review.use_batches = False
    rv = BatchReviewer(borderline=["Dragon Throne Saga"])
    world.run({"fantasy": 2}, rv)
    assert rv.defer_flags and not any(rv.defer_flags) and rv.submitted == []


def test_books_waiting_for_opus_count_toward_the_quota_so_a_big_job_does_not_overshoot(tmp_path):
    from tests.test_runner import FANTASY
    w = World(tmp_path, [cand(t, "Fantasy", 9.5 - i * 0.1) for i, t in enumerate(FANTASY)])
    rv = BatchReviewer(borderline=FANTASY)                       # every book is borderline
    s = w.run({"fantasy": 3}, rv)
    assert len(rv.defer_flags) == 3 and s.pending == {"fantasy": 3}
    assert len(rv.submitted[0]) == 3
    assert s.quotas["fantasy"] == (0, 3) and "3 waiting for the second-opinion batch" in s.text()
    assert runner.missing(w.state, s.run_id) == {"fantasy": 3}     # a top-up run after the batch ends
    w.state.close()


def test_large_submissions_are_split_into_several_batches(world, monkeypatch):
    monkeypatch.setattr(runner, "BATCH_SIZE", 1)
    rv = BatchReviewer(borderline=["Dragon Throne Saga", "Silver Moon Cultivator"])
    world.run({"fantasy": 2}, rv)
    assert [len(b) for b in rv.submitted] == [1, 1]
    ids = {r["batch_id"] for r in world.state.db.execute("SELECT batch_id FROM pending_reviews")}
    assert ids == {"batch_1", "batch_2"}
