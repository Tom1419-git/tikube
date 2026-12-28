"""Présence des joueurs, journal de l'application et audit des actions.

- présence : index incrémental des « joined the game » / « left the game » lus dans
  logs/latest.log et les archives .log.gz de chaque monde. Les événements sont
  conservés 90 jours dans state/presence.json ; on ne relit jamais deux fois le
  même octet.
- audit    : une ligne JSON par action faite depuis l'interface (qui, quoi, quand).
- journal  : le journal de MC Admin (applog.py), filtrable par niveau et par texte.
"""
import gzip
import json
import os
import re
import threading
import time

import applog
import mcengine as eng

STATE = eng.STATE
PRESENCE_DB = STATE / "presence.json"
AUDIT_FILE = STATE / "audit.jsonl"
KEEP = 90 * 86400

_MONTHS = {m: i + 1 for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}

# Deux formats d'horodatage :
#   Forge  : [26Nov2026 22:33:12.123] [Server thread/INFO] [...]: Alex joined the game
#   Fabric / vanilla : [22:35:25] [Server thread/INFO]: System chat: Steve joined the game
# Le second n'a pas de date : on la reconstruit en remontant le fichier depuis
# sa fin, dont la date est connue (nom de l'archive ou date de modification).
_DATED = re.compile(r"^\[(\d{2})([A-Za-z]{3})(\d{4}) (\d{2}):(\d{2}):(\d{2})(?:\.\d+)?\]")
_TIMED = re.compile(r"^\[(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?\]")
_WHO = re.compile(r"\]: (?:System chat: )?([A-Za-z0-9_]{1,16}) (joined|left) the game")
_GZ_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})-\d+\.log\.gz$")
FORMAT = 2          # version de l'index ; un changement force une relecture des logs

_index_lock = threading.Lock()
_last_index = 0.0


def _mk(y, mo, d, secs):
    try:
        return int(time.mktime((y, mo, d, secs // 3600, (secs // 60) % 60,
                                secs % 60, 0, 0, -1)))
    except (ValueError, OverflowError):
        return None


def _classify(line):
    """Type d'événement d'une ligne : (type, joueur) ou None."""
    if " the game" in line:
        m = _WHO.search(line)
        if m:
            return ("join" if m.group(2) == "joined" else "leave", m.group(1))
        return None
    if "]: Stopping server" in line:
        return ("stop", None)
    if "]: Starting minecraft server version" in line:
        return ("start", None)
    return None


def _parse(text, wid, anchor):
    """Événements d'un bloc de log.

    anchor : epoch du dernier instant couvert par le bloc (fin de journée de
    l'archive, ou date de modification de latest.log). Sert uniquement aux
    lignes sans date : on remonte le bloc et on recule d'un jour chaque fois
    que l'heure « augmente » en remontant (passage de minuit).
    """
    rows = []                         # (epoch | None, secondes du jour | None, événement)
    for line in text.splitlines():
        if not line.startswith("["):
            continue
        ev = _classify(line)
        m = _DATED.match(line)
        if m:
            if not ev:
                continue          # date absolue : pas besoin de suivre les autres lignes
            day, mon, year, hh, mm, ss = m.groups()
            month = _MONTHS.get(mon.capitalize())
            t = _mk(int(year), month, int(day), int(hh) * 3600 + int(mm) * 60 + int(ss)) if month else None
            rows.append((t, None, ev))
            continue
        m = _TIMED.match(line)
        if m:
            hh, mm, ss = (int(x) for x in m.groups())
            rows.append((None, hh * 3600 + mm * 60 + ss, ev))

    lt = time.localtime(anchor)
    day = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 12, 0, 0, 0, 0, -1))
    anchor_secs = lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec
    later = anchor_secs
    out = []
    for t, secs, ev in reversed(rows):
        if secs is not None:
            # saut d'une heure ou plus vers l'avant en remontant = minuit franchi
            # (la marge absorbe les lignes écrites hors ordre par plusieurs threads)
            if secs > later + 3600:
                day -= 86400
            later = secs
            if ev:
                d = time.localtime(day)
                t = _mk(d.tm_year, d.tm_mon, d.tm_mday, secs)
        if ev and t:
            out.append({"t": t, "p": ev[1], "e": ev[0], "w": wid})
    out.reverse()
    return out


def _read_gz(path):
    try:
        with gzip.open(str(path), "rt", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except Exception:
        return ""


def presence_index(force=False):
    """Met à jour l'index. Rapide quand rien n'a bougé (un seul test de taille)."""
    global _last_index
    now = time.time()
    if not force and now - _last_index < 20:
        return
    _last_index = now
    try:
        _presence_index_locked(now)
    except Exception:
        # sans ca, une erreur laisserait l'index muet pendant 20 s
        _last_index = 0.0
        raise


def _presence_index_locked(now):
    with _index_lock:
        data = eng.read_json(PRESENCE_DB, {"events": [], "files": {}})
        events = data.get("events") or []
        files = data.get("files") or {}
        changed = False
        if data.get("format") != FORMAT:
            # Format 1 ne comprenait pas les logs Fabric : on relit tout ce qui
            # existe encore. Les événements déjà connus sont gardés (les mondes
            # dont les logs ont disparu conservent leur historique) et les
            # doublons sont écartés par leur signature.
            files = {}
            changed = True
        seen = {(e.get("t"), e.get("p"), e.get("e"), e.get("w")) for e in events}

        for w in eng.worlds():
            logdir = eng.wdir(w) / "logs"
            if not logdir.is_dir():
                continue
            wid = w["id"]
            latest = logdir / "latest.log"
            paths = sorted(logdir.glob("*.log.gz"), key=lambda p: p.name) + [latest]
            for path in paths:
                if not path.exists():
                    continue
                key = "%s::%s" % (wid, path.name)
                try:
                    st = path.stat()
                except OSError:
                    continue
                size = st.st_size
                if path == latest:
                    offset = int(files.get(key, 0))
                    ino = "%d:%d" % (st.st_ino, int(getattr(st, "st_birthtime", 0) or 0))
                    if size < offset or files.get(key + "#id") not in (None, ino):
                        offset = 0         # log recréé (redémarrage du serveur)
                    files[key + "#id"] = ino
                    anchor = int(st.st_mtime)
                    if size == offset:
                        continue
                    try:
                        with open(path, "rb") as fh:
                            fh.seek(offset)
                            chunk = fh.read()
                    except OSError:
                        continue
                    cut = chunk.rfind(b"\n")
                    if cut < 0:
                        continue           # ligne en cours d'écriture
                    body = chunk[:cut + 1]
                    files[key] = offset + len(body)
                    text = body.decode("utf-8", "replace")
                else:
                    if key in files:       # archive déjà lue une fois
                        continue
                    m = _GZ_DATE.match(path.name)
                    if not m:              # debug-N.log.gz : doublon du journal principal
                        files[key] = size
                        continue
                    # l'archive porte la date de sa dernière ligne
                    anchor = int(time.mktime((int(m.group(1)), int(m.group(2)),
                                              int(m.group(3)), 23, 59, 59, 0, 0, -1)))
                    files[key] = size
                    text = _read_gz(path)
                for ev in _parse(text, wid, anchor):
                    sig = (ev["t"], ev["p"], ev["e"], ev["w"])
                    if sig in seen:
                        continue
                    seen.add(sig)
                    events.append(ev)
                    changed = True

        kept = [e for e in events if e.get("t", 0) >= now - KEEP]
        if len(kept) != len(events):
            changed = True
        if changed:
            kept.sort(key=lambda e: e["t"])
            eng.write_json(PRESENCE_DB, {"format": FORMAT, "events": kept, "files": files})
            os.chmod(PRESENCE_DB, 0o600)


def _worlds_state():
    status = {}
    for w in eng.worlds():
        path = eng.log_file(w)
        try:
            mtime = int(path.stat().st_mtime)
        except OSError:
            mtime = 0
        running = bool(eng.find_java(eng.wdir(w)))
        status[w["id"]] = {
            "name": w.get("name", w["id"]),
            "running": running,
            "last_log": mtime,
            "players": eng.players(w) if running else [],
        }
    return status


def _sessions(events, status, now):
    """Paires connexion/déconnexion -> sessions, dans l'ordre chronologique."""
    # Règle : une session n'est jamais prolongée au-delà de ce que les logs
    # prouvent. Avant, une déconnexion manquante (plantage, kill, logs
    # supprimés) était refermée sur la date du fichier de log ou sur un
    # événement suivant, parfois des jours plus tard : c'étaient les heures
    # fantômes. Désormais :
    #   - arrêt propre (« Stopping server ») : fin = l'arrêt ;
    #   - redémarrage sans arrêt (plantage) : fin = dernier signe de vie du
    #     monde pendant ce même lancement ;
    #   - aucun repère de lancement (vieux logs Forge importés sans ces
    #     lignes, logs effacés) : fin inconnue, la session compte 0 min.
    opened = {}
    run_seen = {}                     # monde -> dernier événement du lancement en cours
    out = []

    def close(sess, end, estimated):
        sess["end"] = max(sess["start"], int(end))
        sess["estimated"] = estimated
        out.append(sess)

    def last_alive(sess):
        t = run_seen.get(sess["world"])
        return t if t is not None and t >= sess["start"] else sess["start"]

    for ev in events:
        w = ev.get("w")
        t = int(ev.get("t") or 0)
        kind = ev.get("e")
        if kind in ("stop", "start"):
            for key in [k for k in opened if k[0] == w]:
                sess = opened.pop(key)
                if kind == "stop":
                    close(sess, t, False)
                else:
                    close(sess, last_alive(sess), True)
            run_seen[w] = t if kind == "start" else None
            continue
        key = (w, str(ev.get("p", "")).lower())
        if kind == "join":
            prev = opened.pop(key, None)
            if prev:                  # deux connexions sans départ entre les deux
                close(prev, prev["start"], True)
            opened[key] = {"world": w, "player": ev.get("p"),
                           "start": t, "end": None, "estimated": False}
        else:
            sess = opened.pop(key, None)
            if sess:
                close(sess, t, False)
        if w in run_seen and run_seen[w] is not None:
            run_seen[w] = t

    for sess in opened.values():
        st = status.get(sess["world"]) or {}
        names = st.get("players")
        if st.get("running") and (names is None or
                                  sess["player"].lower() in {str(n).lower() for n in names}):
            sess["end"] = None        # encore en ligne (confirmé par « list »)
            out.append(sess)
        else:
            close(sess, last_alive(sess), True)
    out.sort(key=lambda s: s["start"])
    return out


def presence(days=7, world=""):
    days = max(1, min(90, int(days or 7)))
    presence_index()
    data = eng.read_json(PRESENCE_DB, {"events": []})
    now = int(time.time())
    start = now - days * 86400
    status = _worlds_state()
    all_events = sorted((e for e in data.get("events") or [] if e.get("t")),
                        key=lambda e: e["t"])
    # mondes qui ont au moins une connexion en base (pour le filtre)
    with_data = {}
    for e in all_events:
        if e.get("e") == "join":
            with_data[e.get("w")] = max(with_data.get(e.get("w"), 0), e["t"])
    world = world if world in with_data else ""
    events = [e for e in all_events if not world or e.get("w") == world]
    sessions = _sessions(events, status, now)
    # minutes jouées par jour de la semaine (0 = lundi) et par heure
    heat = [[0.0] * 24 for _ in range(7)]

    online = []
    players = {}
    daymap = {}
    for i in range(days):
        key = time.strftime("%Y-%m-%d", time.localtime(now - i * 86400))
        daymap[key] = {"day": key, "minutes": 0, "joins": 0}

    for sess in sessions:
        end = sess["end"] if sess["end"] is not None else now
        if end < start:
            continue
        low = max(sess["start"], start)
        high = min(end, now)
        seconds = max(0, high - low)
        rec = players.setdefault(sess["player"], {
            "player": sess["player"], "seconds": 0, "sessions": 0,
            "last": 0, "online": False})
        rec["seconds"] += seconds
        rec["sessions"] += 1
        rec["last"] = max(rec["last"], sess["start"])
        if sess["end"] is None:
            rec["online"] = True
        # carte jour x heure
        c = low
        while c < high:
            lt = time.localtime(c)
            nxt = c - (lt.tm_min * 60 + lt.tm_sec) + 3600
            heat[lt.tm_wday][lt.tm_hour] += (min(high, nxt) - c) / 60.0
            c = min(high, nxt)
        # découpage par jour pour le graphique
        cursor = low
        while cursor < high:
            key = time.strftime("%Y-%m-%d", time.localtime(cursor))
            nxt = int(time.mktime(time.strptime(key, "%Y-%m-%d"))) + 86400
            slot = daymap.get(key)
            if slot:
                slot["minutes"] += (min(high, nxt) - cursor) / 60.0
            cursor = min(high, nxt)
            if cursor < nxt:
                break

    for ev in events:
        if ev.get("e") == "join" and ev["t"] >= start:
            key = time.strftime("%Y-%m-%d", time.localtime(ev["t"]))
            if key in daymap:
                daymap[key]["joins"] += 1

    for sess in sessions:
        if sess["end"] is None:
            st = status.get(sess["world"]) or {}
            online.append({
                "player": sess["player"],
                "world": st.get("name", sess["world"]),
                "since": sess["start"],
                "seconds": max(0, now - sess["start"]),
            })

    recent = []
    for sess in sorted(sessions, key=lambda s: s["start"], reverse=True)[:120]:
        if (sess["end"] or now) < start:
            continue
        recent.append({
            "player": sess["player"],
            "world": (status.get(sess["world"]) or {}).get("name", sess["world"]),
            "start": sess["start"],
            "end": sess["end"],
            "seconds": max(0, (sess["end"] if sess["end"] is not None else now) - sess["start"]),
            "online": sess["end"] is None,
            "estimated": bool(sess.get("estimated")),
        })

    ordered = sorted(players.values(),
                     key=lambda p: (-p["seconds"], p["player"].lower()))
    for rec in ordered:
        rec["minutes"] = round(rec["seconds"] / 60.0, 1)

    return {
        "generated": now,
        "window_days": days,
        "online": online,
        "players": ordered,
        "sessions": recent,
        "days": [daymap[k] for k in sorted(daymap)],
        "worlds": {wid: st["name"] for wid, st in status.items()},
        "world": world,
        "world_choices": [{"id": wid, "name": (status.get(wid) or {}).get("name", wid), "last": t}
                          for wid, t in sorted(with_data.items(), key=lambda x: -x[1])],
        "heat": [[round(v, 1) for v in row] for row in heat],
        "tracked": sum(1 for e in events if e.get("e") in ("join", "leave")),
        "last_activity": max((e["t"] for e in events if e.get("e") in ("join", "leave")), default=0),
    }


# --------------------------------------------------------------------------- #
# audit des actions
# --------------------------------------------------------------------------- #
def audit(user, action, world="", detail=""):
    line = {
        "t": int(time.time()),
        "u": str(user or "?")[:40],
        "a": str(action or "?")[:40],
        "w": str(world or "")[:40],
        "d": " ".join(str(detail or "").split())[:300],
    }
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with open(AUDIT_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        os.chmod(AUDIT_FILE, 0o600)
    except OSError:
        pass


def audit_list(limit=200, days=7):
    limit = max(1, min(1000, int(limit or 200)))
    days = max(1, min(90, int(days or 7)))
    start = time.time() - days * 86400
    if not AUDIT_FILE.exists():
        return {"entries": [], "total": 0}
    try:
        raw = AUDIT_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"entries": [], "total": 0}
    out = []
    for line in reversed(raw):
        if len(out) >= limit:
            break
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if item.get("t", 0) < start:
            continue
        out.append(item)
    return {"entries": out, "total": len(raw), "window_days": days}


# --------------------------------------------------------------------------- #
# journal de l'application
# --------------------------------------------------------------------------- #
LEVELS = {
    "all": (),
    "warn": ("warn", " 401 ", " 403 ", " 409 ", " 429 ", " 500 ", " 502 ",
             "ERREUR", "Traceback", "Exception", "Error"),
    "error": (" 500 ", " 502 ", " 503 ", "ERREUR", "Traceback", "Exception", "Error"),
}


def app_logs(lines=300, query="", level="all"):
    """Journal de MC Admin (ce que l'application écrit à l'écran)."""
    total = max(50, min(2000, int(lines or 300)))
    raw = applog.tail(total)
    q = (query or "").strip().lower()
    keys = LEVELS.get(level, ())
    out = [line for line in raw
           if (not q or q in line.lower())
           and (not keys or any(k.lower() in line.lower() for k in keys))]
    return {"lines": out, "total": len(raw), "shown": len(out),
            "level": level, "query": query}
