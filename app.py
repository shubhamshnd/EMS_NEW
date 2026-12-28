import logging
import logging.handlers
import os
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, abort, flash, redirect, render_template, request, url_for

from config import SIZES, Config, find
from scanner import Scanner
from store import Store

BASE = Path(__file__).resolve().parent


def load_env(path):
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.partition("=")
            if sep and not key.lstrip().startswith("#"):
                os.environ.setdefault(key.strip(), value.strip())


def create_app(config, scanner, store):
    app = Flask(__name__)
    app.secret_key = os.urandom(32)  # only signs one-shot flash messages

    @app.before_request
    def same_origin_only():
        # No login, so at least stop other websites from submitting our forms.
        origin = request.headers.get("Origin")
        if request.method == "POST" and origin and urlsplit(origin).netloc != request.host:
            abort(403)

    @app.template_filter("when")
    def when(ts):
        return ts.astimezone().strftime("%d %b %H:%M:%S") if ts else "–"

    @app.template_filter("fixed")
    def fixed(value, digits=1, unit=""):
        return "–" if value is None else f"{value:.{digits}f}{unit}"

    @app.template_filter("value")
    def value(v):
        return f"{v:.7g}" if isinstance(v, float) else v

    def state(plc):
        """(css class, label) combining the reachability check with the scan result."""
        if not plc["enabled"]:
            return "off", "Disabled"
        w, s = scanner.workers.get(plc["name"]), scanner.status.get(plc["name"])
        if w and w.last_scan and not w.error:
            return ("warn", f"{len(w.tag_errors)} tag errors") if w.tag_errors else ("ok", "Online")
        if s and not s["up"]:
            return "bad", "Offline"
        if w and w.error:
            return "warn", "Scan failing"
        return "off", "Connecting"

    @app.context_processor
    def common():
        return {"cfg": config.data, "store": store, "workers": scanner.workers,
                "status": scanner.status, "state": state, "types": list(SIZES)}

    def plc_or_404(name):
        return find(config.data["plcs"], "name", name) or abort(404)

    def save(change, message):
        try:
            config.update(change)
        except (ValueError, OSError) as e:
            flash(str(e), "error")
            return False
        scanner.sync()
        flash(message, "ok")
        return True

    @app.get("/")
    def index():
        return render_template("index.html", form={"rack": 0, "slot": 1, "enabled": True})

    @app.post("/settings")
    def settings():
        fields = {k: request.form.get(k) for k in ("scan_interval", "status_check_minutes")}
        save(lambda c: c.update(fields), "Settings saved.")
        return redirect(url_for("index"))

    def plc_fields():
        f = {k: request.form.get(k, "") for k in ("ip", "port", "rack", "slot", "scan_interval")}
        return f | {"enabled": "enabled" in request.form}

    @app.post("/plcs")
    def add_plc():
        new = plc_fields() | {"name": request.form.get("name", "").strip(), "tags": []}
        if save(lambda c: c["plcs"].append(new), "PLC added. Now add its tags."):
            return redirect(url_for("plc", name=new["name"]))
        return render_template("index.html", form=new), 400

    @app.get("/plc/<name>")
    def plc(name):
        p = plc_or_404(name)
        editing = find(p["tags"], "tag_name", request.args.get("edit"))
        return render_template("plc.html", plc=p, form=p, tag=editing or {}, editing=bool(editing))

    @app.post("/plc/<name>")
    def edit_plc(name):
        p, fields = plc_or_404(name), plc_fields()
        if save(lambda c: find(c["plcs"], "name", name).update(fields), "PLC saved."):
            return redirect(url_for("plc", name=name))
        return render_template("plc.html", plc=p, form=p | fields, tag={}, editing=False), 400

    @app.post("/plc/<name>/delete")
    def delete_plc(name):
        plc_or_404(name)
        save(lambda c: c["plcs"].remove(find(c["plcs"], "name", name)),
             f"{name} removed. Its stored history is kept.")
        return redirect(url_for("index"))

    @app.post("/plc/<name>/tags")
    def save_tag(name):
        p = plc_or_404(name)
        tag = {k: request.form.get(k, "") for k in ("tag_name", "db_number", "data_type", "offset", "byte", "bit")}
        original = request.form.get("original")
        if original:
            tag["tag_name"] = original  # the name ties a tag to its history, so it is fixed

        def change(c):
            tags = find(c["plcs"], "name", name)["tags"]
            if not original:
                tags.append(tag)
                return
            old = find(tags, "tag_name", original)
            if not old:
                raise ValueError(f"Tag {original} no longer exists.")
            tags[tags.index(old)] = tag

        if save(change, f"Tag {tag['tag_name']} saved."):
            return redirect(url_for("plc", name=name, _anchor="tag-form"))
        return render_template("plc.html", plc=p, form=p, tag=tag, editing=bool(original)), 400

    @app.post("/plc/<name>/tags/delete")
    def delete_tag(name):
        plc_or_404(name)
        gone = request.form.get("tag_name")

        def change(c):
            p = find(c["plcs"], "name", name)
            p["tags"] = [t for t in p["tags"] if t["tag_name"] != gone]

        save(change, f"Tag {gone} removed. Its stored history is kept.")
        return redirect(url_for("plc", name=name))

    return app


def main():
    load_env(BASE / ".env")
    (BASE / "logs").mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(), logging.handlers.RotatingFileHandler(
            BASE / "logs" / "app.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")])
    config = Config(os.environ.get("EMS_CONFIG", BASE / "historian_config.json"))
    store = Store()
    store.start()
    scanner = Scanner(config, store)
    scanner.start()
    from waitress import serve
    serve(create_app(config, scanner, store),
          host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 8080)), threads=8)


if __name__ == "__main__":
    main()
