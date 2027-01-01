"""A run does not end while its books wait for the second opinion: it waits for the batch, applies
the answers and fills what they leave open."""
import pytest

from novel_review import runner
from tests.test_batches import BatchReviewer, opus
from tests.test_runner import FANTASY, World, cand

FIRST = FANTASY[0]


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(runner, "BATCH_WAIT", 3600, raising=False)
    monkeypatch.setattr(runner, "_pause", lambda seconds: None)


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, [cand(t, "Fantasy", 9.5 - i * 0.1) for i, t in enumerate(FANTASY[:3])])
    yield w
    w.state.close()


class SlowBatch(BatchReviewer):
    """Each batch answers the `after`th time it is asked, with `answer(batch number)` for every book."""
    def __init__(self, answer, after=3, on_poll=None):
        super().__init__(borderline=[FIRST])
        self.answer, self.after, self.on_poll = answer, after, on_poll

    def collect_batch(self, batch_id):
        self.collected.append(batch_id)
        if self.on_poll:
            self.on_poll()
        if self.collected.count(batch_id) < self.after:
            return None
        number = int(batch_id.split("_")[1])
        return {nid: self.answer(number) for nid in self.submitted[number - 1]}


def book(world, title=FIRST):
    return world.state.find_by_url(f"novelfull.com/{title.lower().replace(' ', '-')}.html")


def accept(number):
    return opus("accept", 8.0)


def test_the_run_waits_for_the_second_opinion_and_downloads_the_book(world):
    rv = SlowBatch(accept)
    s = world.run({"fantasy": 2}, rv)
    assert s.quotas["fantasy"] == (2, 2) and s.pending == {}
    assert world.state.get_run(s.run_id)["status"] == "finished"
    assert book(world)["state"] == "inbox" and len(rv.collected) == 3
    assert "waiting for the second-opinion batch" not in s.text()


def test_a_book_the_second_opinion_rejects_is_replaced_in_the_same_run(world):
    rv = SlowBatch(lambda number: opus("reject", 3.0, "weak prose"))
    s = world.run({"fantasy": 2}, rv)
    assert book(world)["state"] == "rejected" and book(world, FANTASY[2])["state"] == "inbox"
    assert s.quotas["fantasy"] == (2, 2) and sum(s.rejections["fantasy"].values()) == 1
    assert world.state.get_run(s.run_id)["status"] == "finished"


def test_the_wait_is_shown_and_stop_ends_it(world):
    seen = []

    def stop():
        for run_id in list(runner.live_versions()):
            seen.append(runner.live_info(run_id)["activity"])
            runner.stop_run(run_id)

    s = world.run({"fantasy": 2}, SlowBatch(accept, after=99, on_poll=stop))
    assert "Waiting for the second opinion on 1 book" in seen[0]
    assert world.state.get_run(s.run_id)["status"] == "stopped"
    assert world.state.is_pending(book(world)["id"])   # the next run applies the answer


def test_a_batch_that_is_never_answered_does_not_hold_the_run_for_ever(world):
    rv = SlowBatch(accept, after=10_000)
    s = world.run({"fantasy": 2}, rv)
    assert len(rv.collected) == 3600 // runner.BATCH_POLL
    assert s.pending == {"fantasy": 1} and world.state.get_run(s.run_id)["status"] == "short"


def test_a_batch_that_cannot_be_asked_is_given_up_with_one_error(world):
    def broken():
        raise RuntimeError("batch not found")

    rv = SlowBatch(accept, on_poll=broken)
    s = world.run({"fantasy": 2}, rv)
    assert len(rv.collected) == runner.BATCH_FAILURES
    assert [e for e in s.errors if "batch not found" in e] == ["batch batch_1: batch not found"]
    assert world.state.get_run(s.run_id)["status"] == "short"


def test_an_entry_without_an_answer_is_sent_again_and_waited_for(world):
    rv = SlowBatch(lambda number: "the batch entry expired" if number == 1 else opus("accept", 8.0))
    s = world.run({"fantasy": 2}, rv)
    assert len(rv.submitted) == 2 and s.quotas["fantasy"] == (2, 2)


def test_with_the_batch_off_nothing_left_over_is_sent_as_one(world):
    world.run({"fantasy": 1}, BatchReviewer())
    nid = world.state.add_novel(url="https://novelfull.com/left-over.html", site="novelfull.com",
                                title="Left Over", author="A", synopsis="s", genres=["Fantasy"],
                                chapters=200, rating=9.0, votes=500, rating_scale=10, status="completed")
    world.state.add_pending(nid, "a prompt that was never sent")
    world.cfg.review.use_batches = False
    rv = BatchReviewer()
    world.books = []
    world.run({"fantasy": 1}, rv)
    assert rv.submitted == [] and not world.state.is_pending(nid)
    assert world.state.get_novel(nid)["state"] == "inbox" and "Left Over" in rv.reviewed


def test_a_number_you_raise_during_the_wait_is_taken_up_at_once(world):
    reviewed_before_the_answer, raised = [], []

    def raise_once():
        for run_id in list(runner.live_versions()):
            if not raised:
                raised.append(run_id)
                world.state.raise_quota(run_id, "fantasy", 1)
                runner.get_control(run_id).request_edit(["fantasy"])

    def answer(number):
        reviewed_before_the_answer.extend(rv.reviewed)
        return opus("accept", 8.0)

    rv = SlowBatch(answer, after=4, on_poll=raise_once)
    s = world.run({"fantasy": 2}, rv)
    assert FANTASY[2] in reviewed_before_the_answer and s.quotas["fantasy"] == (3, 3)
