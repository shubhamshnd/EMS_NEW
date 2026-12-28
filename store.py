"""PostgreSQL storage. Connection settings come from the standard PG* environment variables."""
import collections
import contextlib
import io
import logging
import threading

import psycopg2
import psycopg2.extras

log = logging.getLogger("store")

SCHEMA = """
SELECT pg_advisory_xact_lock(817102);  -- two connections must not create the same things at once
CREATE TABLE IF NOT EXISTS tags (
    id serial PRIMARY KEY, plc text NOT NULL, name text NOT NULL, UNIQUE (plc, name));
CREATE TABLE IF NOT EXISTS samples (
    ts timestamptz NOT NULL, tag_id integer NOT NULL, value double precision NOT NULL);
-- Holding the value in the index lets a tag's history be read without visiting the table; the vacuum setting keeps
-- that true for recent rows.
CREATE INDEX IF NOT EXISTS samples_history ON samples (tag_id, ts) INCLUDE (value);
DROP INDEX IF EXISTS samples_tag_ts;
ALTER TABLE samples SET (autovacuum_vacuum_insert_scale_factor = 0, autovacuum_vacuum_insert_threshold = 500000);
CREATE TABLE IF NOT EXISTS status_log (
    ts timestamptz NOT NULL, plc text NOT NULL, up boolean NOT NULL, latency_ms real);
ALTER TABLE status_log ADD COLUMN IF NOT EXISTS valid_s real NOT NULL DEFAULT 300;
CREATE INDEX IF NOT EXISTS status_log_plc_ts ON status_log (plc, ts);
CREATE TABLE IF NOT EXISTS captures (
    scheduled timestamptz NOT NULL, tag_id integer NOT NULL, ts timestamptz NOT NULL, value double precision NOT NULL,
    PRIMARY KEY (scheduled, tag_id));
CREATE OR REPLACE VIEW captured AS
    SELECT c.scheduled, c.ts, t.plc, t.name AS tag, c.value FROM captures c JOIN tags t ON t.id = c.tag_id;
CREATE OR REPLACE VIEW history AS
    SELECT s.ts, t.plc, t.name AS tag, s.value FROM samples s JOIN tags t ON t.id = s.tag_id;
"""

SINCE = """
SELECT min(ts) FROM status_log WHERE plc = %(plc)s AND ts > coalesce(
    (SELECT max(ts) FROM status_log WHERE plc = %(plc)s AND up <> %(up)s), '-infinity')
"""

# One row per unbroken run of equal check results. A result holds until the next check, but at most 1.5 check
# intervals: after that nobody was looking, and the time counts as "no data" rather than up or down.
RUNS = """
WITH checks AS (
    SELECT plc, ts, up, least(lead(ts) OVER w, ts + valid_s * 1.5 * interval '1 second') AS until
    FROM status_log WHERE ts > %s - interval '36 hours' WINDOW w AS (PARTITION BY plc ORDER BY ts)
), marked AS (
    SELECT *, (lag(up) OVER w IS DISTINCT FROM up OR lag(until) OVER w < ts)::int AS starts
    FROM checks WINDOW w AS (PARTITION BY plc ORDER BY ts)
), numbered AS (
    SELECT *, sum(starts) OVER (PARTITION BY plc ORDER BY ts) AS run FROM marked
)
SELECT plc, up, min(ts), max(until) FROM numbered GROUP BY plc, run, up ORDER BY plc, min(ts)
"""


TAG = "(SELECT id FROM tags WHERE plc = %(plc)s AND name = %(tag)s)"
TREND = f"""
SELECT min(ts), min(value), avg(value), max(value) FROM samples
WHERE tag_id = {TAG} AND ts > %(start)s GROUP BY floor(extract(epoch FROM ts) / %(bucket)s) ORDER BY 1
"""
LATEST = f"SELECT ts, value FROM samples WHERE tag_id = {TAG} AND ts > %(start)s ORDER BY ts DESC LIMIT 200"
CAPTURED = f"SELECT scheduled, value FROM captures WHERE tag_id = {TAG} ORDER BY scheduled DESC LIMIT 400"


def availability(runs, start, end):
    """Summarise [(up, from, to)] over a window: percentages, outage count, downtime and timeline segments."""
    total = (end - start).total_seconds()
    seconds, outages, segments = {True: 0.0, False: 0.0}, 0, []
    was_up = True
    for up, a, b in runs:
        a, b = max(a, start), min(b, end)
        if b <= a:
            continue
        length = (b - a).total_seconds()
        seconds[up] += length
        outages += was_up and not up  # a gap in the data does not split one outage into two
        was_up = up
        segments.append({"up": up, "start": a, "end": b, "left": (a - start).total_seconds() / total * 100,
                         "width": length / total * 100})
    known = seconds[True] + seconds[False]
    return {"up": seconds[True] / total * 100, "down": seconds[False] / total * 100,
            "nodata": (total - known) / total * 100, "uptime": seconds[True] / known * 100 if known else None,
            "outages": outages, "downtime": seconds[False], "segments": segments}


class Store(threading.Thread):
    # ponytail: outage buffer lives in memory (~75 min at 1100 tags / 5 s) and is lost on restart;
    # spool to disk if longer database outages must not lose data.
    MAX_BUFFERED = 1_000_000

    def __init__(self):
        super().__init__(daemon=True, name="store")
        self.queue = collections.deque()  # (ts, plc, [(tag, value), ...])
        # Kept apart from the ordinary samples so that a long outage never discards a scheduled capture.
        self.captures = collections.deque()  # (scheduled, ts, plc, [(tag, value), ...])
        self.last_capture = {}  # plc -> (scheduled, ts or None if missed, number of tags)
        self.lock = threading.Lock()
        self.buffered = self.dropped = 0
        self.error = "Connecting"
        self.ids = {}
        self.conn = None
        self.prepared = False
        self.status_rows = collections.deque(maxlen=100_000)
        self.stop = threading.Event()

    def add(self, ts, plc, values):
        with self.lock:
            self.queue.append((ts, plc, values))
            self.buffered += len(values)
            while self.buffered > self.MAX_BUFFERED:
                n = len(self.queue.popleft()[2])
                self.buffered -= n
                self.dropped += n

    def add_capture(self, scheduled, ts, plc, values):
        self.captures.append((scheduled, ts, plc, values))
        self.last_capture[plc] = scheduled, ts, len(values)

    def run(self):
        while not self.stop.wait(5 if self.error else 1):
            try:
                self.flush()
                self.error = None
            except Exception as e:
                if not self.error or self.error == "Connecting":
                    log.exception("database write failed; buffering")
                self.error = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
                self.disconnect()

    def disconnect(self):
        if self.conn:
            self.conn.close()
        self.conn, self.ids, self.prepared = None, {}, False

    def flush(self):
        if not self.conn:
            self.conn = psycopg2.connect("", connect_timeout=5, application_name="ems")
            with self.conn, self.conn.cursor() as c:
                c.execute(SCHEMA)
            self.prepared = True
        while True:
            with self.lock:
                batch = [self.queue.popleft() for _ in range(min(500, len(self.queue)))]
            if not batch:
                break
            try:
                self.write(batch)
            except Exception:
                with self.lock:
                    self.queue.extendleft(reversed(batch))
                raise
            with self.lock:
                self.buffered -= sum(len(b[2]) for b in batch)
        while self.captures:
            self.write_capture(*self.captures[0])
            self.captures.popleft()
        with self.conn, self.conn.cursor() as c:
            c.execute("SELECT 1")  # notice a lost database even when nothing is being scanned

    def learn_ids(self, c, keys):
        for key in keys - self.ids.keys():
            c.execute("INSERT INTO tags (plc, name) VALUES (%s, %s) ON CONFLICT DO NOTHING", key)
            c.execute("SELECT id FROM tags WHERE plc = %s AND name = %s", key)
            self.ids[key] = c.fetchone()[0]

    def write_capture(self, scheduled, ts, plc, values):
        with self.conn, self.conn.cursor() as c:
            self.learn_ids(c, {(plc, tag) for tag, _ in values})
            # The first capture wins, so a restart shortly after the scheduled time cannot replace it with a later one.
            psycopg2.extras.execute_values(
                c, "INSERT INTO captures (scheduled, ts, tag_id, value) VALUES %s ON CONFLICT DO NOTHING",
                [(scheduled, ts, self.ids[plc, tag], value) for tag, value in values], page_size=1000)

    def write(self, batch):
        with self.conn, self.conn.cursor() as c:
            self.learn_ids(c, {(plc, tag) for _, plc, values in batch for tag, _ in values})
            c.copy_expert(
                "COPY samples (ts, tag_id, value) FROM STDIN",
                io.StringIO("".join(
                    f"{ts.isoformat()}\t{self.ids[plc, tag]}\t{value!r}\n"
                    for ts, plc, values in batch for tag, value in values)))

    def record_status(self, rows):
        """Save (ts, plc, up, latency_ms, valid_s) rows; return {plc: up/down since}, empty if the DB is down."""
        self.status_rows.extend(rows)
        try:
            conn = psycopg2.connect("", connect_timeout=5, application_name="ems-status")
        except psycopg2.Error:
            return {}
        try:
            with conn, conn.cursor() as c:
                if not self.prepared:
                    c.execute(SCHEMA)
                c.executemany("INSERT INTO status_log (ts, plc, up, latency_ms, valid_s) VALUES (%s, %s, %s, %s, %s)", list(self.status_rows))
                out = {}
                for _, plc, up, _, _ in rows:
                    c.execute(SINCE, {"plc": plc, "up": up})
                    out[plc] = c.fetchone()[0]
            self.status_rows.clear()
            return out
        except psycopg2.Error:
            log.exception("status log write failed; will retry")
            return {}
        finally:
            conn.close()

    @contextlib.contextmanager
    def reading(self):
        """Cursor for a page. Raises psycopg2.Error when the database is unavailable or takes too long."""
        conn = psycopg2.connect("", connect_timeout=5, application_name="ems-view", options="-c statement_timeout=20000")
        try:
            with conn, conn.cursor() as c:
                yield c
        finally:
            conn.close()

    def runs(self, start):
        """{plc: [(up, from, to)]} since start."""
        with self.reading() as c:
            c.execute(RUNS, (start,))
            out = {}
            for plc, up, a, b in c:
                out.setdefault(plc, []).append((up, a, b))
            return out

    def trend(self, plc, tag, start, bucket):
        """([(time, lowest, average, highest)] per bucket of seconds, [(time, value)] newest first)."""
        args = {"plc": plc, "tag": tag, "start": start, "bucket": bucket}
        with self.reading() as c:
            c.execute(TREND, args)
            points = c.fetchall()
            c.execute(LATEST, args)
            return points, c.fetchall()

    def captured(self, plc, tag):
        """[(scheduled, value)] newest first."""
        with self.reading() as c:
            c.execute(CAPTURED, {"plc": plc, "tag": tag})
            return c.fetchall()
