"""Run: python test_app.py   (uses a simulated S7 PLC; needs no real PLC or database)"""
import json
import shutil
import struct
import tempfile
import time
from pathlib import Path

from snap7.server import Server
from snap7.type import SrvArea

from app import create_app
from config import Config, find
from scanner import Scanner, decode, plan
from store import Store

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
    web = create_app(config, scanner, store).test_client()
    try:
        plc = {"name": "SIM", "ip": "127.0.0.1", "port": PORT, "rack": 0, "slot": 1, "enabled": "on"}
        assert web.post("/plcs", data=plc).status_code == 302
        assert web.post("/plcs", data=plc).status_code == 400, "duplicate PLC"
        assert web.post("/plcs", data=plc | {"name": "X", "ip": "nope"}).status_code == 400
        assert web.post("/plcs", data=plc | {"name": "X"}, headers={"Origin": "http://evil.example"}).status_code == 403
        good = {"tag_name": "KWH", "db_number": 8, "data_type": "real", "offset": 0}
        assert web.post("/plc/SIM/tags", data=good).status_code == 302
        assert web.post("/plc/SIM/tags", data=good).status_code == 400, "duplicate tag"
        assert web.post("/plc/SIM/tags", data=good | {"tag_name": "F", "data_type": "bool", "byte": 1, "bit": 8}).status_code == 400
        # A tag in a DB that does not exist must not take the good one down.
        assert web.post("/plc/SIM/tags", data=good | {"tag_name": "LOST", "db_number": 77}).status_code == 302
        w = scanner.workers["SIM"]
        wait_for(lambda: w.values.get("KWH") == 12.5 and "LOST" in w.tag_errors)
        assert store.queue[-1][1:] == ("SIM", [("KWH", 12.5)])
        wait_for(lambda: scanner.status.get("SIM", {}).get("up"))
        page = web.get("/plc/SIM").text
        assert "12.5" in page and "1 tag errors" in page
        assert web.post("/plc/SIM/tags", data=good | {"original": "KWH", "offset": 4}).status_code == 302
        w = scanner.workers["SIM"]
        wait_for(lambda: w.values.get("KWH") == 99.0)

        server.stop()
        wait_for(lambda: w.error, 20)
        scanner.check()
        assert scanner.status["SIM"]["up"] is False and "Offline" in web.get("/").text

        assert web.post("/settings", data={"scan_interval": 2, "status_check_minutes": 0}).status_code == 302
        assert config.data["scan_interval"] == 0.5, "invalid settings must change nothing"
        web.post("/settings", data={"scan_interval": 2, "status_check_minutes": 10})
        assert Config(path).data["status_check_minutes"] == 10
        web.post("/plc/SIM/tags/delete", data={"tag_name": "LOST"})
        assert not find(Config(path).data["plcs"][0]["tags"], "tag_name", "LOST")
        web.post("/plc/SIM/delete")
        assert not config.data["plcs"] and not scanner.workers
    finally:
        server.stop()


def test_buffer_limit():
    store = Store()
    store.MAX_BUFFERED = 5
    for i in range(4):
        store.add(i, "P", [("a", 1), ("b", 2)])
    assert (store.buffered, store.dropped, store.queue[0][0]) == (4, 4, 2)


if __name__ == "__main__":
    tmp = Path(tempfile.mkdtemp())
    try:
        test_shipped_config(Path(__file__).with_name("historian_config.json"))
        test_decode()
        test_buffer_limit()
        test_app(tmp / "config.json")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("all tests passed")
