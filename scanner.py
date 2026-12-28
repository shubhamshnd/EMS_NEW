"""One scan thread per PLC, plus one periodic reachability checker. Only ever reads from the PLCs."""
import collections
import logging
import math
import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import snap7

from config import SIZES

log = logging.getLogger("scanner")
logging.getLogger("snap7").setLevel(logging.CRITICAL)  # failures are reported once by us instead

FORMATS = {"int": ">h", "word": ">H", "dint": ">i", "dword": ">I", "real": ">f"}
MAX_BLOCK = 200  # bytes; fits one request at the smallest S7 PDU (240)
MAX_GAP = 32  # unused bytes worth reading to save a round trip
RECONNECT_SECONDS = 10


def now():
    return datetime.now(timezone.utc)


def start_of(tag):
    return tag["byte"] if tag["data_type"] == "bool" else tag["offset"]


def plan(tags):
    """Group tags into contiguous reads: [(db, start, size, tags)]."""
    blocks = []
    for t in sorted(tags, key=lambda t: (t["db_number"], start_of(t))):
        start, end = start_of(t), start_of(t) + SIZES[t["data_type"]]
        if blocks:
            b = blocks[-1]
            if b[0] == t["db_number"] and start - b[2] <= MAX_GAP and end - b[1] <= MAX_BLOCK:
                b[2] = max(b[2], end)
                b[3].append(t)
                continue
        blocks.append([t["db_number"], start, end, [t]])
    return [(db, start, end - start, ts) for db, start, end, ts in blocks]


def decode(tag, data, base):
    """Value of a tag, or None when a REAL holds NaN/infinity."""
    at = start_of(tag) - base
    if tag["data_type"] == "bool":
        return data[at] >> tag["bit"] & 1
    value = struct.unpack_from(FORMATS[tag["data_type"]], data, at)[0]
    return value if math.isfinite(value) else None


class Worker(threading.Thread):
    def __init__(self, plc, interval, store):
        super().__init__(daemon=True, name=f"scan-{plc['name']}")
        self.plc, self.interval, self.store = plc, interval, store
        self.blocks = plan(plc["tags"])
        self.stop = threading.Event()
        self.client = snap7.Client()
        self.times = collections.deque(maxlen=60)  # ms, successful scans
        self.last_scan = self.error = None
        self.missed = 0
        self.values = {}  # tag -> value
        self.tag_errors = {}  # tag -> message

    def scan(self):
        if not self.client.get_connected():
            self.client.connect(self.plc["ip"], self.plc["rack"], self.plc["slot"], self.plc.get("port", 102))
        ts, began = now(), time.perf_counter()
        values, errors = {}, {}
        for db, start, size, tags in self.blocks:
            try:
                data = self.client.db_read(db, start, size)
            except Exception as e:
                if not self.client.get_connected():
                    raise
                # The PLC answered but refused this block (missing DB, DB too short, optimized access).
                errors.update({t["tag_name"]: str(e) for t in tags})
                continue
            for t in tags:
                value = decode(t, data, start)
                if value is None:
                    errors[t["tag_name"]] = "Not a valid number (NaN)"
                else:
                    values[t["tag_name"]] = value
        self.times.append((time.perf_counter() - began) * 1000)
        self.last_scan, self.values, self.tag_errors = ts, values, errors
        if values:
            self.store.add(ts, self.plc["name"], list(values.items()))

    def run(self):
        due = time.monotonic()
        try:
            while not self.stop.wait(max(0, due - time.monotonic())):
                try:
                    self.scan()
                    if self.error:
                        log.info("%s: scanning again", self.plc["name"])
                    self.error = None
                    due += self.interval
                    late = time.monotonic() - due
                    if late > 0:  # stay on the time grid instead of bunching up scans
                        skipped = int(late // self.interval) + 1
                        self.missed += skipped
                        due += skipped * self.interval
                except Exception as e:
                    if not self.error:
                        log.warning("%s: scan failed: %s", self.plc["name"], e)
                    self.error = str(e) or type(e).__name__
                    self.values, self.tag_errors = {}, {}
                    self.client.disconnect()
                    due = time.monotonic() + max(self.interval, RECONNECT_SECONDS)
        finally:
            self.client.disconnect()


def reachable(plc):
    """Latency in ms of a TCP connect to the S7 port, or None."""
    began = time.perf_counter()
    try:
        socket.create_connection((plc["ip"], plc.get("port", 102)), timeout=3).close()
    except OSError:
        return None
    return (time.perf_counter() - began) * 1000


class Scanner:
    def __init__(self, config, store):
        self.config, self.store = config, store
        self.workers = {}
        self.status = {}  # plc -> dict(up, latency, checked, since)
        self.lock = threading.Lock()
        self.wake = threading.Event()

    def start(self):
        self.sync()
        threading.Thread(target=self.check_loop, daemon=True, name="status").start()

    def sync(self):
        """Start, stop or restart only the workers whose configuration changed."""
        with self.lock:
            cfg = self.config.data
            want = {p["name"]: (p, p.get("scan_interval", cfg["scan_interval"]))
                    for p in cfg["plcs"] if p["enabled"]}
            for name, w in list(self.workers.items()):
                if want.get(name) != (w.plc, w.interval):
                    w.stop.set()
                    del self.workers[name]
            for name, (plc, interval) in want.items():
                if name not in self.workers:
                    self.workers[name] = w = Worker(plc, interval, self.store)
                    w.start()
        self.wake.set()

    def check(self):
        plcs = [p for p in self.config.data["plcs"] if p["enabled"]]
        if not plcs:
            self.status = {}
            return
        with ThreadPoolExecutor(min(32, len(plcs))) as pool:
            latencies = list(pool.map(reachable, plcs))
        ts, valid = now(), self.config.data["status_check_minutes"] * 60
        rows = [(ts, p["name"], ms is not None, ms, valid) for p, ms in zip(plcs, latencies)]
        since = self.store.record_status(rows)
        self.status = {plc: {"up": up, "latency": ms, "checked": ts, "since": since.get(plc)}
                       for ts, plc, up, ms, _ in rows}

    def check_loop(self):
        while True:
            self.wake.clear()
            try:
                self.check()
            except Exception:
                log.exception("status check failed")
            self.wake.wait(self.config.data["status_check_minutes"] * 60)
