"""Liste blanche, opérateurs et bannissements d'un monde.

Monde en ligne : commandes du jeu (RCON). Monde arrêté : fichiers JSON du serveur, réécrits proprement.
"""
import json
import re
import threading
import time
import urllib.error
import urllib.request
import uuid

import config
import mcengine as eng
import taskqueue as tq

PROFILE_URL = "https://api.mojang.com/users/profiles/minecraft/"
OPS = {
    "whitelist_add": "whitelist add %s", "whitelist_remove": "whitelist remove %s",
    "op": "op %s", "deop": "deop %s", "ban": "ban %s", "pardon": "pardon %s", "kick": "kick %s",
}
_lock = threading.Lock()


def _read(w, name):
    data = eng.read_json(eng.wdir(w) / name, [])
    return [x for x in data if isinstance(x, dict) and x.get("name")] if isinstance(data, list) else []


def _props(w):
    try:
        text = (eng.wdir(w) / "server.properties").read_text(errors="replace")
    except OSError:
        return {}
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#"))


def listing(w):
    props = _props(w)
    rows = {}
    for key, f in (("white", "whitelist.json"), ("op", "ops.json"), ("banned", "banned-players.json")):
        for x in _read(w, f):
            row = rows.setdefault(x["name"].lower(), {"name": x["name"], "white": False, "op": False, "banned": False})
            row[key] = True
            if key == "banned":
                row["reason"] = str(x.get("reason") or "")[:200]
    running = bool(eng.find_java(eng.wdir(w)))
    online = [p.strip() for p in (eng.players_cached(w) or [])] if running else []
    for name in online:
        rows.setdefault(name.lower(), {"name": name, "white": False, "op": False, "banned": False})["online"] = True
    return {"world": w["id"], "exists": eng.wdir(w).exists(), "running": running,
            "whitelist_on": props.get("white-list", "false").strip() == "true",
            "online_mode": props.get("online-mode", "true").strip() == "true",
            "players": sorted(rows.values(), key=lambda r: (r["banned"], r["name"].lower()))}


def profile(name):
    """Identité officielle : le jeu reconnaît un joueur à son UUID, pas à son pseudo."""
    try:
        with urllib.request.urlopen(urllib.request.Request(
                PROFILE_URL + name, headers={"User-Agent": config.UA}), timeout=10) as r:
            data = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as exc:
        if exc.code in (204, 404):
            raise eng.JobError("Aucun compte Minecraft ne s'appelle « %s »." % name)
        raise eng.JobError("Le service Mojang refuse la recherche (%s), réessaie dans un moment." % exc.code)
    except OSError:
        raise eng.JobError("Service Mojang injoignable, réessaie dans un moment.")
    if not data.get("id"):
        raise eng.JobError("Aucun compte Minecraft ne s'appelle « %s »." % name)
    return str(uuid.UUID(data["id"])), data["name"]


def _edit(w, filename, name, entry=None):
    items = [x for x in _read(w, filename) if x["name"].lower() != name.lower()]
    if entry:
        items.append(entry)
    eng.write_json(eng.wdir(w) / filename, items)


def _offline(w, op, name, reason):
    if op == "kick":
        raise eng.JobError("ce monde ne tourne pas")
    if op == "whitelist_remove":
        return _edit(w, "whitelist.json", name)
    if op == "deop":
        return _edit(w, "ops.json", name)
    if op == "pardon":
        return _edit(w, "banned-players.json", name)
    uid, real = profile(name)
    if op == "whitelist_add":
        _edit(w, "whitelist.json", real, {"uuid": uid, "name": real})
    elif op == "op":
        level = _props(w).get("op-permission-level", "4").strip()
        _edit(w, "ops.json", real, {"uuid": uid, "name": real, "level": int(level) if level.isdigit() else 4,
                                    "bypassesPlayerLimit": False})
    elif op == "ban":
        _edit(w, "banned-players.json", real, {
            "uuid": uid, "name": real, "created": time.strftime("%Y-%m-%d %H:%M:%S %z"), "source": config.NAME,
            "expires": "forever", "reason": reason or "Banned by an operator."})


def _set_whitelist(w, on, running):
    if running:
        return eng.rcon_command(w, "whitelist " + ("on" if on else "off"))
    p = eng.wdir(w) / "server.properties"
    lines = [x for x in p.read_text(errors="replace").splitlines() if not x.startswith("white-list=")]
    p.write_text("\n".join(lines + ["white-list=" + ("true" if on else "false")]) + "\n")
    return ""


def act(w, op, name="", reason=""):
    if not eng.wdir(w).exists():
        raise eng.JobError("Ce monde n'est pas chargé sur le serveur.")
    eng.refuse_incomplete(w)
    reason = " ".join(str(reason or "").split())[:120]
    with _lock:
        running = bool(eng.find_java(eng.wdir(w)))
        task = tq.running_task()
        if not running and task and task["world"] == w["id"]:
            raise eng.JobError("Une opération est en cours sur ce monde, réessaie quand elle sera finie.")
        if op in ("whitelist_on", "whitelist_off"):
            try:
                out = _set_whitelist(w, op == "whitelist_on", running)
            except eng.RconError as exc:
                raise eng.JobError("Le serveur ne répond pas : %s" % exc)
            return {"output": out or ""}
        if op not in OPS:
            raise eng.JobError("opération inconnue")
        name = str(name or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_]{2,16}", name):
            raise eng.JobError("Pseudo invalide : 2 à 16 lettres, chiffres ou _.")
        if not running:
            _offline(w, op, name, reason)
            return {"output": ""}
        cmd = OPS[op] % name + (" " + reason if reason and op in ("ban", "kick") else "")
        try:
            out = eng.rcon_command(w, cmd, timeout=12)
        except eng.RconError as exc:
            raise eng.JobError("Le serveur ne répond pas : %s" % exc)
        if re.search(r"does not exist|No player was found|Unknown or incomplete", out or "", re.I):
            raise eng.JobError("Le jeu a refusé : %s" % out.strip()[:200])
        return {"output": (out or "").strip()[:300]}
