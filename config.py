"""historian_config.json: load, validate, save. The file stays the single source of truth."""
import copy
import ipaddress
import json
import os
import re
import threading
from datetime import datetime

SIZES = {"bool": 1, "int": 2, "word": 2, "dint": 4, "dword": 4, "real": 4}
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_ .()-]{0,99}")


def number(value, label, low, high, kind=int):
    try:
        n = kind(str(value).strip())
    except ValueError:
        raise ValueError(f"{label} must be a number.") from None
    if not low <= n <= high:  # also rejects nan
        raise ValueError(f"{label} must be between {low} and {high}.")
    return n


def name(value, label):
    value = str(value or "").strip()
    if not NAME.fullmatch(value):
        raise ValueError(f"{label} {value!r} is not valid: use letters, digits, spaces and _ . ( ) -")
    return value


def clean_times(times):
    try:
        return sorted({datetime.strptime(t.strip(), "%H:%M").strftime("%H:%M") for t in times if t.strip()})
    except (AttributeError, ValueError):
        raise ValueError("Capture times must look like 00:00 or 18:30.") from None


def clean_tag(t):
    dtype = str(t.get("data_type", "")).lower()
    if dtype not in SIZES:
        raise ValueError(f"Data type must be one of {', '.join(SIZES)}.")
    tag = {"tag_name": name(t.get("tag_name"), "Tag name")}
    if dtype == "bool":
        tag["byte"] = number(t.get("byte"), "Byte", 0, 65535)
        tag["bit"] = number(t.get("bit"), "Bit", 0, 7)
    else:
        tag["offset"] = number(t.get("offset"), "Offset", 0, 65535)
    tag["db_number"] = number(t.get("db_number"), "DB number", 1, 65535)
    tag["data_type"] = dtype
    return tag


def clean_plc(p):
    try:
        ip = str(ipaddress.ip_address(str(p.get("ip", "")).strip()))
    except ValueError:
        raise ValueError("IP address is not valid.") from None
    plc = {
        "name": name(p.get("name"), "PLC name"),
        "ip": ip,
        "rack": number(p.get("rack", 0), "Rack", 0, 7),
        "slot": number(p.get("slot", 1), "Slot", 0, 31),
        "enabled": bool(p.get("enabled")),
    }
    if p.get("port") not in (None, "", 102, "102"):
        plc["port"] = number(p["port"], "Port", 1, 65535)
    if p.get("scan_interval") not in (None, ""):
        plc["scan_interval"] = number(p["scan_interval"], "Scan interval", 0.5, 86400, float)
    plc["tags"] = [clean_tag(t) for t in p.get("tags", [])]
    return plc


def clean(raw):
    cfg = {
        "scan_interval": number(raw.get("scan_interval", 5), "Scan interval", 0.5, 86400, float),
        "status_check_minutes": number(raw.get("status_check_minutes", 5), "Status check", 0.5, 1440, float),
        "capture_times": clean_times(raw.get("capture_times", ["00:00"])),
        "plcs": [],
    }
    seen = set()
    for p in raw.get("plcs", []):
        try:
            plc = clean_plc(p)
            if plc["name"] in seen:
                raise ValueError("A PLC with this name already exists.")
            seen.add(plc["name"])
            tags = [t["tag_name"] for t in plc["tags"]]
            dupes = {t for t in tags if tags.count(t) > 1}
            if dupes:
                raise ValueError(f"Tag name already used in this PLC: {', '.join(sorted(dupes))}")
        except ValueError as e:
            raise ValueError(f"{p.get('name') or 'PLC'}: {e}") from None
        cfg["plcs"].append(plc)
    return cfg


class Config:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        with open(path, encoding="utf-8-sig") as f:
            self.data = clean(json.load(f))

    def update(self, change):
        """Apply change(copy), validate, write atomically, then publish. Raises ValueError and keeps the old config."""
        with self.lock:
            new = copy.deepcopy(self.data)
            change(new)
            new = clean(new)
            tmp = f"{self.path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(new, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            self.data = new


def find(items, key, value):
    return next((x for x in items if x[key] == value), None)
