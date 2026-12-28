"""One scan thread per PLC, plus one periodic reachability checker. Only ever reads from the PLCs."""
import collections
import logging
import math
import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import snap7

from config import SIZES

log = logging.getLogger("scanner")
logging.getLogger("snap7").setLevel(logging.CRITICAL)  # failures are reported once by us instead

FORMATS = {"int": ">h", "word": ">H", "dint": ">i", "dword": ">I", "real": ">f"}
MAX_BLOCK = 200  # bytes; fits one request at the smallest S7 PDU (240)
MAX_GAP = 32  # unused bytes worth reading to save a round trip
RECONNECT_SECONDS = 10
LINK_REST_SECONDS = 3  # after a failed connection attempt; shorter than any retry
CAPTURE_RETRY_SECONDS = 5
CAPTURE_GRACE_SECONDS = 15 * 60  # keep trying this long after the scheduled time, then report it missed
CAPTURE_WARMUP_SECONDS = 10  # prove the connection works shortly before a capture
CAPTURE_HOLD_SECONDS = 1  # start no ordinary scan this close to a capture


def now():
    return datetime.now(timezone.utc)


def next_capture(times, after):
    """First moment later than `after` when the server's clock shows one of the HH:MM times; None without times."""
    today = after.astimezone().replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
    moments = [(today + timedelta(days=d, hours=int(t[:2]), minutes=int(t[3:]))).astimezone()
               for d in (0, 1, 2) for t in times]
    return min((m for m in moments if m > after), default=None)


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


class Link:
    """One S7 connection, shared by every PLC entry with the same address: devices allow only a few connections."""
    open_links, guard = {}, threading.Lock()

    def __init__(self, address):
        self.address = address
        self.lock = threading.Lock()  # held for a whole scan, so entries on one device take turns
        self.client = snap7.Client()
        self.users = 0
        self.failed, self.failure = -math.inf, None

    @classmethod
    def join(cls, plc):
        address = plc["ip"], plc["rack"], plc["slot"], plc.get("port", 102)
        with cls.guard:
            link = cls.open_links.setdefault(address, cls(address))
            link.users += 1
            return link

    def leave(self):
        with self.guard:
            self.users -= 1
            if self.users:
                return
            del self.open_links[self.address]
        with self.lock:
            self.client.disconnect()

    def connect(self):
        """Connect if needed. Right after a failure, repeat it instead of making every entry wait for a timeout."""
        if self.client.get_connected():
            return
        if time.monotonic() - self.failed < LINK_REST_SECONDS:
            raise ConnectionError(self.failure)
        try:
            self.client.connect(*self.address)
        except Exception as e:
            self.failed, self.failure = time.monotonic(), f"Opening the S7 connection: {e}"
            raise ConnectionError(self.failure) from e


class Worker(threading.Thread):
    def __init__(self, plc, interval, store, times=()):
        super().__init__(daemon=True, name=f"scan-{plc['name']}")
        self.plc, self.interval, self.store, self.times_of_day = plc, interval, store, times
        self.blocks = plan(plc["tags"])
        self.stop = threading.Event()
        self.link = Link.join(plc)
        self.times = collections.deque(maxlen=60)  # ms, successful scans
        self.last_scan = self.error = None
        self.missed = 0
        self.values = {}  # tag -> value
        self.tag_errors = {}  # tag -> message

    def scan(self, scheduled=None, keep=True):
        """Read every tag. `scheduled` marks a capture; keep=False only exercises the connection."""
        with self.link.lock:
            self.link.connect()
            ts, began = now(), time.perf_counter()
            values, errors = self.read()
            self.times.append((time.perf_counter() - began) * 1000)
        self.last_scan, self.values, self.tag_errors = ts, values, errors
        if values and keep:
            self.store.add(ts, self.plc["name"], list(values.items()))
        if scheduled:
            self.store.add_capture(scheduled, ts, self.plc["name"], list(values.items()))

    def read(self):
        """({tag: value}, {tag: error}). Drops the connection and raises if it broke."""
        values, errors = {}, {}
        client = self.link.client
        for db, start, size, tags in self.blocks:
            try:
                data = client.db_read(db, start, size)
            except Exception as e:
                if not client.get_connected():
                    client.disconnect()
                    raise ConnectionError(f"Reading DB{db}, bytes {start} to {start + size - 1}: {e}") from e
                # The PLC answered but refused this block (missing DB, DB too short, optimized access).
                errors.update({t["tag_name"]: str(e) for t in tags})
                continue
            for t in tags:
                value = decode(t, data, start)
                if value is None:
                    errors[t["tag_name"]] = "Not a valid number (NaN)"
                else:
                    values[t["tag_name"]] = value
        return values, errors

    def attempt(self, **how):
        """scan() with failures recorded instead of raised."""
        try:
            self.scan(**how)
        except Exception as e:
            if not self.error:
                log.warning("%s: scan failed: %s", self.plc["name"], e)
            self.error = str(e) or type(e).__name__
            self.values, self.tag_errors = {}, {}
            return False
        if self.error:
            log.info("%s: scanning again", self.plc["name"])
        self.error = None
        return True

    def run(self):
        due = tried = time.monotonic()
        # Looking back lets a restart just after the scheduled time still take the capture.
        capture = next_capture(self.times_of_day, now() - timedelta(seconds=CAPTURE_GRACE_SECONDS))
        retry = 0  # monotonic time before which a failed capture is not repeated
        try:
            while not self.stop.is_set():
                clock = time.monotonic()
                left = (capture - now()).total_seconds() if capture else math.inf
                if left < -CAPTURE_GRACE_SECONDS:
                    log.error("%s: capture of %s missed", self.plc["name"], capture)
                    self.store.last_capture[self.plc["name"]] = capture, None, 0
                    capture = next_capture(self.times_of_day, capture)
                elif left <= 0 and clock >= retry:
                    if self.attempt(scheduled=capture):
                        capture = next_capture(self.times_of_day, capture)
                        if due <= clock:
                            due = self.following(due)
                    else:
                        retry = time.monotonic() + CAPTURE_RETRY_SECONDS
                    tried = time.monotonic()
                elif 0 < left <= CAPTURE_HOLD_SECONDS:
                    self.stop.wait(left)
                elif left <= 0 and self.error:  # a failed capture is being retried; that covers ordinary scans too
                    self.stop.wait(retry - clock)
                elif 0 < left <= CAPTURE_WARMUP_SECONDS and clock - tried > CAPTURE_WARMUP_SECONDS:
                    self.attempt(keep=False)
                    tried = time.monotonic()
                elif clock >= due:
                    if self.attempt():
                        due = self.following(due)
                    else:
                        due = time.monotonic() + max(self.interval, RECONNECT_SECONDS)
                    tried = time.monotonic()
                else:
                    # Short waits, because the server's clock may be corrected while we sleep.
                    self.stop.wait(max(0, min(due - clock, left - CAPTURE_HOLD_SECONDS if left > 0 else 5, 5)))
        finally:
            self.link.leave()

    def following(self, due):
        """Next scan on the time grid; scans that could not keep up are counted instead of bunched up."""
        due += self.interval
        late = time.monotonic() - due
        if late > 0:
            skipped = int(late // self.interval) + 1
            self.missed += skipped
            due += skipped * self.interval
        return due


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
            want = {p["name"]: (p, p.get("scan_interval", cfg["scan_interval"]), cfg["capture_times"])
                    for p in cfg["plcs"] if p["enabled"]}
            for name, w in list(self.workers.items()):
                if want.get(name) != (w.plc, w.interval, w.times_of_day):
                    w.stop.set()
                    del self.workers[name]
            for name, (plc, interval, times) in want.items():
                if name not in self.workers:
                    self.workers[name] = w = Worker(plc, interval, self.store, times)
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
