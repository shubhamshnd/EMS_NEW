"""Run: python test_storage.py   Works only in its own database, plc_monitor_test, which it creates and drops."""
import os
from datetime import datetime, timedelta, timezone

import psycopg2

from storage import GB, Storage, size_limit
from store import Store

NAME = "plc_monitor_test"
OLD_SCHEMA = """
CREATE TABLE tags (id serial PRIMARY KEY, plc text NOT NULL, name text NOT NULL, UNIQUE (plc, name));
CREATE TABLE samples (ts timestamptz NOT NULL, tag_id integer NOT NULL, value double precision NOT NULL);
CREATE INDEX samples_history ON samples (tag_id, ts) INCLUDE (value);
CREATE VIEW history AS SELECT s.ts, t.plc, t.name AS tag, s.value FROM samples s JOIN tags t ON t.id = s.tag_id;
INSERT INTO tags (plc, name) VALUES ('A', 'x'), ('B', 'x');
INSERT INTO samples SELECT now() - g * interval '1 hour', t, g FROM generate_series(0, 47) g, generate_series(1, 2) t;
"""


def admin(sql):
    conn = psycopg2.connect("", dbname="postgres")
    conn.autocommit = True
    conn.cursor().execute(sql)
    conn.close()


def query(sql):
    conn = psycopg2.connect("")
    with conn, conn.cursor() as c:
        c.execute(sql)
        out = c.fetchall() if c.description else None
    conn.close()
    return out


def test():
    query(OLD_SCHEMA)
    now = datetime.now(timezone.utc)
    store = Store()
    store.flush()  # upgrades the old layout
    assert query("SELECT count(*) FROM history") == [(96,)], "existing data survives the upgrade"
    assert query("SELECT sum(rows)::int FROM daily_rows") == [(96,)]
    store.add(now, "A", [("x", 1.0)])  # same day as the upgraded table
    for d in (3, 4, 5):  # later days get partitions of their own
        store.add(now + timedelta(days=d), "A", [("x", float(d)), ("y", 2.0)])
        store.add(now + timedelta(days=d), "B", [("x", float(d))])
    store.flush()
    Store().flush()  # preparing again changes nothing
    assert query("SELECT count(*) FROM history") == [(106,)]
    assert query("SELECT count(*) FROM pg_inherits WHERE inhparent = 'samples'::regclass") == [(4,)]

    store.add_capture(now, now, "A", [("x", 5.0)])
    store.add_capture(now, now, "B", [("x", 6.0)])
    store.flush()
    store.record_status([(now, "A", True, 1.0, 300), (now, "B", True, 1.0, 300)])
    store.add(now, "A", [("x", 9.0)])  # still queued: must not come back after clearing
    store.add_capture(now, now, "A", [("x", 9.0)])
    store.clear("A")
    assert store.buffered == 0 and not store.captures
    assert query("SELECT plc, count(*) FROM history GROUP BY 1") == [("B", 51)], "gone at once, B untouched"
    assert query("SELECT plc FROM captured") == [("B",)] and query("SELECT plc FROM status_log") == [("B",)]
    store.add(now, "A", [("x", 10.0)])
    store.flush()
    storage = Storage(store, None)
    storage.work()
    assert query("SELECT count(*) FROM samples") == [(52,)], "old readings physically removed"
    assert query("SELECT count(*) FROM cleared") == [(0,)]
    assert query("SELECT value FROM history WHERE plc = 'A'") == [(10.0,)], "collecting again"
    usage = storage.usage
    assert usage["plcs"]["A"]["rows"] == 1 and usage["plcs"]["B"]["rows"] == 51, usage["plcs"]
    assert usage["size"] > 0 and usage["disk"] is None or usage["disk"][1] > 0

    # Rotation: old days go oldest first, only as far as needed; captures and the current day stay.
    old = datetime.combine(now.date(), datetime.min.time(), timezone.utc)
    query("DROP TABLE " + query("SELECT relname FROM pg_class WHERE relname LIKE 'samples_to%'")[0][0])
    query("DELETE FROM daily_rows")
    store.days = set()
    for d in (4, 3, 2, 1, 0):
        ts = old - timedelta(days=d)
        for i in range(3):
            store.add(ts + timedelta(seconds=i), "B", [(f"t{n}", 1.0) for n in range(8000)])
    store.flush()
    size = lambda: query("SELECT pg_database_size(current_database())")[0][0]
    days = lambda: [r[0] for r in query("SELECT DISTINCT (ts AT TIME ZONE 'UTC')::date FROM samples WHERE ts < now() ORDER BY 1")]
    before = days()
    assert len(before) == 5
    storage.limit = size() - 1
    storage.work()
    assert days() == before[1:], "exactly the oldest day"
    assert min(r[0] for r in query("SELECT day FROM daily_rows")) == before[1]
    storage.limit = 1
    storage.work()
    assert days() == before[-1:], "the current day is never dropped"
    assert query("SELECT count(*) FROM captures") == [(1,)]
    store.add(old - timedelta(days=4), "B", [("x", 1.0)])  # late data for a dropped day must not get stuck
    store.flush()
    store.disconnect()

    assert size_limit("") is None and size_limit("0.5") == GB / 2
    for bad in ("0", "-5", "abc", "nan"):
        try:
            size_limit(bad)
        except ValueError:
            continue
        raise AssertionError(bad)


if __name__ == "__main__":
    admin(f"CREATE DATABASE {NAME}")  # fails if it exists, so it can never touch someone else's
    os.environ["PGDATABASE"] = NAME
    try:
        test()
    finally:
        admin(f"DROP DATABASE {NAME} WITH (FORCE)")
    print("all storage tests passed")
