"""Suivi de l'espace disque : détail par monde, évolution, alerte avant saturation."""
import os
import shutil
import threading
import time

import config
import mcengine as eng
import taskqueue as tq

DISK_FILE = eng.STATE / "disk.json"
SCAN_EVERY = 6 * 3600
CHECK_EVERY = 600
KEEP_DAYS = 90
GB = 1024 ** 3
_lock = threading.Lock()
_scanning = False


def category(rel):
    p = "/" + rel.lower()
    if "distanthorizons" in p or "/voxy" in p:
        return "Vue lointaine (cache des mods)"
    if "/region/" in p:
        if "the_nether" in p or "/dim-1/" in p:
            return "Terrain du Nether"
        if "the_end" in p or "/dim1/" in p:
            return "Terrain de l'End"
        return "Terrain (surface et autres)"
    if "/entities/" in p or "/poi/" in p:
        return "Entités"
    if p.startswith(("/logs/", "/crash-reports/")):
        return "Journaux"
    if p.startswith("/mods/"):
        return "Mods"
    if "backup" in p.split("/")[1]:
        return "Copies locales"
    return "Autre"


def measure(d):
    parts, total = {}, 0
    for root, _, files in os.walk(str(d)):
        for name in files:
            full = os.path.join(root, name)
            try:
                size = os.lstat(full).st_blocks * 512
            except OSError:
                continue
            total += size
            key = category(os.path.relpath(full, str(d)))
            parts[key] = parts.get(key, 0) + size
    return total, sorted(([k, v] for k, v in parts.items()), key=lambda x: -x[1])


def scan():
    """Mesure tous les mondes présents. Un seul passage à la fois."""
    global _scanning
    with _lock:
        if _scanning:
            return
        _scanning = True
    try:
        found = {}
        for w in eng.worlds():
            d = eng.wdir(w)
            if d.exists():
                total, parts = measure(d)
                found[w["id"]] = {"name": w.get("name", w["id"]), "total": total, "parts": parts}
        data = eng.read_json(DISK_FILE, {})
        day = time.strftime("%Y-%m-%d")
        hist = [h for h in data.get("history", []) if h["day"] != day]
        hist.append({"day": day, "free": shutil.disk_usage(config.DATA).free,
                     "worlds": {k: v["total"] for k, v in found.items()}})
        data.update(scanned=int(time.time()), worlds=found, history=hist[-KEEP_DAYS:])
        eng.write_json(DISK_FILE, data)
    finally:
        _scanning = False


def scan_async():
    threading.Thread(target=scan, daemon=True).start()


def _growth(hist, wid, days=7):
    """Évolution d'un monde sur ses derniers jours de présence continue : (octets, nombre de jours)."""
    cut = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
    run = []
    for h in reversed(hist):
        if h["day"] < cut or wid not in h["worlds"]:
            break
        run.append(h)
    if len(run) < 2:
        return None
    return {"bytes": run[0]["worlds"][wid] - run[-1]["worlds"][wid], "from": run[-1]["day"]}


def report():
    data = eng.read_json(DISK_FILE, {})
    hist = data.get("history", [])
    du = shutil.disk_usage(config.DATA)
    worlds = []
    for w in eng.worlds():
        m = data.get("worlds", {}).get(w["id"])
        if m and eng.wdir(w).exists():
            worlds.append(dict(m, id=w["id"], growth=_growth(hist, w["id"])))
    return {"free": du.free, "total": du.total, "scanned": data.get("scanned"), "scanning": _scanning,
            "alert_gb": tq.settings()["disk_alert_gb"], "worlds": sorted(worlds, key=lambda x: -x["total"]),
            "history": [{"day": h["day"], "free": h["free"]} for h in hist[-30:]]}


def check_alert(free=None):
    """Prévient une fois sous le seuil, une fois sous la moitié, puis se réarme 5 Go au-dessus."""
    free = shutil.disk_usage(config.DATA).free if free is None else free
    limit = tq.settings()["disk_alert_gb"] * GB
    data = eng.read_json(DISK_FILE, {})
    before = data.get("alert", 0)
    level = 0 if not limit else (2 if free < limit / 2 else (1 if free < limit else 0))
    if level == 0 and before and limit and free < limit + 5 * GB:
        return
    if level > before:
        top = max(data.get("worlds", {}).values(), key=lambda x: x["total"], default=None)
        tip = " Le plus gros monde : %s (%s)." % (top["name"], eng.human(top["total"])) if top else ""
        tq.notify("urgent", "Minecraft : il ne reste que %s sur le disque.%s "
                            "« Archiver et libérer » fait de la place. %s" % (eng.human(free), tip, tq.SITE))
    if level != before:
        data["alert"] = level
        eng.write_json(DISK_FILE, data)


def _loop():
    while True:
        try:
            if time.time() - (eng.read_json(DISK_FILE, {}).get("scanned") or 0) > SCAN_EVERY:
                scan()
            check_alert()
            eng.trim_console_logs()
        except Exception as exc:  # noqa: BLE001
            print("suivi du disque : %s" % exc, flush=True)
        time.sleep(CHECK_EVERY)


def start():
    threading.Thread(target=_loop, name="disk", daemon=True).start()
