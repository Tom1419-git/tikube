"""Veille et crashs.

- Réveil : quand aucun monde ne tourne, un petit serveur répond sur le port du jeu. Un joueur de la
  liste blanche (ou opérateur) qui essaie d'entrer relance le monde mis en veille.
- Crash : un monde qui disparaît sans arrêt demandé est relancé une fois ; au deuxième crash en
  30 minutes il reste arrêté.

Un monde arrêté volontairement n'est ni relancé ni réveillable, sauf si on l'a mis en veille.
"""
import json
import re
import socket
import struct
import threading
import time

import insights as ins
import config
import mcengine as eng
import taskqueue as tq

GUARD_FILE = eng.STATE / "guard.json"
CRASH_WINDOW = 30 * 60
CRASH_MAX = 2
MAX_CLIENTS = 40

_lock = threading.RLock()
_data = {"expected": {}, "crashes": {}, "asleep": None}
_sock = None
_launching = False
_clients = threading.BoundedSemaphore(MAX_CLIENTS)


def _save():
    eng.write_json(GUARD_FILE, _data)


def _load():
    data = eng.read_json(GUARD_FILE, {})
    for key in _data:
        if key in data:
            _data[key] = data[key]


def info():
    with _lock:
        return {"asleep": _data["asleep"], "listening": _sock is not None}


# --------------------------------------------------------------------------- #
# suivi des arrêts voulus
# --------------------------------------------------------------------------- #
def on_starting(w):
    """Juste avant le lancement : libère le port du jeu."""
    global _launching
    with _lock:
        _launching = True
        _close()
        _data["asleep"] = None
        _save()


def on_started(w, pid):
    with _lock:
        _data["expected"][w["id"]] = {"t": eng.proc_start_time(pid) or time.time(), "pid": pid}
        _save()


def on_stopping(w):
    with _lock:
        _data["expected"].pop(w["id"], None)
        _save()


def sleep(wid):
    """Autorise les joueurs connus à réveiller ce monde (un seul à la fois)."""
    with _lock:
        _data["asleep"] = {"world": wid, "since": int(time.time())}
        _save()


def unsleep(wid=None):
    with _lock:
        cur = _data["asleep"]
        if cur and (wid is None or cur["world"] == wid):
            _data["asleep"] = None
            _save()


# --------------------------------------------------------------------------- #
# crashs
# --------------------------------------------------------------------------- #
def boot_time():
    try:
        with open("/proc/stat") as fh:
            return next(int(line.split()[1]) for line in fh if line.startswith("btime "))
    except Exception:
        return 0


def crash_report(w, since):
    """(description, erreur, mods suspects) du dernier rapport écrit depuis `since`, ou None."""
    try:
        files = [p for p in (eng.wdir(w) / "crash-reports").glob("crash-*.txt") if p.stat().st_mtime >= since]
        if not files:
            return None
        text = max(files, key=lambda p: p.stat().st_mtime).read_text(errors="replace")[:60000]
    except OSError:
        return None
    desc = re.search(r"^Description: (.+)$", text, re.M)
    error = re.search(r"^Description: .+\n\s*\n(.+)$", text, re.M)
    mods = re.search(r"^\s*Suspected Mods?: *(.+)$", text, re.M)
    return (desc.group(1).strip() if desc else "", error.group(1).strip()[:200] if error else "",
            mods.group(1).strip()[:120] if mods else "")


def why_gone(w, exp):
    """('reboot'|'stopped'|'crash', explication)."""
    if boot_time() > exp["t"]:
        return "reboot", "redémarrage de la machine"
    report = crash_report(w, exp["t"])
    if report:
        desc, error, mods = report
        text = " : ".join(x for x in (desc, error) if x) or "rapport de crash sans détail"
        return "crash", text + (" (mods suspects : %s)" % mods if mods and mods.upper() != "NONE" else "")
    log = eng.log_tail(w, 400)
    if "OutOfMemoryError" in log:
        return "crash", "mémoire du jeu saturée (OutOfMemoryError)"
    if "Encountered an unexpected exception" in log:
        return "crash", "erreur interne du serveur"
    if re.search(r"\]: Stopping (the )?server", log):
        return "stopped", ""
    return "crash", "processus disparu sans rapport de crash (souvent : plus assez de mémoire)"


def check(now=None):
    """Adopte les mondes en ligne et traite ceux qui ont disparu."""
    global _launching
    now = now or time.time()
    if tq.running_task():
        return
    alive = {w["id"]: (w, pid) for w, pid in eng.running_worlds()}
    with _lock:
        if tq.running_task():       # une tâche vient de démarrer : on repassera
            return
        _launching = False
        for wid, (w, pid) in alive.items():
            if (_data["expected"].get(wid) or {}).get("pid") != pid:
                on_started(w, pid)
        if alive:
            unsleep()
        gone = [(wid, exp) for wid, exp in _data["expected"].items() if wid not in alive]
        for wid, _ in gone:
            _data["expected"].pop(wid)
        if gone:
            _save()
    for wid, exp in gone:
        try:
            w = eng.world(wid)
        except eng.JobError:
            continue
        if eng.wdir(w).exists():
            _handle_gone(w, exp, now)


def _handle_gone(w, exp, now):
    wid, name = w["id"], w.get("name", w["id"])
    kind, why = why_gone(w, exp)
    if kind == "stopped":
        ins.audit("jeu", "arret_console", wid, "arrêt demandé depuis le jeu")
        return
    if kind == "reboot":
        sleep(wid)
        tq.notify("useful", "Minecraft : %s s'est arrêté avec le redémarrage de la machine. "
                            "Il repartira dès qu'un joueur se connecte." % name)
        return
    with _lock:
        times = [t for t in _data["crashes"].get(wid, []) if now - t < CRASH_WINDOW] + [now]
        _data["crashes"][wid] = times
        _save()
    ins.audit("automatique", "crash", wid, why)
    if not tq.settings()["crash_restart"]:
        end = "Relance automatique désactivée."
    elif len(times) >= CRASH_MAX:
        end = "Deuxième crash en moins de 30 min : il reste arrêté."
    elif eng.running_worlds() or tq.snapshot()["running"] or any(
            t["status"] == "queued" and t["at"] <= now for t in tq.snapshot()["tasks"]):
        end = "Pas de relance : un autre monde tourne ou une opération est déjà prévue."
    elif eng.free_bytes(eng.wdir(w)) < 2 * 1024 ** 3:
        end = "Disque presque plein : il reste arrêté."
    else:
        tq.add([tq.make("start", wid, "Relance de %s après un crash" % name, {"warn": 0}, "automatique")])
        end = "Relance en cours."
    tq.notify("urgent", "Minecraft : %s a planté. Cause probable : %s. %s" % (name, why, end))


# --------------------------------------------------------------------------- #
# protocole Minecraft, réduit au strict nécessaire
# --------------------------------------------------------------------------- #
def _varint(n):
    out = b""
    n &= 0xFFFFFFFF
    while True:
        b = n & 0x7F
        n >>= 7
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


def _take_varint(read):
    value = 0
    for i in range(5):
        b = read(1)[0]
        value |= (b & 0x7F) << (7 * i)
        if not b & 0x80:
            return value
    raise ValueError("varint trop long")


class _Buf:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def read(self, n):
        chunk = self.data[self.pos:self.pos + n]
        if len(chunk) != n:
            raise ValueError("paquet tronqué")
        self.pos += n
        return chunk

    def varint(self):
        return _take_varint(self.read)

    def string(self, limit):
        n = self.varint()
        if n > limit * 4:
            raise ValueError("texte trop long")
        return self.read(n).decode("utf-8", "replace")[:limit]


def _read_packet(sock, limit=2048):
    def read(n):
        data = b""
        while len(data) < n:
            part = sock.recv(n - len(data))
            if not part:
                raise ValueError("connexion fermée")
            data += part
        return data
    n = _take_varint(read)
    if not 0 < n <= limit:
        raise ValueError("taille de paquet invalide")
    buf = _Buf(read(n))
    return buf.varint(), buf


def _packet(pid, payload):
    body = _varint(pid) + payload
    return _varint(len(body)) + body


def _text(value):
    data = json.dumps(value, ensure_ascii=False).encode()
    return _varint(len(data)) + data


def _asleep_world():
    cur = _data["asleep"]
    if not cur or not tq.settings()["wake"]:
        return None
    try:
        w = eng.world(cur["world"])
    except eng.JobError:
        return None
    return w if eng.wdir(w).exists() and not eng.is_incomplete(w["id"]) else None


def _motd():
    task = tq.running_task()
    if task:
        return "§6Opération en cours§r\n%s" % task["title"]
    w = _asleep_world()
    if w:
        return "§a%s est en veille§r\nConnecte-toi pour le lancer" % w.get("name", w["id"])
    return "§cServeur arrêté§r\nÀ lancer depuis %s" % (tq.SITE.split("//")[1] if tq.SITE else config.NAME)


def allowed(w, name):
    """Vrai si le pseudo est dans la liste blanche ou parmi les opérateurs du monde."""
    names = set()
    for f in ("whitelist.json", "ops.json"):
        data = eng.read_json(eng.wdir(w) / f, [])
        names |= {str(x.get("name", "")).lower() for x in data if isinstance(x, dict)}
    banned = {str(x.get("name", "")).lower() for x in eng.read_json(eng.wdir(w) / "banned-players.json", [])
              if isinstance(x, dict)}
    return name.lower() in names - banned - {""}


def wake(name, ip):
    """Réponse affichée au joueur qui essaie d'entrer."""
    if not re.fullmatch(r"[A-Za-z0-9_]{2,16}", name):
        return "Pseudo invalide."
    with _lock:
        w = _asleep_world()
        if not w:
            return _motd().replace("\n", "\n\n")
        label = w.get("name", w["id"])
        if not allowed(w, name):
            return "%s est en veille.\n\nTu n'es pas dans la liste des joueurs : demande à un admin." % label
        res = tq.add([tq.make("start", w["id"], "Démarrage de %s" % label, {"warn": 0}, name + " (connexion)")])
    if not res["duplicate"]:
        ins.audit(name, "reveil", w["id"], "connexion depuis %s" % ip)
        tq.notify("useful", "Minecraft : %s a été réveillé par %s." % (label, name))
    if res["position"] > 0:
        return "§a%s va démarrer§r\n\nIl reste une opération à finir avant. Réessaie dans quelques minutes." % label
    return "§a%s démarre !§r\n\nReviens dans une minute environ." % label


def _serve(sock, ip):
    try:
        sock.settimeout(6)
        pid, buf = _read_packet(sock)
        if pid != 0:
            return
        proto = buf.varint()
        buf.string(255)
        buf.read(2)
        state = buf.varint()
        if state == 1:
            for _ in range(2):
                pid, buf = _read_packet(sock)
                if pid == 0:
                    sock.sendall(_packet(0, _text({
                        "version": {"name": "en veille", "protocol": proto},
                        "players": {"max": 0, "online": 0},
                        "description": {"text": _motd()}})))
                elif pid == 1:
                    sock.sendall(_packet(1, buf.read(8)))
        elif state in (2, 3):
            pid, buf = _read_packet(sock)
            if pid == 0:
                sock.sendall(_packet(0, _text({"text": wake(buf.string(16), ip)})))
                sock.shutdown(socket.SHUT_WR)
                sock.recv(1)
    except (OSError, ValueError, IndexError, struct.error):
        pass
    finally:
        try:
            sock.close()
        finally:
            _clients.release()


def _accept_loop(srv):
    while True:
        try:
            sock, addr = srv.accept()
        except OSError:
            return
        if not _clients.acquire(blocking=False):
            sock.close()
            continue
        threading.Thread(target=_serve, args=(sock, addr[0].replace("::ffff:", "")), daemon=True).start()


def _close():
    global _sock
    if _sock:
        srv, _sock = _sock, None
        try:
            srv.shutdown(socket.SHUT_RDWR)      # débloque accept() immédiatement
        except OSError:
            pass
        srv.close()


def _open():
    global _sock
    srv = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    try:
        srv.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("::", eng.PUBLIC_PORT))
        srv.listen(64)
    except OSError:
        srv.close()         # port tenu par un serveur lancé à la main : on n'insiste pas
        return
    _sock = srv
    threading.Thread(target=_accept_loop, args=(srv,), name="veille", daemon=True).start()


def supervise():
    """Ouvre ou ferme le port de veille selon ce qui tourne."""
    with _lock:
        want = tq.settings()["wake"] and not _launching and not eng.running_worlds()
        if want and not _sock:
            _open()
        elif not want and _sock:
            _close()


def _loop():
    n = 0
    while True:
        try:
            if n % 4 == 0:
                check()
            supervise()
        except Exception as exc:  # noqa: BLE001
            print("veille : %s" % exc, flush=True)
        n += 1
        time.sleep(2.5)


def start():
    with _lock:
        _load()
    eng.HOOKS.update(starting=on_starting, started=on_started, stopping=on_stopping)
    threading.Thread(target=_loop, name="guard", daemon=True).start()
