"""Sauvegarde automatique de tous les mondes présents, chaque jour ou chaque semaine.

Une heure manquée (machine éteinte) est rattrapée au démarrage suivant. Un monde inchangé n'est pas renvoyé.
"""
import datetime
import threading
import time

import mcengine as eng
import taskqueue as tq

FILE = eng.STATE / "schedule.json"


def last_due(conf, now):
    """Dernier rendez-vous passé, en secondes."""
    t = datetime.datetime.fromtimestamp(now)
    due = t.replace(hour=conf["backup_hour"], minute=10, second=0, microsecond=0)
    if conf["backup_every"] == "week":
        due -= datetime.timedelta(days=(due.weekday() - conf["backup_day"]) % 7)
    if due > t:
        due -= datetime.timedelta(days=7 if conf["backup_every"] == "week" else 1)
    return due.timestamp()


def tick(now=None):
    now = now or time.time()
    conf = tq.settings()
    done = eng.read_json(FILE, {}).get("done")
    if done is None:            # première installation : on attend le prochain rendez-vous
        eng.write_json(FILE, {"done": now})
        return 0
    if conf["backup_every"] == "off" or done >= last_due(conf, now):
        return 0
    eng.write_json(FILE, {"done": now})
    n = 0
    for w in eng.worlds():
        if eng.wdir(w).exists() and not eng.is_incomplete(w["id"]):
            tq.add([tq.make("backup", w["id"], "Sauvegarde de %s" % w.get("name", w["id"]),
                            {"full": False, "keep": conf["backup_keep"], "keep_full": 2}, "planification")])
            n += 1
    return n


def start():
    def loop():
        while True:
            try:
                tick()
            except Exception as exc:  # noqa: BLE001
                print("sauvegarde automatique : %s" % exc, flush=True)
            time.sleep(60)
    threading.Thread(target=loop, name="scheduler", daemon=True).start()
