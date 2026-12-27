import io
import logging
import os
import subprocess
import sys
import threading

import yaml
from fastapi.testclient import TestClient

from novel_review import engine, runner
from novel_review.cli import watch_parent
from novel_review.config import load_config
from novel_review.state import State
from novel_review.web import create_app


def _cfg(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"download": {"library_dir": str(lib)},
                                     "categories": {"fantasy": {"genres": ["fantasy"]}}}), encoding="utf-8")
    return path, lib


def test_watch_parent_calls_back_on_eof():
    done = threading.Event()
    watch_parent(io.StringIO("some bytes\nthen eof"), done.set)
    assert done.is_set()


def test_watch_parent_calls_back_when_stream_is_broken():
    class Broken:
        def read(self, n=-1):
            raise ValueError("I/O operation on closed file")
    done = threading.Event()
    watch_parent(Broken(), done.set)
    assert done.is_set()


def test_watch_parent_without_a_stdin_stream_warns_and_keeps_serving(caplog):
    # windowed (PyInstaller --noconsole) builds have sys.stdin = None: no way to see the parent go
    done = threading.Event()
    with caplog.at_level(logging.WARNING, logger="novel_review.cli"):
        watch_parent(None, done.set)
    assert not done.is_set()
    assert "stdin" in caplog.text


def test_run_active_follows_the_lock(tmp_path):
    path, lib = _cfg(tmp_path)
    cfg = load_config(path)
    assert runner.run_active(cfg) is False
    (lib / "_run.lock").write_text(str(os.getpid()))
    assert runner.run_active(cfg) is True
    (lib / "_run.lock").write_text("not a pid")
    assert runner.run_active(cfg) is False


def test_run_active_endpoint(tmp_path):
    path, lib = _cfg(tmp_path)
    client = TestClient(create_app(tmp_path / "t.db", path,
                                   allowed_hosts=["127.0.0.1", "localhost", "[::1]", "testserver"]))
    assert client.get("/run-active").json() == {"active": False}
    (lib / "_run.lock").write_text(str(os.getpid()))
    assert client.get("/run-active").json() == {"active": True}
    assert client.get("/run-active", headers={"sec-fetch-site": "cross-site"}).status_code == 200


def test_a_paused_run_does_not_ask_before_closing(tmp_path):
    path, lib = _cfg(tmp_path)
    client = TestClient(create_app(tmp_path / "t.db", path))
    (lib / "_run.lock").write_text(str(os.getpid()))
    ctrl = runner.RunControl()
    runner.register_control(1, ctrl)

    def asks():
        return client.get("/run-active").json()["active"]
    try:
        assert asks()
        ctrl.mark_download_started(5)
        ctrl.pause()
        assert asks()                                  # not at a checkpoint yet
        ctrl._paused_entered = True
        assert asks()                                  # a book is still coming in
        ctrl.mark_download_finished(5)
        assert not asks()
        ctrl.resume()
        assert asks()
    finally:
        runner.unregister_control(1, ctrl)


def test_run_active_endpoint_without_config(tmp_path):
    client = TestClient(create_app(tmp_path / "t.db", tmp_path / "missing.yaml"))
    assert client.get("/run-active").json() == {"active": False}


def test_lncrawl_runs_without_console_window_on_windows(monkeypatch):
    seen = {}

    def run(cmd, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(engine, "_execute", run)
    monkeypatch.setattr(engine, "_NO_WINDOW", {"creationflags": 0x08000000})
    engine._run(["info"], "lncrawl", 5)
    assert seen["creationflags"] == 0x08000000
    seen.clear()
    monkeypatch.setattr(engine, "_NO_WINDOW", {})
    engine._run(["info"], "lncrawl", 5)
    assert "creationflags" not in seen


def test_no_window_flag_is_set_only_on_windows():
    assert engine._NO_WINDOW == ({"creationflags": 0x08000000} if os.name == "nt" else {})


def _running_run(db):
    with State(db) as st:
        return st.start_run({"fantasy": 1})


def test_release_on_exit_frees_our_own_lock_and_closes_running_runs(tmp_path):
    path, lib = _cfg(tmp_path)
    cfg = load_config(path)
    rid = _running_run(tmp_path / "t.db")
    (lib / "_run.lock").write_text(str(os.getpid()))
    with State(tmp_path / "t.db") as st:
        assert runner.release_on_exit(st, cfg) is True
        run = st.get_run(rid)
    assert not (lib / "_run.lock").exists()
    assert run["status"] == "paused" and run["finished"] is None and "interrupted" in run["summary"]
    assert runner.run_active(cfg) is False


def test_release_on_exit_leaves_someone_elses_lock_and_runs_alone(tmp_path):
    path, lib = _cfg(tmp_path)
    cfg = load_config(path)
    rid = _running_run(tmp_path / "t.db")
    other = os.getpid() + 1
    (lib / "_run.lock").write_text(str(other))   # e.g. a scheduled CLI run
    with State(tmp_path / "t.db") as st:
        assert runner.release_on_exit(st, cfg) is False
        assert st.get_run(rid)["status"] == "running"
    assert (lib / "_run.lock").read_text() == str(other)


def test_release_on_exit_without_a_lock_changes_nothing(tmp_path):
    path, _ = _cfg(tmp_path)
    cfg = load_config(path)
    rid = _running_run(tmp_path / "t.db")
    with State(tmp_path / "t.db") as st:
        assert runner.release_on_exit(st, cfg) is False
        assert st.get_run(rid)["status"] == "running"


def test_serve_with_exit_with_parent_releases_the_lock_when_the_server_stops(tmp_path, monkeypatch):
    import uvicorn

    from novel_review import cli
    path, lib = _cfg(tmp_path)
    cfg = load_config(path)
    db = tmp_path / "t.db"
    rid = _running_run(db)
    (lib / "_run.lock").write_text(str(os.getpid()))   # a run started by this server's own thread

    class FakeServer:
        def __init__(self, config):
            self.should_exit = False

        def run(self):
            pass

    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    args = cli.argparse.Namespace(db=str(db), config=str(path), host="127.0.0.1", port=0,
                                  exit_with_parent=True)
    assert cli.cmd_serve(args, cfg) == 0
    assert not (lib / "_run.lock").exists()
    with State(db) as st:
        assert st.get_run(rid)["status"] == "paused"


def test_serve_exits_when_its_stdin_closes(tmp_path):
    """The shell's core guarantee: closing the pipe stops a real server process."""
    path, _ = _cfg(tmp_path)
    code = "import sys; from novel_review.cli import main; sys.exit(main())"
    proc = subprocess.Popen(
        [sys.executable, "-c", code, "--config", str(path), "--db", str(tmp_path / "t.db"),
         "serve", "--port", "0", "--exit-with-parent"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        cwd=tmp_path, env={**os.environ, "PYTHONUTF8": "1"})
    seen = []
    ready = threading.Event()

    def pump():
        for line in proc.stderr:
            seen.append(line)
            if "Uvicorn running" in line:
                ready.set()

    threading.Thread(target=pump, daemon=True).start()
    try:
        assert ready.wait(30), "the server did not start:\n" + "".join(seen)
        assert proc.poll() is None
        proc.stdin.close()
        assert proc.wait(timeout=10) == 0, "".join(seen)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        proc.stdout.close()
        proc.stderr.close()


def test_serve_starts_without_a_config_file_but_other_commands_do_not(tmp_path, monkeypatch, capsys):
    from novel_review import cli
    seen = {}
    monkeypatch.setattr(cli, "setup_logging", lambda db: None)
    monkeypatch.setattr(cli, "cmd_serve", lambda args, cfg: seen.update(cfg=cfg) or 0)
    base = ["--config", str(tmp_path / "none.yaml"), "--db", str(tmp_path / "t.db")]
    assert cli.main([*base, "serve"]) == 0
    assert seen == {"cfg": None}
    assert cli.main([*base, "status"]) == 2
    assert "cannot read config" in capsys.readouterr().out


def test_default_desktop_config_loads():
    from pathlib import Path
    desktop_dir = Path(__file__).resolve().parent.parent / "desktop"
    for name, expected_lang in [("default-config.yaml", "en"), ("default-config.ru.yaml", "ru")]:
        seed = desktop_dir / name
        raw_text = seed.read_text(encoding="utf-8")
        assert "@LIBRARY_DIR@" in raw_text, f"{name} missing @LIBRARY_DIR@ placeholder"
        cfg = load_config(seed)
        assert cfg.language == expected_lang
        assert cfg.categories and cfg.default_quota
        assert cfg.download.library_dir  # the desktop shell fills in the placeholder when copying


def test_versions_are_in_sync():
    import json
    import re
    from pathlib import Path

    import novel_review

    root = Path(__file__).resolve().parent.parent
    pyproject_ver = re.search(
        r'(?m)^version\s*=\s*"([^"]+)"', (root / "pyproject.toml").read_text(encoding="utf-8")
    )
    cargo_ver = re.search(
        r'(?m)^version\s*=\s*"([^"]+)"',
        (root / "desktop" / "src-tauri" / "Cargo.toml").read_text(encoding="utf-8"),
    )
    tauri_conf = json.loads(
        (root / "desktop" / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8")
    )
    readme_ver = re.search(
        r"\*\*Status:\*\*.*?\((\d+\.\d+\.\d+)\)",
        (root / "README.md").read_text(encoding="utf-8"),
    )
    assert pyproject_ver and cargo_ver and readme_ver
    versions = {
        "pyproject.toml": pyproject_ver.group(1),
        "novel_review.__version__": novel_review.__version__,
        "tauri.conf.json": tauri_conf["version"],
        "Cargo.toml": cargo_ver.group(1),
        "README.md": readme_ver.group(1),
    }
    assert len(set(versions.values())) == 1, f"version mismatch: {versions}"


def test_tauri_csp_and_error_page_script():
    import json
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    tauri_conf = json.loads(
        (root / "desktop" / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8")
    )
    csp = tauri_conf.get("app", {}).get("security", {}).get("csp")
    assert isinstance(csp, str) and "default-src 'self'" in csp

    error_html = (root / "desktop" / "ui" / "error.html").read_text(encoding="utf-8")
    assert 'src="error.js"' in error_html
    assert (root / "desktop" / "ui" / "error.js").is_file()
    for body in re.findall(r"<script\b[^>]*>(.*?)</script>", error_html, flags=re.IGNORECASE | re.DOTALL):
        assert body.strip() == "", f"inline script found in error.html: {body!r}"
