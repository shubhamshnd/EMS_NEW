"""Run: python test_app.py   (uses a simulated S7 PLC; needs no real PLC or database)"""
import json
import shutil
import struct
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from snap7.server import Server
from snap7.type import SrvArea

import psycopg2

from app import OPEN_POSTS, axis_ticks, create_app
import scanner as scanner_module
from config import Config, clean_times, find
from scanner import Scanner, Worker, decode, next_capture, now, plan
from store import Store, availability

PORT = 11102


def wait_for(check, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.05)
    raise AssertionError("timed out")


def test_shipped_config(path):
    cfg = Config(path)
    for p in cfg.data["plcs"]:
        blocks = plan(p["tags"])
        assert sum(len(b[3]) for b in blocks) == len(p["tags"])
        assert all(0 < size <= 200 for _, _, size, _ in blocks)
    raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    assert [p["tags"] for p in cfg.data["plcs"]] == [p["tags"] for p in raw["plcs"]], "tags must load unchanged"


def test_decode():
    data = struct.pack(">hif", -5, -70000, 1.5) + b"\x04" + struct.pack(">f", float("nan"))
    tag = lambda t, o: {"data_type": t, "offset": o}
    assert decode(tag("int", 100), data, 100) == -5
    assert decode(tag("dint", 102), data, 100) == -70000
    assert decode(tag("real", 106), data, 100) == 1.5
    assert decode({"data_type": "bool", "byte": 110, "bit": 2}, data, 100) == 1
    assert decode({"data_type": "bool", "byte": 110, "bit": 1}, data, 100) == 0
    assert decode(tag("real", 111), data, 100) is None


def test_app(path):
    server = Server(log=False)
    server.register_area(SrvArea.DB, 8, bytearray(struct.pack(">ff", 12.5, 99.0)))
    server.start(PORT)
    path.write_text('{"scan_interval": 0.5, "plcs": []}')
    config, store = Config(path), Store()  # store never started: samples just queue up
    store.record_status = lambda rows: {}
    scanner = Scanner(config, store)
    scanner.start()
    app = create_app(config, scanner, store, "s3cret ü")
    web, viewer = app.test_client(), app.test_client()
    try:
        plc = {"name": "SIM", "ip": "127.0.0.1", "port": PORT, "rack": 0, "slot": 1, "enabled": "on"}
        for url in [r.rule for r in app.url_map.iter_rules() if "POST" in r.methods and r.endpoint not in OPEN_POSTS]:
            assert viewer.post(url, data=plc).status_code == 302
            assert not config.data["plcs"], f"{url} changed the configuration without edit mode"
        assert "Not saved" in viewer.get("/configure/plcs").text
        web.post("/edit", data={"password": "wrong"})
        web.post("/configure/plcs", data=plc)
        assert not config.data["plcs"]
        for bad in ("//evil.example", "/\\evil.example", "http://evil.example"):
            assert web.post("/edit", data={"password": "s3cret ü", "next": bad}).location == "/"
        assert "Stop editing" in web.get("/").text and "Stop editing" not in viewer.get("/").text
        for _ in range(5):
            viewer.post("/edit", data={"password": "guess"}, environ_base={"REMOTE_ADDR": "10.0.0.9"})
        viewer.post("/edit", data={"password": "s3cret ü"}, environ_base={"REMOTE_ADDR": "10.0.0.9"})
        assert "Stop editing" not in viewer.get("/").text, "locked out after 5 wrong passwords"
        assert web.post("/configure/plcs", data=plc).status_code == 302
        assert web.post("/configure/plcs", data=plc).status_code == 400, "duplicate PLC"
        assert web.post("/configure/plcs", data=plc | {"name": "X", "ip": "nope"}).status_code == 400
        assert web.post("/configure/plcs", data=plc | {"name": "X"}, headers={"Origin": "http://evil.example"}).status_code == 403
        good = {"tag_name": "KWH", "db_number": 8, "data_type": "real", "offset": 0}
        assert web.post("/configure/tags?plc=SIM", data=good).status_code == 302
        assert web.post("/configure/tags?plc=SIM", data=good).status_code == 400, "duplicate tag"
        assert web.post("/configure/tags?plc=SIM", data=good | {"tag_name": "F", "data_type": "bool", "byte": 1, "bit": 8}).status_code == 400
        # A tag in a DB that does not exist must not take the good one down.
        assert web.post("/configure/tags?plc=SIM", data=good | {"tag_name": "LOST", "db_number": 77}).status_code == 302
        w = scanner.workers["SIM"]
        wait_for(lambda: w.values.get("KWH") == 12.5 and "LOST" in w.tag_errors)
        assert store.queue[-1][1:] == ("SIM", [("KWH", 12.5)])
        wait_for(lambda: scanner.status.get("SIM", {}).get("up"))
        assert "12.5" in web.get("/configure/tags?plc=SIM").text
        assert "1 of 2 tags cannot be read" in web.get("/status").text
        for url in ("/", "/configure/storage", "/configure/plcs", "/configure/plcs?plc=SIM", "/configure/tags?plc=SIM&tag=KWH", "/configure/timing"):
            assert web.get(url).status_code == 200, url
        assert web.get("/configure/plcs?plc=NOPE").status_code == 404
        assert web.post("/configure/tags?plc=SIM&tag=KWH", data=good | {"offset": 4}).status_code == 302
        w = scanner.workers["SIM"]
        wait_for(lambda: w.values.get("KWH") == 99.0)

        t = now()
        store.trend = lambda *a: ([(t - timedelta(hours=5), 1.0, 2.0, 3.0), (t, 4.0, 4.0, 4.0)], [(t, 4.0)])
        page = viewer.get("/history?plc=SIM&tag=KWH&range=24h").text
        assert '"gap": true' in page and "1 to 3" in page
        store.captured = lambda *a: [(t, 150.0), (t - timedelta(days=1), 100.0)]
        assert ">50<" in viewer.get("/history?plc=SIM&tag=KWH&range=captures").text

        def broken(*a):
            raise psycopg2.OperationalError("down")

        store.captured = broken
        assert "could not be read" in viewer.get("/history?plc=SIM&tag=KWH&range=captures").text
        assert viewer.get("/history?plc=SIM&tag=NOPE&range=24h").status_code == 404
        assert viewer.get("/history?plc=SIM&tag=KWH&range=x").status_code == 404

        server.stop()
        wait_for(lambda: w.error, 20)
        scanner.check()
        assert scanner.status["SIM"]["up"] is False and "DOWN" in web.get("/status").text

        assert web.post("/configure/timing", data={"scan_interval": 2, "status_check_minutes": 0}).status_code == 400
        assert config.data["scan_interval"] == 0.5, "invalid settings must change nothing"
        web.post("/configure/timing", data={"scan_interval": 2, "status_check_minutes": 10, "capture_times": ["06:00", "00:00", ""]})
        assert Config(path).data["capture_times"] == ["00:00", "06:00"]
        assert Config(path).data["status_check_minutes"] == 10
        web.post("/configure/tags/delete?plc=SIM&tag=LOST")
        assert not find(Config(path).data["plcs"][0]["tags"], "tag_name", "LOST")
        web.post("/configure/plcs/delete?plc=SIM")
        assert not config.data["plcs"] and not scanner.workers
        web.post("/edit/stop")
        web.post("/configure/plcs", data=plc)
        assert not config.data["plcs"], "edit mode ended"
        no_password = create_app(config, scanner, store).test_client()
        no_password.post("/edit", data={"password": ""})
        assert "Stop editing" not in no_password.get("/").text, "an empty password must not unlock editing"
    finally:
        server.stop()


def test_availability():
    t = datetime(2026, 1, 1, tzinfo=timezone.utc)
    at = lambda h: t + timedelta(hours=h)
    # up before and into the window, 1 h down, 1 h without data, still down 1 h, up again
    r = availability([(True, at(-5), at(4)), (False, at(4), at(5)), (False, at(6), at(7)), (True, at(7), at(99))], t, at(10))
    assert [round(r[k], 6) for k in ("up", "down", "nodata", "uptime")] == [70, 20, 10, round(700 / 9, 6)]
    assert (r["outages"], r["downtime"], len(r["segments"])) == (1, 7200, 4)
    assert availability([], t, at(1))["uptime"] is None


def test_next_capture():
    local = lambda *a: datetime(*a).astimezone()
    times = clean_times(["18:30", "00:00", " 0:00 ", ""])
    assert times == ["00:00", "18:30"]
    assert next_capture(times, local(2026, 12, 31, 18, 30)) == local(2027, 1, 1)
    assert next_capture(times, local(2026, 12, 31, 0, 0)) == local(2026, 12, 31, 18, 30)
    assert next_capture(["00:00"], local(2026, 12, 31, 23, 59, 59)) == local(2027, 1, 1)
    assert next_capture([], now()) is None
    try:
        clean_times(["24:00"])
    except ValueError:
        pass
    else:
        raise AssertionError("24:00 accepted")


def test_capture():
    """Captured on time between two far-apart scans; and taken late, once, when the PLC returns."""
    plc = {"name": "CAP", "ip": "127.0.0.1", "port": PORT + 1, "rack": 0, "slot": 1,
           "tags": [{"tag_name": "A", "db_number": 1, "offset": 0, "data_type": "real"}]}
    real, retry = scanner_module.next_capture, scanner_module.CAPTURE_RETRY_SECONDS
    scanner_module.CAPTURE_RETRY_SECONDS = 0.5
    server = worker = None
    try:
        for plc_is_up in (True, False):
            store, at = Store(), now() + timedelta(seconds=2)
            scanner_module.next_capture = lambda times, after: at if after < at else None

            def serve():
                s = Server(log=False)
                s.register_area(SrvArea.DB, 1, bytearray(struct.pack(">f", 7.5)))
                s.start(plc["port"])
                return s

            server = serve() if plc_is_up else None
            worker = Worker(plc, 3600, store, ["00:00"])
            worker.start()
            if not plc_is_up:
                time.sleep(3)
                assert not store.captures
                server = serve()
            wait_for(lambda: store.captures, 15)
            time.sleep(1)
            assert len(store.captures) == 1
            scheduled, ts, name, values = store.captures[0]
            assert (scheduled, name, values) == (at, "CAP", [("A", 7.5)])
            late = (ts - at).total_seconds()
            assert 0 <= late < 0.25 if plc_is_up else late > 0.5, late
            worker.stop.set()
            worker.join(10)
            server.stop()
    finally:
        scanner_module.next_capture, scanner_module.CAPTURE_RETRY_SECONDS = real, retry
        if worker:
            worker.stop.set()
        if server:
            server.stop()


def test_value_display():
    show = create_app(None, None, None).jinja_env.filters["value"]
    real = lambda v: struct.unpack(">f", struct.pack(">f", v))[0]  # what a PLC REAL really holds
    for v, text in ((9.999802e-17, "0"), (-3.9e-16, "0"), (0.00001, "0.00001"), (0.0, "0"), (12443983, "12443983"),
                    (1618135, "1618135"), (999999.9, "999999.9"), (202259.9, "202259.9"), (100, "100"), (2.6, "2.6"),
                    (-0.892, "-0.892")):
        assert show(real(v)) == text, (v, show(real(v)))
    assert show(7) == 7


def test_axis_ticks():
    start = datetime(2026, 5, 1, 13, 20).astimezone()
    ticks = axis_ticks(start, start + timedelta(hours=10), 4 * 3600, "%H:%M")
    assert [t[1] for t in ticks] == ["16:00", "20:00"] and abs(ticks[0][0] - 160 / 600) < 1e-9


def test_shared_connection():
    """Entries on one device use one connection, survive each other leaving, and all recover after it drops."""
    server = Server(log=False)
    for db in (1, 2):
        server.register_area(SrvArea.DB, db, bytearray(struct.pack(">f", db)))
    server.start(PORT + 2)
    entry = lambda n: {"name": f"P{n}", "ip": "127.0.0.1", "port": PORT + 2, "rack": 0, "slot": 1,
                       "tags": [{"tag_name": "A", "db_number": n, "offset": 0, "data_type": "real"}]}
    a, b = (Worker(entry(n), 0.5, Store()) for n in (1, 2))
    try:
        assert a.link is b.link
        a.start(), b.start()
        both = lambda: a.values.get("A") == 1.0 and b.values.get("A") == 2.0
        wait_for(both)
        assert server.get_status()[2] == 1, "one connection for both"
        link = a.link
        with link.lock:
            link.client.disconnect()
        a.values, b.values = {}, {}
        wait_for(both)
        a.stop.set()
        a.join(5)
        b.values = {}
        wait_for(lambda: b.values)
        assert link.client.get_connected() and link.users == 1
    finally:
        for w in (a, b):
            w.stop.set()
            w.join(5)
        server.stop()
    assert not link.client.connected and link.address not in link.open_links


def test_buffer_limit():
    store = Store()
    store.MAX_BUFFERED = 5
    for i in range(4):
        store.add(i, "P", [("a", 1), ("b", 2)])
    assert (store.buffered, store.dropped, store.queue[0][0]) == (4, 4, 2)


if __name__ == "__main__":
    tmp = Path(tempfile.mkdtemp())
    try:
        test_shipped_config(Path(__file__).with_name("historian_config.example.json"))
        test_decode()
        test_value_display()
        test_availability()
        test_axis_ticks()
        test_next_capture()
        test_shared_connection()
        test_capture()
        test_buffer_limit()
        test_app(tmp / "config.json")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("all tests passed")
