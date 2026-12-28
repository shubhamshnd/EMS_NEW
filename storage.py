"""Keeps the database inside its size limit, removes cleared data, and measures storage for the Storage tab."""
import logging
import os
import re
import shutil
import threading
from datetime import date, datetime, timedelta, timezone

import psycopg2

log = logging.getLogger("storage")
GB = 1024 ** 3
CHECK_SECONDS = 60
PARTITIONS = """
SELECT c.relname, pg_total_relation_size(c.oid) FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
WHERE i.inhparent = 'samples'::regclass
"""


def size_limit(text):
    """Bytes from a MAX_DB_GB setting; None when it is empty."""
    if not (text or "").strip():
        return None
    gb = float(text)
    if not 0 < gb < 1e6:
        raise ValueError(f"MAX_DB_GB={text} is not a usable size")
    return gb * GB


def end_day(partition):
    """First UTC day after a partition: samples_20261228 holds that day, samples_to_20261228 all before it."""
    kind, day = re.fullmatch(r"samples_(to_)?(\d{8})", partition).groups()
    day = datetime.strptime(day, "%Y%m%d").date()
    return day if kind else day + timedelta(days=1)


class Storage(threading.Thread):
    def __init__(self, store, limit):
        super().__init__(daemon=True, name="storage")
        self.store, self.limit = store, limit
        self.usage = None  # latest measurement, see measure()
        self.cleaning = False
        self.wake = threading.Event()

    def run(self):
        while True:
            self.wake.wait(CHECK_SECONDS if self.usage else 3)
            self.wake.clear()
            if not self.store.prepared:
                continue
            try:
                self.work()
            except Exception:
                log.exception("storage maintenance failed; will retry")

    def work(self):
        conn = psycopg2.connect("", connect_timeout=5, application_name="ems-storage")
        conn.autocommit = True  # VACUUM cannot run inside a transaction
        try:
            with conn.cursor() as c:
                self.usage = self.measure(c)
                self.remove_cleared(c)
                self.rotate(c)
                self.usage = self.measure(c)
        finally:
            conn.close()

    def partitions(self, c):
        """[(first day after it, name, bytes)] oldest first."""
        c.execute(PARTITIONS)
        return sorted((end_day(name), name, size) for name, size in c.fetchall())

    def rotate(self, c):
        """Drop whole days, oldest first, until the database fits. The current day is never dropped."""
        if not self.limit:
            return
        today = datetime.now(timezone.utc).date()
        for end, name, size in self.partitions(c):
            c.execute("SELECT pg_database_size(current_database())")
            if c.fetchone()[0] <= self.limit:
                return
            if end > today:
                log.error("the database is over MAX_DB_GB and only today's readings are left to remove")
                return
            with self.store.writing:
                c.execute(f"DROP TABLE {name}")
                c.execute("DELETE FROM daily_rows WHERE day < %s", (end,))
                self.store.days = {d for d in self.store.days if d >= end}
            log.warning("size limit reached: removed readings before %s (%.2f GB)", end, size / GB)

    def remove_cleared(self, c):
        """Physically remove the readings of cleared PLCs. Survives a restart: `cleared` is emptied last."""
        c.execute("SELECT tag_id FROM cleared")
        ids = [r[0] for r in c.fetchall()]
        if not ids:
            return
        self.cleaning = True
        try:
            today = datetime.now(timezone.utc).date()
            for end, name, _ in self.partitions(c):
                c.execute(f"DELETE FROM {name} WHERE tag_id = ANY(%s)", (ids,))
                if c.rowcount:
                    # FULL returns the space to the disk but blocks the table, so not for the one being written.
                    c.execute(f"VACUUM ({'FULL, ' if end <= today else ''}ANALYZE) {name}")
            c.execute("DELETE FROM cleared WHERE tag_id = ANY(%s)", (ids,))
            log.info("space of cleared data released")
        finally:
            self.cleaning = False

    def measure(self, c):
        c.execute("SELECT pg_database_size(current_database())")
        size = c.fetchone()[0]
        readings = sum(p[2] for p in self.partitions(c))
        c.execute("SELECT plc, sum(rows)::bigint, min(day) FROM daily_rows GROUP BY plc")
        rows = {plc: (n, first) for plc, n, first in c.fetchall()}
        total = sum(n for n, _ in rows.values())
        c.execute("SELECT plc FROM tags UNION SELECT plc FROM status_log")
        names = {r[0] for r in c.fetchall()}
        return {
            "size": size, "disk": self.disk(c),
            # Too few rows give a meaningless average; 123 bytes is what a reading takes at scale.
            "row_bytes": readings / total if total > 1_000_000 else 123,
            "oldest": min((first for _, first in rows.values()), default=None),
            "plcs": {name: {"rows": rows.get(name, (0, None))[0], "oldest": rows.get(name, (0, None))[1],
                            "size": readings * rows[name][0] / total if name in rows and total else 0}
                     for name in names | rows.keys()}}

    @staticmethod
    def disk(c):
        """(path, total, free) of the disk holding the data; None if PostgreSQL runs on another machine."""
        if os.environ.get("PGHOST", "localhost") not in ("", "localhost", "127.0.0.1", "::1"):
            return None
        try:
            c.execute("""SELECT coalesce(nullif(pg_tablespace_location(dattablespace), ''), current_setting('data_directory'))
                         FROM pg_database WHERE datname = current_database()""")
            path = c.fetchone()[0]
            while not os.path.isdir(path) and os.path.dirname(path) != path:
                path = os.path.dirname(path)
            total, _, free = shutil.disk_usage(path)
            return path, total, free
        except (psycopg2.Error, OSError):
            return None
