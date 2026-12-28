import hmac
import logging
import logging.handlers
import os
import shutil
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

import psycopg2
from flask import Flask, abort, flash, redirect, render_template, request, session, url_for

from config import SIZES, Config, find
from scanner import Scanner, now
from storage import GB, Storage, size_limit
from store import Store, availability

BASE = Path(__file__).resolve().parent
# seconds shown, seconds between axis labels, label format
HISTORY = {"1h": ("1 hour", 3600, 600, "%H:%M"), "24h": ("24 hours", 86400, 4 * 3600, "%H:%M"),
           "7d": ("7 days", 7 * 86400, 86400, "%d %b"), "30d": ("30 days", 30 * 86400, 5 * 86400, "%d %b"),
           "captures": ("Captures", None, None, "%d %b")}
PERIODS = {"24h": ("Last 24 hours", 1), "7d": ("Last 7 days", 7), "30d": ("Last 30 days", 30)}


EDIT_MINUTES = 60  # edit mode ends this long after the last change
MAX_TRIES, LOCK_SECONDS = 5, 60  # wrong passwords per address before it has to wait
OPEN_POSTS = {"start_editing", "stop_editing", "check_now"}  # every other POST needs edit mode

log = logging.getLogger("app")


def load_env(path):
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.partition("=")
            if sep and not key.lstrip().startswith("#"):
                os.environ.setdefault(key.strip(), value.strip())


def axis_ticks(start, end, step, label):
    """[(position 0..1, text)] at round local times, e.g. every 4 hours counted from midnight."""
    t = start.astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    ticks = []
    while t < end:
        if t >= start:
            ticks.append(((t - start) / (end - start), t.astimezone().strftime(label)))
        t += timedelta(seconds=step)
    return ticks


def create_app(config, scanner, store, password="", storage=None):
    app = Flask(__name__)
    app.secret_key = os.urandom(32)  # new on every start, so a restart also ends edit mode
    app.config.update(SESSION_COOKIE_NAME="plc_monitor", SESSION_COOKIE_SAMESITE="Strict")
    failures = {}  # address -> (wrong passwords, time of the last one)

    def editing():
        return session.get("edit_until", 0) > time.time()

    @app.before_request
    def same_origin_only():
        # Stop other websites from submitting our forms.
        origin = request.headers.get("Origin")
        if request.method == "POST" and origin and urlsplit(origin).netloc != request.host:
            abort(403)

    @app.before_request
    def edit_mode_only():
        if request.method in ("GET", "HEAD", "OPTIONS") or request.endpoint in OPEN_POSTS:
            return None
        if editing():
            session["edit_until"] = time.time() + EDIT_MINUTES * 60
            return None
        flash("Not saved: edit mode is off. Turn it on at the top right and try again.", "error")
        page = {"save_tag": "tags", "delete_tag": "tags", "save_timing": "timing", "clear_data": "storage_page"}.get(request.endpoint, "plcs")
        return redirect(url_for(page, plc=request.args.get("plc")))

    @app.post("/edit")
    def start_editing():
        back = request.form.get("next", "")
        if not back.startswith("/") or back[1:2] in ("/", "\\"):  # only ever return to our own pages
            back = url_for("home")
        address = request.remote_addr
        tries, last = failures.get(address, (0, 0))
        if time.time() - last > LOCK_SECONDS:
            tries = 0
        if not password:
            flash("Editing is off because EDIT_PASSWORD is not set in .env on the server.", "error")
        elif tries >= MAX_TRIES:
            flash("Too many wrong passwords. Wait a minute and try again.", "error")
        elif hmac.compare_digest(request.form.get("password", "").encode(), password.encode()):
            failures.pop(address, None)
            session["edit_until"] = time.time() + EDIT_MINUTES * 60
            log.info("edit mode on for %s", address)
        else:
            failures[address] = tries + 1, time.time()
            log.warning("wrong edit password from %s", address)
            flash("Wrong password.", "error")
        return redirect(back)

    @app.post("/edit/stop")
    def stop_editing():
        session.pop("edit_until", None)
        return redirect(url_for("home"))

    @app.template_filter("when")
    def when(ts):
        return ts.astimezone().strftime("%d %b %H:%M:%S") if ts else "–"

    @app.template_filter("fixed")
    def fixed(value, digits=1, unit=""):
        return "–" if value is None else f"{value:.{digits}f}{unit}"

    @app.template_filter("value")
    def value(v):
        if not isinstance(v, float):
            return v
        # Never scientific notation: large counters in full, and noise such as 1e-16 as 0.
        # A PLC REAL carries 7 digits, so more would only show rounding noise (202259.90625).
        if abs(v) >= 1e6:
            return f"{v:.0f}"
        text = f"{float(f'{v:.7g}'):.6f}".rstrip("0").rstrip(".")
        return "0" if text == "-0" else text

    @app.template_filter("duration")
    def duration(seconds):
        if seconds is None:
            return "–"
        d, rest = divmod(int(seconds), 86400)
        h, rest = divmod(rest, 3600)
        m, sec = divmod(rest, 60)
        return f"{d}d {h}h {m}m" if d else f"{h}h {m}m {sec}s" if h else f"{m}m {sec}s"

    @app.template_filter("size")
    def size(n):
        return "–" if n is None else f"{n / GB:,.1f} GB" if n >= GB else f"{n / 1024 ** 2:,.1f} MB"

    def host_state(plc):
        """Result of the periodic reachability check."""
        if not plc["enabled"]:
            return "DISABLED"
        s = scanner.status.get(plc["name"])
        return "PENDING" if not s else "UP" if s["up"] else "DOWN"

    def scan_state(plc):
        """(state, explanation) of the tag scan."""
        w = scanner.workers.get(plc["name"])
        if not plc["enabled"] or not w:
            return "DISABLED", "Not scanned"
        if w.error:
            return "CRITICAL", w.error
        if not w.last_scan:
            return "PENDING", "Waiting for the first scan"
        if w.tag_errors:
            return "WARNING", f"{len(w.tag_errors)} of {len(plc['tags'])} tags cannot be read"
        return "OK", f"{len(plc['tags'])} tags read in {w.times[-1]:.0f} ms"

    @app.context_processor
    def common():
        plcs = config.data["plcs"]
        hosts = [host_state(p) for p in plcs]
        return {"cfg": config.data, "store": store, "workers": scanner.workers, "status": scanner.status,
                "host_state": host_state, "scan_state": scan_state, "types": list(SIZES), "history_ranges": HISTORY, "now": now(),
                "edit_mode": editing(), "usage": storage.usage if storage else None,
                "totals": {s: hosts.count(s) for s in ("UP", "DOWN", "PENDING", "DISABLED")},
                "tag_count": sum(len(p["tags"]) for p in plcs)}

    def save(change, message):
        try:
            config.update(change)
        except (ValueError, OSError) as e:
            flash(str(e), "error")
            return False
        scanner.sync()
        log.info("%s: %s", request.remote_addr, message)
        flash(message, "ok")
        return True

    @app.get("/")
    def home():
        return render_template("home.html")

    reports = {}  # period -> (time of the check it includes, runs); a new check makes it stale

    @app.get("/status")
    def status():
        period = request.args.get("period")
        if period not in PERIODS:
            period = "24h"
        end = now()
        start = end - timedelta(days=PERIODS[period][1])
        latest = max((s["checked"] for s in scanner.status.values()), default=None)
        if not store.error and (period not in reports or reports[period][0] != latest):
            try:
                reports[period] = latest, store.runs(start)
            except psycopg2.Error:
                log.exception("status report failed")
        runs = reports.get(period, (None, None))[1]
        report = {p["name"]: availability((runs or {}).get(p["name"], []), start, end) for p in config.data["plcs"]}
        # Real changes only: coming back unchanged after a gap in the data is not an event.
        events = sorted(((seg["start"], name, seg) for name, r in report.items()
                         for before, seg in zip(r["segments"], r["segments"][1:]) if seg["up"] != before["up"]),
                        key=lambda e: e[:2], reverse=True)
        return render_template("status.html", periods=PERIODS, period=period, report=report, events=events[:200],
                               have_report=runs is not None, start=start, end=end)

    @app.post("/status/check")
    def check_now():
        scanner.wake.set()
        return redirect(url_for("status", period=request.form.get("period")))

    def selected_plc():
        """The PLC named in the query string, 404 if it is unknown, None if not given."""
        name = request.args.get("plc")
        return (find(config.data["plcs"], "name", name) or abort(404)) if name else None

    @app.get("/configure")
    def configure():
        return redirect(url_for("plcs"))

    @app.get("/configure/plcs")
    def plcs():
        plc = selected_plc()
        return render_template("plcs.html", tab="plcs", plc=plc, form=plc or {"rack": 0, "slot": 1, "enabled": True})

    @app.post("/configure/plcs")
    def save_plc():
        plc = selected_plc()
        fields = {k: request.form.get(k, "") for k in ("ip", "port", "rack", "slot", "scan_interval")}
        fields["enabled"] = "enabled" in request.form
        if plc:  # the name ties a PLC to its history, so it is fixed
            name = plc["name"]
            done = save(lambda c: find(c["plcs"], "name", name).update(fields), f"{name} saved.")
        else:
            name = fields["name"] = request.form.get("name", "").strip()
            done = save(lambda c: c["plcs"].append(fields | {"tags": []}), f"{name} added. Add its tags on the Tags tab.")
        if done:
            return redirect(url_for("plcs", plc=name))
        return render_template("plcs.html", tab="plcs", plc=plc, form=(plc or {}) | fields), 400

    @app.post("/configure/plcs/delete")
    def delete_plc():
        name = (selected_plc() or abort(404))["name"]
        save(lambda c: c["plcs"].remove(find(c["plcs"], "name", name)), f"{name} removed. Its stored history is kept.")
        return redirect(url_for("plcs"))

    @app.get("/configure/tags")
    def tags():
        plc = selected_plc() or next(iter(config.data["plcs"]), None)
        tag = find(plc["tags"], "tag_name", request.args.get("tag")) if plc else None
        return render_template("tags.html", tab="tags", plc=plc, tag=tag, form=tag or {})

    @app.get("/history")
    def history():
        """Page fragment with the stored values of one tag, loaded by app.js."""
        plc = selected_plc() or abort(404)
        tag = find(plc["tags"], "tag_name", request.args.get("tag")) or abort(404)
        key = request.args.get("range")
        _, seconds, step, label = HISTORY.get(key) or abort(404)
        end, names = now(), (plc["name"], tag["tag_name"])
        try:
            if seconds:
                start, bucket = end - timedelta(seconds=seconds), seconds / 360
                points, rows = store.trend(*names, start, bucket)
                gap = 3 * max(bucket, plc.get("scan_interval", config.data["scan_interval"]))
            else:
                rows = store.captured(*names)
                points = [(ts, v, v, v) for ts, v in reversed(rows)]
                start, end = (points[0][0], points[-1][0]) if len(points) > 1 else (end - timedelta(days=1), end)
                step, gap = max(1, round((end - start).days / 6)) * 86400, float("inf")
                before = [v for _, v in rows[1:]] + [None]
                rows = [(ts, v, None if b is None else v - b) for (ts, v), b in zip(rows, before)]
        except psycopg2.Error:
            log.exception("history of %s %s failed", *names)
            return render_template("_history.html", failed=True)
        drawn, last = [], None
        for ts, low, mean, high in points:
            drawn.append({"x": (ts - start) / (end - start), "low": low, "mean": mean, "high": high, "time": when(ts),
                          "text": value(mean), "range": f"{value(low)} to {value(high)}" if low != high else "",
                          "gap": bool(last and (ts - last).total_seconds() > gap)})
            last = ts
        return render_template("_history.html", rows=rows, captures=not seconds, chart={
            "points": drawn, "ticks": axis_ticks(start, end, step, label), "step": tag["data_type"] == "bool"})

    @app.post("/configure/tags")
    def save_tag():
        plc = selected_plc() or abort(404)
        name, original = plc["name"], request.args.get("tag")
        fields = {k: request.form.get(k, "") for k in ("tag_name", "db_number", "data_type", "offset", "byte", "bit")}
        if original:
            fields["tag_name"] = original  # fixed for the same reason as the PLC name

        def change(c):
            tags = find(c["plcs"], "name", name)["tags"]
            if not original:
                tags.append(fields)
                return
            old = find(tags, "tag_name", original)
            if not old:
                raise ValueError(f"Tag {original} no longer exists.")
            tags[tags.index(old)] = fields

        if save(change, f"Tag {fields['tag_name']} saved."):
            return redirect(url_for("tags", plc=name, tag=original))
        return render_template("tags.html", tab="tags", plc=plc, tag=find(plc["tags"], "tag_name", original),
                               form=fields), 400

    @app.post("/configure/tags/delete")
    def delete_tag():
        name, gone = (selected_plc() or abort(404))["name"], request.args.get("tag")

        def change(c):
            p = find(c["plcs"], "name", name)
            p["tags"] = [t for t in p["tags"] if t["tag_name"] != gone]

        save(change, f"Tag {gone} removed. Its stored history is kept.")
        return redirect(url_for("tags", plc=name))

    @app.get("/configure/timing")
    def timing():
        return render_template("timing.html", tab="timing", form=config.data)

    @app.post("/configure/timing")
    def save_timing():
        fields = {k: request.form.get(k) for k in ("scan_interval", "status_check_minutes")}
        fields["capture_times"] = [t for t in request.form.getlist("capture_times") if t.strip()]
        if save(lambda c: c.update(fields), "Timing saved."):
            return redirect(url_for("timing"))
        return render_template("timing.html", tab="timing", form=fields), 400

    @app.get("/configure/storage")
    def storage_page():
        usage, per_day = storage.usage if storage else None, None
        if usage:
            per_day = usage["row_bytes"] * sum(
                len(p["tags"]) * 86400 / p.get("scan_interval", config.data["scan_interval"])
                for p in config.data["plcs"] if p["enabled"])
        configured = [p["name"] for p in config.data["plcs"]]
        removed = sorted(set(usage["plcs"]) - set(configured)) if usage else []
        return render_template("storage.html", tab="storage_page", limit=storage.limit if storage else None,
                               cleaning=bool(storage and storage.cleaning), per_day=per_day,
                               plcs=[(n, True) for n in configured] + [(n, False) for n in removed])

    @app.post("/configure/storage/clear")
    def clear_data():
        name = request.args.get("plc")
        known = {p["name"] for p in config.data["plcs"]} | set((storage.usage or {}).get("plcs", ()))
        if name not in known:
            abort(404)
        try:
            store.clear(name)
        except psycopg2.Error:
            log.exception("clearing %s failed", name)
            flash(f"{name} was not cleared: the database did not answer. Nothing was deleted.", "error")
        else:
            log.warning("%s cleared all stored data of %s", request.remote_addr, name)
            reports.clear()
            scanner.wake.set()
            storage.wake.set()
            flash(f"All stored data of {name} was deleted. New readings are stored from now on.", "ok")
        return redirect(url_for("storage_page"))

    return app


def main():
    load_env(BASE / ".env")
    (BASE / "logs").mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(), logging.handlers.RotatingFileHandler(
            BASE / "logs" / "app.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")])
    path = Path(os.environ.get("EMS_CONFIG", BASE / "historian_config.json"))
    if not path.exists():
        log.warning("%s not found; starting from historian_config.example.json", path)
        shutil.copyfile(BASE / "historian_config.example.json", path)
    config = Config(path)
    store = Store()
    store.start()
    scanner = Scanner(config, store)
    scanner.start()
    try:
        limit = size_limit(os.environ.get("MAX_DB_GB"))
    except ValueError as e:
        log.error("%s; old data will NOT be removed", e)
        limit = None
    storage = Storage(store, limit)
    storage.start()
    from waitress import serve
    serve(create_app(config, scanner, store, os.environ.get("EDIT_PASSWORD", ""), storage),
          host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 8080)), threads=8)


if __name__ == "__main__":
    main()
