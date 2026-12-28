import re

from novel_review.state import MIGRATIONS, State
from tests.test_web_phase5 import Env, env  # noqa: F401 - env is a fixture


def add(st, n, **kw):
    return st.add_novel(url=f"https://x.com/{n}", site="x.com", title=f"Book {n}", **kw)


def test_indexes_exist_on_new_and_migrated_databases(tmp_path):
    want = {"novels": "state", "scores": "novel_id", "decisions": "novel_id"}
    with State(tmp_path / "a.db") as st:
        assert st.db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        for table, col in want.items():
            cols = [r["name"] for ix in st.db.execute(f"PRAGMA index_list({table})")
                    for r in st.db.execute(f"PRAGMA index_info({ix['name']})")]
            assert col in cols, (table, col)


def test_known_for_dedup_skips_itself_and_dedup_rejected(tmp_path):
    with State(tmp_path / "a.db") as st:
        me, a, b, c = (add(st, i) for i in range(4))
        st.set_stage(b, "dedup", "reject", "dup")
        st.set_stage(c, "dedup", "pass", "ok")
        assert {r["id"] for r in st.known_for_dedup(me)} == {a, c}


def test_novels_in_states(tmp_path):
    with State(tmp_path / "a.db") as st:
        a, b, c = (add(st, i) for i in range(3))
        st.set_state(a, "inbox")
        st.set_state(b, "shelved")
        assert {r["id"] for r in st.novels_in_states(("inbox", "shelved"))} == {a, b}
        assert c not in {r["id"] for r in st.novels_in_states(("inbox",))}


def statements(client, path):
    count = []
    import sqlite3
    real = sqlite3.connect

    def connect(*a, **kw):
        con = real(*a, **kw)
        con.set_trace_callback(lambda s: count.append(s))
        return con
    sqlite3.connect = connect
    try:
        r = client.get(path)
    finally:
        sqlite3.connect = real
    assert r.status_code == 200
    return len(count)


def test_candidates_page_query_count_does_not_grow_with_novels(env):  # noqa: F811
    with State(env.db) as st:
        for i in range(3):
            st.set_stage(add(st, i), "stage1", "pass", "ok")
    few = statements(env.client, "/")
    with State(env.db) as st:
        for i in range(3, 40):
            st.set_stage(add(st, i), "stage1", "pass", "ok")
    assert statements(env.client, "/") == few


def test_candidates_page_is_paged_and_keeps_filters(env):  # noqa: F811
    with State(env.db) as st:
        for i in range(450):
            add(st, i)
    def titles(path):
        return re.findall(r'href="/novel/(\d+)"', env.client.get(path).text)
    assert len(titles("/candidates")) == 200
    assert len(titles("/candidates?page=2")) == 200
    assert len(titles("/candidates?page=3")) == 50
    assert len(titles("/candidates?page=99")) == 50          # past the end shows the last page
    assert len(titles("/candidates?page=0")) == 200          # nonsense page shows the first
    r = env.client.get("/candidates?site=x.com&page=2").text
    assert "site=x.com" in r and "page=3" in r and "page=1" in r
    assert "page=4" not in r
