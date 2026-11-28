"""The web server's safety checks, plus moving data and updating the app."""

import io
import json
import tarfile
import threading
import urllib.error
import urllib.request

import pytest
from conftest import FakeResponse


@pytest.fixture(scope="module")
def server(on):
    cfg = on.load_config()
    cfg["port"] = 0
    kiwix = on.Kiwix(cfg["kiwix_port"])
    app = on.App(
        cfg,
        kiwix,
        on.Updater(cfg, kiwix),
        on.MapUpdater(cfg),
        on.Lessons(cfg),
        on.archive_store.Archives(cfg, on.DATA, on.save_config),
    )
    # Bind first to learn the port, because the Host check is built from it.
    srv = on.ThreadingHTTPServer(("127.0.0.1", 0), on.BaseHTTPRequestHandler)
    port = srv.server_address[1]
    cfg["port"] = port
    srv.RequestHandlerClass = on.make_handler(app)  # the Host check uses the real port
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{port}"
    srv.shutdown()


def call(url, method="GET", body=None, host=None):
    req = urllib.request.Request(
        url,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"},
    )
    if host:
        req.add_header("Host", host)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_other_websites_cannot_reach_the_app(server):
    assert call(server + "/api/ping")[0] == 200
    assert call(server + "/api/ping", host="evil.example:80")[0] == 403


def test_static_files_cannot_escape_the_app_folder(server):
    assert call(server + "/static/style.css")[0] == 200
    assert call(server + "/static/../offlinenalanda.py")[0] == 404
    assert call(server + "/static/%2e%2e/offlinenalanda.py")[0] == 404
    assert call(server + "/vendor/..%2F..%2Fconfig.json")[0] == 404


def test_chats_save_load_and_reject_bad_ids(server):
    cid = "0c1d2e3f-aaaa-4bbb-8ccc-123456789abc"
    assert (
        call(
            f"{server}/api/chats/{cid}",
            "PUT",
            {"title": "Hi", "messages": [{"role": "user", "content": "x"}]},
        )[0]
        == 200
    )
    status, body = call(f"{server}/api/chats/{cid}")
    assert status == 200 and json.loads(body)["title"] == "Hi"
    assert call(f"{server}/api/chats/..%2F..%2Fconfig", "PUT", {})[0] == 404
    assert call(f"{server}/api/chats/{cid}", "DELETE")[0] == 200
    assert call(f"{server}/api/chats/{cid}")[0] == 404


def release_tarball(version):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, data in {
            "offlinenalanda.py": f"VERSION = '{version}'\n",
            "static/style.css": "body{}",
        }.items():
            info = tarfile.TarInfo(f"offlinenalanda-{version}/{name}")
            info.size = len(data)
            t.addfile(info, io.BytesIO(data.encode()))
    return buf.getvalue()


def test_update_installs_a_release_and_rollback_undoes_it(on, monkeypatch):
    monkeypatch.setattr(
        on, "http_get", lambda url, **k: FakeResponse(release_tarball("9.9.9"))
    )
    monkeypatch.setattr(on, "running_url", lambda cfg: None)
    app_dir = on.HOME / "app"
    app_dir.mkdir(exist_ok=True)
    (app_dir / "offlinenalanda.py").write_text("VERSION = 'old'\n")
    on.swap_in(on.download_app("v9.9.9"))
    assert "9.9.9" in (app_dir / "offlinenalanda.py").read_text()
    assert (
        on.HOME / "app.previous" / "offlinenalanda.py"
    ).read_text() == "VERSION = 'old'\n"
    on.cmd_rollback(None)
    assert (app_dir / "offlinenalanda.py").read_text() == "VERSION = 'old'\n"


def test_update_refuses_a_download_without_the_app(on, monkeypatch):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        info = tarfile.TarInfo("evil-1.0/README")
        info.size = 2
        t.addfile(info, io.BytesIO(b"hi"))
    monkeypatch.setattr(on, "http_get", lambda url, **k: FakeResponse(buf.getvalue()))
    with pytest.raises(RuntimeError):
        on.download_app("v1.0")


class Stub:
    proc = None

    def stop(self):
        pass

    def restart(self):
        pass


def test_moving_data_moves_everything_and_remembers_where(on, monkeypatch, tmp_path):
    for part in ("library", "maps"):
        (on.DATA / part).mkdir(parents=True, exist_ok=True)
        (on.DATA / part / f"{part}.bin").write_bytes(b"x" * 1000)
    app = type(
        "App", (), {"kiwix": Stub(), "lessons": Stub(), "cfg": on.load_config()}
    )()
    restarted = []
    monkeypatch.setattr(on, "restart_self", lambda app: restarted.append(True))
    monkeypatch.setattr(on.time, "sleep", lambda s: None)
    drive = tmp_path / "drive"
    drive.mkdir()
    on.move_data(app, drive)
    target = drive / "OfflineNalanda Data"
    assert (target / "library" / "library.bin").exists() and (
        target / "maps" / "maps.bin"
    ).exists()
    assert not (on.DATA / "library").exists()
    assert json.loads(on.CONFIG_FILE.read_text())["data_dir"] == str(target)
    assert restarted == [True]
    on.PAUSE.clear()
    # Put things back for the other tests.
    for part in ("library", "maps"):
        (target / part).rename(on.DATA / part)
    cfg = on.load_config()
    cfg.pop("data_dir", None)
    on.save_config(cfg)


def test_moving_data_stops_safely_when_the_drive_is_too_small(
    on, monkeypatch, tmp_path
):
    (on.DATA / "library").mkdir(parents=True, exist_ok=True)
    (on.DATA / "library" / "big.bin").write_bytes(b"x" * 1000)
    app = type(
        "App", (), {"kiwix": Stub(), "lessons": Stub(), "cfg": on.load_config()}
    )()
    monkeypatch.setattr(on.time, "sleep", lambda s: None)
    monkeypatch.setattr(on, "same_device", lambda a, b: False)
    monkeypatch.setattr(
        on.shutil, "disk_usage", lambda p: type("U", (), {"free": 10})()
    )
    drive = tmp_path / "small"
    drive.mkdir()
    on.move_data(app, drive)
    assert on.MOVE_STATE["status"] == "error"
    assert (on.DATA / "library" / "big.bin").exists()
    assert not (drive / "OfflineNalanda Data").exists()  # nothing left behind
    assert not on.PAUSE.is_set()
