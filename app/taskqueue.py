"""File d'attente persistante du panneau.

Une seule tâche lourde à la fois, dans l'ordre. Une tâche est une description
(action + paramètres), jamais une fonction : elle survit donc à un redémarrage.

- state/queue.json         tâches en attente (et celle en cours)
- state/queue-history.json dernières tâches terminées
- state/spool/             dépôt des tâches venant de la ligne de commande (app.py backup)
- state/worker.lock        tenu par le service tant que la file est active
- state/engine.lock        tenu pendant toute tâche, y compris en ligne de commande
"""
import fcntl
import json
import re
import secrets
import threading
import time
import urllib.request

import config
import insights as ins
import mcengine as eng
import redact
import tasks

QUEUE_FILE = eng.STATE / "queue.json"
HISTORY_FILE = eng.STATE / "queue-history.json"
SETTINGS_FILE = eng.STATE / "settings.json"
SPOOL = eng.STATE / "spool"
WORKER_LOCK = eng.STATE / "worker.lock"
ENGINE_LOCK = eng.STATE / "engine.lock"

HISTORY_MAX = 40
QUEUE_MAX = 50
LATE_MAX = 6 * 3600          # tâche programmée manquée de plus de 6 h : on demande
SCHEDULE_MAX = 60 * 86400
SITE = config.PUBLIC_URL

DEFAULTS = {"autostop": True, "autostop_minutes": 30, "autostop_backup": True,
            "warn_minutes": 5, "notify": True,
            "wake": True, "crash_restart": True, "disk_alert_gb": 10,
            "backup_every": "week", "backup_day": 6, "backup_hour": 5, "backup_keep": 4}

_cond = threading.Condition(threading.RLock())
_queue = []
_history = []
_running = None
_external = False
_worker_fd = None


# --------------------------------------------------------------------------- #
# réglages
# --------------------------------------------------------------------------- #
def settings():
    data = eng.read_json(SETTINGS_FILE, {})
    out = dict(DEFAULTS)
    if isinstance(data, dict):
        out.update({k: v for k, v in data.items() if k in DEFAULTS})
    return out


def set_settings(payload):
    cur = settings()
    for key in ("autostop", "autostop_backup", "notify", "wake", "crash_restart"):
        if key in payload:
            cur[key] = bool(payload[key])
    try:
        if "autostop_minutes" in payload:
            cur["autostop_minutes"] = max(10, min(720, int(payload["autostop_minutes"])))
        if "warn_minutes" in payload:
            cur["warn_minutes"] = max(0, min(15, int(payload["warn_minutes"])))
        if "disk_alert_gb" in payload:
            cur["disk_alert_gb"] = max(0, min(100, int(payload["disk_alert_gb"])))
        for key, low, high in (("backup_day", 0, 6), ("backup_hour", 0, 23), ("backup_keep", 1, 50)):
            if key in payload:
                cur[key] = max(low, min(high, int(payload[key])))
    except (TypeError, ValueError):
        raise eng.JobError("nombre invalide")
    if payload.get("backup_every") in ("off", "day", "week"):
        cur["backup_every"] = payload["backup_every"]
    eng.write_json(SETTINGS_FILE, cur)
    return cur


# --------------------------------------------------------------------------- #
# stockage
# --------------------------------------------------------------------------- #
def _save():
    items = ([_running] if _running else []) + _queue
    eng.write_json(QUEUE_FILE, {"tasks": items})
    eng.write_json(HISTORY_FILE, {"tasks": _history[:HISTORY_MAX]})


def public(t):
    keys = ("id", "action", "world", "title", "user", "created", "at", "chain", "status",
            "reason", "started", "ended", "note")
    return {k: t.get(k) for k in keys}


def _to_history(t, status, reason="", note=""):
    t["status"] = status
    t["reason"] = str(reason or "")[:600]
    t["note"] = note
    t["ended"] = int(time.time())
    _history.insert(0, t)
    del _history[HISTORY_MAX:]


def snapshot():
    with _cond:
        return {
            "running": public(_running) if _running else None,
            "tasks": [public(t) for t in _queue],
            "history": [public(t) for t in _history[:12]],
            "external": _external,
        }


def running_task():
    with _cond:
        if not _running:
            return None
        return dict(public(_running), save=bool((_running["params"].get("opts") or {}).get("save")))


def find(tid):
    with _cond:
        items = ([_running] if _running else []) + _queue + _history
        return next((t for t in items if t["id"] == tid), None)


# --------------------------------------------------------------------------- #
# ajout
# --------------------------------------------------------------------------- #
def make(action, world, title, params=None, user="", at=0, chain=""):
    return {"id": time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3),
            "action": action, "world": world, "title": title, "params": params or {},
            "user": user or "?", "created": int(time.time()), "at": int(at or 0),
            "chain": chain, "status": "queued", "reason": "", "started": None, "ended": None,
            "note": ""}


def _same(a, b):
    return all(a[k] == b[k] for k in ("action", "world", "params", "at"))


def parse_at(value):
    if not value:
        return 0
    try:
        at = int(value)
    except (TypeError, ValueError):
        raise eng.JobError("date invalide")
    now = time.time()
    if at < now - 60:
        raise eng.JobError("cette date est déjà passée")
    if at > now + SCHEDULE_MAX:
        raise eng.JobError("programmation limitée à 60 jours")
    return at if at > now else 0


def _waiting(q):
    """En attente de son tour, hors tâches programmées pour plus tard et suspendues."""
    return q["status"] == "queued" and q["at"] <= time.time()


def add(new):
    """Ajoute une tâche (ou un enchaînement). Un double clic ne crée pas de doublon."""
    global _queue
    with _cond:
        if len(_queue) + len(new) > QUEUE_MAX:
            raise eng.JobError("file d'attente pleine (%d tâches)" % QUEUE_MAX)
        if len(new) == 1:
            t = new[0]
            # seule la dernière tâche du même monde compte : lancer, arrêter, relancer reste permis
            active = [q for q in ([_running] if _running else []) + _queue
                      if q["world"] == t["world"] and q["status"] != "held" and q["at"] == t["at"]]
            if active and _same(active[-1], t):
                return {"task": public(active[-1]), "duplicate": True, "count": 1,
                        "position": _position(active[-1]), "after": ""}
            # redemander une tâche suspendue la remplace
            _queue = [q for q in _queue
                      if not (q["status"] == "held" and not q["chain"] and _same(q, t))]
        before = next((q for q in reversed(_queue) if _waiting(q)), None) or _running
        _queue.extend(new)
        _save()
        _cond.notify_all()
        return {"task": public(new[0]), "duplicate": False, "count": len(new),
                "position": _position(new[0]), "after": before["title"] if before else ""}


def _position(t):
    """0 = en cours ou prête à partir, 1 = juste derrière celle en cours, etc."""
    if _running and _running["id"] == t["id"]:
        return 0
    pos = 1 if _running else 0
    for q in _queue:
        if q["id"] == t["id"]:
            return pos
        if _waiting(q):
            pos += 1
    return 0


# --------------------------------------------------------------------------- #
# gestion
# --------------------------------------------------------------------------- #
def _get(tid):
    t = next((q for q in _queue if q["id"] == tid), None)
    if not t:
        raise eng.JobError("cette tâche n'est plus en attente")
    return t


def remove(tid):
    with _cond:
        t = _get(tid)
        gone = [t]
        if t["chain"]:      # retirer une étape retire aussi les suivantes
            idx = _queue.index(t)
            gone = [q for i, q in enumerate(_queue) if q["chain"] == t["chain"] and i >= idx]
        for q in gone:
            _queue.remove(q)
            _to_history(q, "removed")
        _save()
        return gone


def move(tid, delta):
    with _cond:
        t = _get(tid)
        i = _queue.index(t)
        j = i + (1 if delta > 0 else -1)
        if not 0 <= j < len(_queue):
            return t
        if t["chain"] and _queue[j]["chain"] == t["chain"]:
            raise eng.JobError("les étapes d'un enchaînement gardent leur ordre")
        _queue[i], _queue[j] = _queue[j], _queue[i]
        _save()
        return t


def _release(t):
    for q in _queue:
        if q["status"] == "held" and (q["id"] == t["id"] or (t["chain"] and q["chain"] == t["chain"])):
            q["status"], q["reason"] = "queued", ""
            if q["at"] < time.time():
                q["at"] = 0


def resume(tid):
    with _cond:
        t = _get(tid)
        _release(t)
        _save()
        _cond.notify_all()
        return t


def retry(tid):
    """Relance une tâche échouée, à sa place devant la suite de son enchaînement."""
    with _cond:
        old = next((h for h in _history if h["id"] == tid), None)
        if not old or old["status"] not in ("error", "cancelled", "interrupted"):
            raise eng.JobError("rien à relancer")
        t = make(old["action"], old["world"], old["title"], old["params"], old["user"], 0, old["chain"])
        idx = next((i for i, q in enumerate(_queue) if t["chain"] and q["chain"] == t["chain"]), len(_queue))
        _queue.insert(idx, t)
        _history.remove(old)
        _release(t)
        _save()
        _cond.notify_all()
        return t


# --------------------------------------------------------------------------- #
# exécution
# --------------------------------------------------------------------------- #
def _hold_after(t, why):
    """Suspend ce qui dépendait d'une tâche ratée ; le reste de la file continue."""
    now = time.time()
    n = 0
    for q in _queue:
        linked = (t["chain"] and q["chain"] == t["chain"]) or \
                 (t["world"] and q["world"] == t["world"] and q["at"] <= now)
        if linked and q["status"] == "queued":
            q["status"], q["reason"] = "held", why
            n += 1
    return n


def _next():
    now = time.time()
    seen = set()
    for t in _queue:
        if t["chain"]:
            if t["chain"] in seen:      # une étape attend toujours la précédente
                continue
            seen.add(t["chain"])
        if t["status"] != "queued" or t["at"] > now:
            continue
        if t["at"] and now - t["at"] > LATE_MAX:
            t["status"], t["reason"] = "held", "Heure programmée manquée : à reprendre si c'est encore utile."
            _save()
            continue
        return t
    return None


def _read_spool():
    for f in sorted(SPOOL.glob("*.json")):
        data = eng.read_json(f, None)
        if isinstance(data, dict) and data.get("id") and data.get("action") == "backup":
            t = make("backup", data.get("world"), data.get("title") or "Sauvegarde",
                     data.get("params") or {}, "planification")
            t["id"] = str(data["id"])
            _queue.append(t)
            _save()
        f.unlink(missing_ok=True)


def notify(level, text):
    """Message vers PANEL_NOTIFY_URL : Discord, Slack, ou tout service qui accepte un texte brut (ntfy...)."""
    if not config.NOTIFY_URL or level == "noise" or not settings()["notify"]:
        return
    text = redact.ips(redact.secrets(text))
    url, body, kind = config.NOTIFY_URL, text.encode(), "text/plain; charset=utf-8"
    if "/api/webhooks/" in url:
        body, kind = json.dumps({"content": text[:1900], "allowed_mentions": {"parse": []}}).encode(), "application/json"
    elif "hooks.slack.com" in url:
        body, kind = json.dumps({"text": text}).encode(), "application/json"

    def send():
        try:
            urllib.request.urlopen(urllib.request.Request(
                url, data=body, headers={"Content-Type": kind, "User-Agent": config.UA}), timeout=20).close()
        except Exception as exc:  # noqa: BLE001 : l'adresse contient souvent un secret, elle n'est jamais écrite
            print("notification non envoyée : %s" % type(exc).__name__, flush=True)
    threading.Thread(target=send, daemon=True).start()


def _report(t, job, held):
    if job.status == "error":
        first = ((job.error or "").splitlines() or [""])[0][:300]
        msg = "Minecraft : « %s » a échoué. %s" % (t["title"], first)
        if held:
            msg += " %d tâche(s) liée(s) suspendue(s)." % held
        notify("urgent", (msg + " " + SITE).strip())
    elif job.status == "done" and t["action"] in ("backup", "restore", "archive", "create", "copy", "worldzip", "upgrade"):
        minutes = max(1, round((job.ended - job.started) / 60))
        text = job.result.get("note") or "terminé en %d min" % minutes
        notify("noise" if job.result.get("unchanged") else "useful",
               "Minecraft : %s, %s." % (t["title"], text))


def _execute(t):
    global _running
    job = eng.Job(t["action"], t["world"], t["title"])
    eng.register_job(job)
    eng.run_job(job, lambda j: tasks.run(t, j))
    held = 0
    with _cond:
        if job.status in ("error", "cancelled"):
            held = _hold_after(t, "Suspendue : « %s » %s." % (
                t["title"], "a échoué" if job.status == "error" else "a été annulée"))
        elif job.result.get("skip_chain") and t["chain"]:
            for q in [q for q in _queue if q["chain"] == t["chain"]]:
                _queue.remove(q)
        _running = None
        _to_history(t, job.status, job.error, job.result.get("note", ""))
        _save()
    if job.status == "error":
        ins.audit(t["user"], "echec_" + t["action"], t["world"], "%s : %s" % (t["title"], job.error))
    _report(t, job, held)


_stopped = threading.Event()


def stop():
    """Plus aucune tâche ne part : le panneau s'arrête. Celles qui attendent restent dans la file."""
    _stopped.set()


def _loop():
    global _running, _external
    engine = open(ENGINE_LOCK, "w")
    while not _stopped.is_set():
        try:
            with _cond:
                _read_spool()
                t = _next()
                if not t:
                    _cond.wait(1.0)
                    continue
                try:
                    fcntl.flock(engine, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    _external = False
                except OSError:
                    _external = True        # une sauvegarde en ligne de commande est en cours
                    _cond.wait(3.0)
                    continue
                _queue.remove(t)
                t["status"], t["started"] = "running", int(time.time())
                _running = t
                _save()
            try:
                _execute(t)
            finally:
                _running = None
                fcntl.flock(engine, fcntl.LOCK_UN)
        except Exception as exc:  # noqa: BLE001
            print("file d'attente : %s" % exc, flush=True)
            time.sleep(2)


# --------------------------------------------------------------------------- #
# arrêt automatique sans joueur
# --------------------------------------------------------------------------- #
IDLE = {}       # id du monde -> instant depuis lequel il est vide
WORK = re.compile(r"\bETA\b|\bimporting\b|\bpre-?gen|\[Chunky\]|chunks? (?:processed|generated|at )", re.I)
_last_work = {}


def working(w):
    """Vrai si le journal montre un import ou une prégénération qui avance depuis le dernier contrôle."""
    lines = [x for x in eng.log_tail(w, 400).splitlines() if WORK.search(x)]
    last = lines[-1] if lines else ""
    moved = bool(last) and last != _last_work.get(w["id"])
    _last_work[w["id"]] = last
    return moved


def _busy_with(wid):
    with _cond:
        return bool(_running) or any(q["world"] == wid and _waiting(q) for q in _queue)


def check_idle(now=None):
    now = now or time.time()
    conf = settings()
    alive = {w["id"]: w for w, _ in eng.running_worlds()}
    for wid in list(IDLE):
        if wid not in alive:
            IDLE.pop(wid, None)
    for wid, w in alive.items():
        # nombre inconnu (RCON muet, démarrage) : on ne considère jamais le monde comme vide
        if not conf["autostop"] or _busy_with(wid) or working(w) or eng.player_count(w) != 0:
            IDLE.pop(wid, None)
            continue
        since = IDLE.setdefault(wid, now)
        if now - since < conf["autostop_minutes"] * 60:
            continue
        IDLE.pop(wid, None)
        name = w.get("name", wid)
        chain = "auto-" + secrets.token_hex(3)
        new = [make("stop", wid, "Arrêt de %s (personne depuis %d min)" % (name, conf["autostop_minutes"]),
                    {"only_if_empty": True}, "automatique", 0, chain)]
        if conf["autostop_backup"]:
            new.append(make("backup", wid, "Sauvegarde de %s" % name, {"full": False}, "automatique", 0, chain))
        add(new)
        ins.audit("automatique", "stop", wid, "personne depuis %d min" % conf["autostop_minutes"])


def _idle_loop():
    while True:
        time.sleep(60)
        try:
            check_idle()
        except Exception as exc:  # noqa: BLE001
            print("arrêt automatique : %s" % exc, flush=True)


def idle_info():
    return {wid: int(ts) for wid, ts in list(IDLE.items())}


# --------------------------------------------------------------------------- #
# démarrage
# --------------------------------------------------------------------------- #
def load():
    """Recharge la file. Une tâche coupée par un redémarrage n'est jamais rejouée seule."""
    global _queue, _history
    items = eng.read_json(QUEUE_FILE, {}).get("tasks", [])
    _history = eng.read_json(HISTORY_FILE, {}).get("tasks", [])
    cut = [t for t in items if t.get("status") == "running"]
    _queue = [t for t in items if t.get("status") != "running"]
    for t in cut:
        _hold_after(t, "Suspendue : « %s » a été interrompue." % t["title"])
        _to_history(t, "interrupted", "Interrompue par un redémarrage du panneau.")
        notify("urgent", "Minecraft : « %s » a été interrompue par un redémarrage. "
                         "À relancer dans la file d'attente. %s" % (t["title"], SITE))
    _save()


def start():
    global _worker_fd
    SPOOL.mkdir(parents=True, exist_ok=True)
    _worker_fd = open(WORKER_LOCK, "w")
    fcntl.flock(_worker_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with _cond:
        load()
    threading.Thread(target=_loop, name="queue", daemon=True).start()
    threading.Thread(target=_idle_loop, name="idle", daemon=True).start()


# --------------------------------------------------------------------------- #
# côté ligne de commande
# --------------------------------------------------------------------------- #
def worker_alive():
    try:
        with open(WORKER_LOCK, "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except OSError:
        return True


def submit_and_wait(world, title, params):
    """Dépose une sauvegarde dans la file du service et attend son résultat."""
    tid = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)
    SPOOL.mkdir(parents=True, exist_ok=True)
    eng.write_json(SPOOL / (tid + ".json"),
                   {"id": tid, "action": "backup", "world": world, "title": title, "params": params})
    dead_since = None
    while True:
        time.sleep(2)
        done = next((t for t in eng.read_json(HISTORY_FILE, {}).get("tasks", []) if t["id"] == tid), None)
        if done:
            return done
        waiting = next((t for t in eng.read_json(QUEUE_FILE, {}).get("tasks", []) if t["id"] == tid), None)
        if waiting and waiting["status"] == "held":
            return waiting
        if worker_alive():
            dead_since = None
        else:
            dead_since = dead_since or time.time()
            if time.time() - dead_since > 120:
                return {"status": "error", "reason": "le panneau est arrêté, la tâche reste en attente"}
