#!/usr/bin/env python3
"""A Deck plugin for a Klipper 3D printer, read through Moonraker. Standard library only.

Installed: the desktop app runs it (Integrations → Install plugin), with the printer's address as a
setting. By address:

    python3 server.py [--moonraker http://printer:7125] [--webcam URL] [--port 8788]

Then add http://<this-pc>:8788/deck as a plugin: on the deck (Settings → Integrations → Add plugin)
or in the desktop editor. Over USB, `adb reverse tcp:8788 tcp:8788` lets the deck use
http://127.0.0.1:8788/deck.

Read-only on purpose: no widget pauses, cancels or heats anything.

Every widget reads its part of one endpoint (/state, by its key), so the deck makes one request
for all of them, and one Moonraker query (cached for a second) answers it.
"""
import argparse
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlencode, urlparse
from urllib.request import urlopen

OBJECTS = ["print_stats", "display_status", "virtual_sdcard", "extruder", "heater_bed", "fan", "webhooks", "gcode_macro M73"]

args = None
cache = {"at": 0.0, "status": None, "temps": None, "error": None}
meta_cache = {"file": None, "meta": None}
# When M73's minutes-left last changed, so the countdown runs smoothly between whole minutes.
eta = {"key": None, "until": None}
lock = threading.Lock()


def moonraker(path: str, timeout: float = 4) -> dict:
    with urlopen(args.moonraker.rstrip("/") + path, timeout=timeout) as r:
        return json.load(r)["result"]


def status() -> tuple[dict, dict]:
    """Moonraker's printer objects and temperature history, at most a second old. Raises if the printer can't be reached."""
    with lock:
        if time.time() - cache["at"] < 1.0:
            if cache["error"]:
                raise cache["error"]
            return cache["status"], cache["temps"]
        try:
            s = moonraker("/printer/objects/query?" + "&".join(quote(o) for o in OBJECTS))["status"]
            try:
                temps = moonraker("/server/temperature_store")
            except Exception:  # noqa: BLE001 - graphs are a nice-to-have
                temps = {}
            cache.update(at=time.time(), status=s, temps=temps, error=None)
            return s, temps
        except Exception as e:  # noqa: BLE001 - any failure means "offline" to the deck
            cache.update(at=time.time(), status=None, temps=None, error=e)
            raise


def metadata(filename: str) -> dict | None:
    if not filename:
        return None
    with lock:
        if meta_cache["file"] == filename:
            return meta_cache["meta"]
    try:
        m = moonraker("/server/files/metadata?" + urlencode({"filename": filename}))
    except Exception:  # noqa: BLE001
        m = None
    with lock:
        meta_cache.update(file=filename, meta=m)
    return m


def state(s: dict) -> str:
    """standby, printing, paused, complete, cancelled, error, or offline (Klipper not ready)."""
    if s["webhooks"]["state"] != "ready":
        return "offline"
    return s["print_stats"]["state"]


ACTIVE = ("printing", "paused")
COLORS = {"printing": "primary", "paused": "yellow", "complete": "green", "cancelled": "grey", "error": "error", "offline": "error"}
WORDS = {"standby": "Ready", "printing": "Printing", "paused": "Paused", "complete": "Done", "cancelled": "Cancelled", "error": "Error", "offline": "Offline"}


def progress_of(s: dict) -> float:
    """0..1, as the printer's screen shows it: PrusaSlicer's M73 while it's for this print, else Klipper's."""
    m73 = s["gcode_macro M73"]
    if state(s) in ACTIVE and m73["file_size"] > 0 and m73["file_size"] == s["virtual_sdcard"]["file_size"]:
        return m73["progress"] / 100
    return s["display_status"]["progress"] or 0.0


def minutes_left(s: dict) -> int | None:
    m73 = s["gcode_macro M73"]
    if state(s) in ACTIVE and m73["minutes_left"] >= 0 and m73["file_size"] == s["virtual_sdcard"]["file_size"]:
        return m73["minutes_left"]
    return None


def until_ms(s: dict) -> int | None:
    """When the print should finish (epoch ms), held steady between M73's whole-minute updates."""
    left = minutes_left(s)
    if left is None or state(s) != "printing":
        eta.update(key=None, until=None)
        return None
    key = (s["print_stats"]["filename"], left)
    if eta["key"] != key:
        eta.update(key=key, until=int((time.time() + left * 60) * 1000))
    return eta["until"]


def poll_for(s: dict | None) -> str:
    return "5s" if s and state(s) in ACTIVE else "30s"


def layer_text(s: dict) -> str | None:
    info = s["print_stats"].get("info") or {}
    total, cur = info.get("total_layer"), info.get("current_layer")
    return f"{cur or 1} / {total}" if state(s) in ACTIVE and total else None


# --- each widget's part of /state ------------------------------------------------------------------

def p_progress(s: dict) -> dict:
    st = state(s)
    v = {"value": round(progress_of(s) * 100), "min": 0, "max": 100, "unit": "%", "fill": "right", "color": COLORS.get(st, "primary")}
    until = until_ms(s) if st == "printing" else None
    if until:
        # The deck counts down by itself, and the layer goes on the second line.
        v.update(until=until, label="{until} left")
    else:
        v["label"] = WORDS.get(st, st)
    layer = layer_text(s)
    if layer:
        v.update(caption=f"Layer {layer}", captionIcon="layers")
    if st == "complete":
        v["value"] = 100
    if st in ("standby", "offline"):  # Cancelled and failed prints keep where they stopped
        v["value"] = 0
    return v


def p_layer(s: dict) -> dict:
    layer = layer_text(s)
    return {"label": layer or "No print", "icon": "layers", "style": None if layer else "dim"}


def history(temps: dict, name: str) -> list | None:
    """The last 20 minutes (Moonraker keeps one reading a second), a reading every 15 s, as [seconds ago, °C]."""
    t = (temps.get(name) or {}).get("temperatures") or []
    if not t:
        return None
    step = 15
    picked = t[-1::-step][::-1]
    return [[f"{(len(picked) - 1 - i) * step}s", round(v, 1)] for i, v in enumerate(picked)]


def heater(s: dict, temps: dict, name: str, top: float, title: str) -> dict:
    h = s[name]
    t, target = h["temperature"], h["target"]
    v = {"value": round(t), "min": 0, "max": top, "unit": "°", "fill": "up", "label": title, "span": "20min"}
    graph = history(temps, name)
    if graph:
        v["history"] = graph
    if target > 0:
        # The target is a line on the bar; close to it, a steady color, else orange while heating.
        v.update(marker=target, caption=f"→ {round(target)}°", color="red" if abs(t - target) <= 3 else "orange")
    else:
        v["color"] = "grey"
    return v


def p_temps(s: dict, temps: dict) -> dict:
    """Both heaters over the last 20 minutes as a drawing: a line each (against its own scale), its
    target dashed, and the current temperatures written on top."""
    w, h = 300, 150
    shapes = []
    for i, (name, top, color, title) in enumerate((("extruder", 300, "orange", "Hotend"), ("heater_bed", 110, "accent", "Bed"))):
        readings = ((temps.get(name) or {}).get("temperatures") or [])[-1200:][::10]
        if len(readings) >= 2:
            n = len(readings)
            points = []
            for j, t in enumerate(readings):
                points += [round(j * w / (n - 1), 1), round(h - min(t, top) / top * h, 1)]
            shapes.append({"type": "polyline", "points": points, "stroke": color, "width": 2.5})
        heater_ = s[name]
        if heater_["target"] > 0:
            y = round(h - heater_["target"] / top * h, 1)
            shapes.append({"type": "line", "x1": 0, "y1": y, "x2": w, "y2": y, "stroke": color, "width": 1, "dash": [4, 4], "opacity": 0.7})
        text = f"{title} {round(heater_['temperature'])}°" + (f" → {round(heater_['target'])}°" if heater_["target"] > 0 else "")
        shapes.append({"type": "text", "text": text, "x": 4, "y": 2 + i * 24, "w": 292, "h": 24, "size": 14, "fill": color})
    return {"draw": {"box": [0, 0, w, h], "shapes": shapes}}


def p_fan(s: dict) -> dict:
    speed = round(s["fan"]["speed"] * 100)
    return {"value": speed, "unit": "%", "label": "Fan", "icon": "mode_fan", "color": "cyan" if speed else "grey"}


def p_status(s: dict) -> dict:
    st = state(s)
    name = s["print_stats"]["filename"]
    shown = name.rsplit("/", 1)[-1].removesuffix(".gcode") if name and st != "standby" else WORDS[st]
    return {"label": shown, "icon": {"paused": "pause", "complete": "check_circle", "error": "warning", "offline": "warning"}.get(st, "print"),
            "color": COLORS.get(st, "primary"), "style": "bright" if st == "printing" else "dim"}


def p_elapsed(s: dict) -> dict:
    ps = s["print_stats"]
    if state(s) == "paused":
        # Paused: a count-up would keep going, so a fixed time instead.
        return {"label": fmt_duration(ps["total_duration"]), "icon": "pause", "color": "yellow"}
    if state(s) not in ACTIVE:
        return {"label": "—", "icon": "schedule", "style": "dim"}
    # A relative time, so the deck's clock and this server's don't have to agree.
    return {"since": f"{ps['total_duration']:.1f}s", "icon": "schedule"}


def p_finish(s: dict) -> dict:
    """When the print should end, written by the deck in its own clock format."""
    until = until_ms(s)
    if not until:
        return {"label": "—", "icon": "flag", "style": "dim"}
    return {"until": until, "label": "{until:time}", "icon": "flag"}


def p_thumbnail(s: dict) -> dict:
    """The sliced model's preview, through this plugin (so the deck needn't reach the printer). No image: nothing to show."""
    return {"image": "thumbnail.png"} if thumbnail_url(s) else {}


def thumbnail_url(s: dict) -> str | None:
    """Moonraker's URL for the current print's largest thumbnail, or None."""
    name = s["print_stats"]["filename"]
    m = metadata(name)
    thumbs = sorted((m or {}).get("thumbnails") or [], key=lambda t: t["width"])
    if not thumbs:
        return None
    folder = name.rsplit("/", 1)[0] + "/" if "/" in name else ""
    return f"{args.moonraker.rstrip('/')}/server/files/gcodes/{quote(folder + thumbs[-1]['relative_path'])}"


def fmt_duration(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600}:{sec // 60 % 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


def whole_state() -> dict:
    """Every widget's part, by key; refreshIn (for all of them) is quicker while printing."""
    try:
        s, temps = status()
    except Exception as e:  # noqa: BLE001
        sys.stderr.write(f"printer: {e}\n")
        # Answering with a state (not an error) keeps the widgets readable; enabled: false dims them.
        off = {"label": "Offline", "icon": "warning", "color": "error", "enabled": False}
        return {k: off for k in KEYS} | {"thumbnail": {}, "refreshIn": "30s"}
    parts = {
        "progress": p_progress(s), "status": p_status(s), "layer": p_layer(s), "elapsed": p_elapsed(s), "finish": p_finish(s),
        "hotend": heater(s, temps, "extruder", 300, "Hotend"), "bed": heater(s, temps, "heater_bed", 110, "Bed"),
        "fan": p_fan(s), "thumbnail": p_thumbnail(s), "temps": p_temps(s, temps),
    }
    # Fields set to None are left out.
    return {k: {f: x for f, x in v.items() if x is not None} for k, v in parts.items()} | {"refreshIn": poll_for(s)}


KEYS = ["progress", "status", "layer", "elapsed", "finish", "hotend", "bed", "fan", "temps"]


def manifest() -> dict:
    def w(key, title, view, wd, h, icon=None):
        return {"id": key, "title": title, "view": view, "url": "state", "key": key, "w": wd, "h": h} | ({"icon": icon} if icon else {})
    widgets = [
        w("progress", "Print progress", "progress", 4, 1, "print"),
        w("status", "Print status", "text", 3, 1),
        w("layer", "Layer", "text", 2, 1),
        w("elapsed", "Elapsed", "text", 2, 1),
        w("finish", "Finishes at", "text", 2, 1),
        w("hotend", "Hotend", "progress", 1, 2, "local_fire_department"),
        w("bed", "Bed", "progress", 1, 2, "heat"),
        w("fan", "Part fan", "progress", 2, 1, "mode_fan"),
        w("thumbnail", "Model preview", "picture", 2, 2),
        w("temps", "Temperatures", "drawing", 3, 2, "thermostat"),
    ]
    if args.webcam:
        widgets.append({"id": "webcam", "title": "Webcam", "view": "picture", "url": "webcam.jpg", "poll": "10s", "w": 3, "h": 2})
    return {"name": "Printer", "icon": "print", "widgets": widgets}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def send_json(self, obj: dict, code: int = 200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_bytes(self, body: bytes, kind: str):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def proxy(self, url: str | None):
        """Passes an image from the printer through, so the deck needn't resolve the printer's name."""
        try:
            if not url:
                raise LookupError("no image")
            with urlopen(url, timeout=5) as r:
                return self.send_bytes(r.read(8 * 1024 * 1024), r.headers.get_content_type())
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(f"{url}: {e}\n")
            return self.send_json({"error": "image unavailable"}, 502)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/deck":
            return self.send_json(manifest())
        if path == "/state":
            return self.send_json(whole_state())
        if path == "/thumbnail.png":
            try:
                return self.proxy(thumbnail_url(status()[0]))
            except Exception:  # noqa: BLE001
                return self.send_json({"error": "printer offline"}, 502)
        if path == "/webcam.jpg" and args.webcam:
            return self.proxy(args.webcam)
        return self.send_json({"error": "not found"}, 404)

    def log_message(self, fmt, *a):
        sys.stderr.write("%s %s\n" % (time.strftime("%H:%M:%S"), fmt % a))


def installed_settings() -> dict:
    """The settings the desktop keeps for this plugin (plugin.json lists them), when it runs it."""
    try:
        with open(os.environ["DECK_SETTINGS"]) as f:
            return json.load(f)
    except (KeyError, OSError, ValueError):
        return {}


def exit_with_deck():
    """Run by Deck's desktop: it closes stdin when it quits or stops the plugin, so stop then."""
    def wait():
        try:
            sys.stdin.read()
        finally:
            os._exit(0)
    threading.Thread(target=wait, daemon=True).start()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--moonraker", default="http://localhost:7125")
    p.add_argument("--webcam", default=None, help="snapshot URL, or empty for none (default: Mainsail's, on Moonraker's host)")
    p.add_argument("--port", type=int, default=8788)
    args = p.parse_args()
    host = "0.0.0.0"
    if os.environ.get("DECK_PORT"):
        # Installed: only on this PC, at the port the desktop picked, with the desktop's settings.
        host, args.port = "127.0.0.1", int(os.environ["DECK_PORT"])
        conf = installed_settings()
        args.moonraker = conf.get("moonraker") or args.moonraker
        # Empty means Mainsail's; "none" turns the webcam widget off.
        args.webcam = {"": None, "none": ""}.get(conf.get("webcam", ""), conf.get("webcam"))
        exit_with_deck()
    if args.webcam is None:
        args.webcam = f"http://{urlparse(args.moonraker).hostname}/webcam/?action=snapshot"
    print(f"Deck printer plugin on http://{host}:{args.port}/deck, reading {args.moonraker}")
    ThreadingHTTPServer((host, args.port), Handler).serve_forever()
