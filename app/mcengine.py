"""Moteur de gestion des mondes Minecraft.

Sauvegardes et restaurations passent en flux, sans fichier intermédiaire.
Sauvegarde  : tar -> zstd -> rclone rcat (dossier local par défaut, ou n'importe quelle destination rclone)
Restauration: rclone cat -> zstd -dc -> tar -x
"""
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

import config

STATE = config.STATE
LOGS_DIR = config.LOGS
RUN_DIR = STATE / "run"                       # entrée standard des serveurs (tubes nommés)
WORLDS_FILE = STATE / "worlds.json"
SECRETS_FILE = STATE / "worlds-secrets.json"
BACKUPS_DB = STATE / "backups.json"
EULA_FILE = STATE / "eula.json"
EULA_URL = "https://aka.ms/MinecraftEULA"

REMOTE = config.REMOTE
JAVA_ROOT = config.JAVA
PUBLIC_PORT = config.GAME_PORT
RCON_PORT = config.RCON_PORT
ADDRESS = config.ADDRESS
BACKUP_STATE = STATE / "backup-state.json"   # empreinte du monde lors de la dernière archive à froid
INCOMPLETE = STATE / "incomplete.json"        # restaurations qui ne sont pas allées au bout

# prévient guard.py des lancements et arrêts voulus (sans effet en ligne de commande)
HOOKS = {"starting": lambda w: None, "started": lambda w, pid: None, "stopping": lambda w: None,
         "reused": lambda name: None, "timed": set}      # posés par lifecycle.py


class JobError(Exception):
    pass


class JobCancelled(Exception):
    pass


# --------------------------------------------------------------------------- #
# utilitaires
# --------------------------------------------------------------------------- #
def read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def write_json(path, data):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    os.replace(tmp, p)


def human(n):
    n = float(n or 0)
    for unit in ("o", "Ko", "Mo", "Go", "To"):
        if n < 1024 or unit == "To":
            return ("%.0f %s" % (n, unit)) if unit == "o" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "%.1f To" % n


def free_bytes(path=config.DATA):
    st = os.statvfs(str(path))
    return st.f_bavail * st.f_frsize


def du_bytes(path):
    try:
        out = subprocess.run(["du", "-sb", str(path)], capture_output=True, text=True, timeout=900)
        return int(out.stdout.split()[0])
    except Exception:
        return 0


_size_cache = {}
_size_pending = set()
_size_lock = threading.Lock()


def dir_size(path, ttl=30):
    """Taille du dossier sans jamais bloquer une requete HTTP.

    Un `du` sur un monde de 45 Go prend plusieurs secondes : la valeur en cache
    est renvoyee immediatement et rafraichie en arriere-plan des qu'elle est
    perimee.
    """
    p = str(path)
    now = time.time()
    with _size_lock:
        hit = _size_cache.get(p)
        if hit and now - hit[1] < ttl:
            return hit[0]
        if p in _size_pending:
            return hit[0] if hit else 0
        _size_pending.add(p)

    def refresh():
        try:
            size = du_bytes(p) if Path(p).exists() else 0
            with _size_lock:
                _size_cache[p] = (size, time.time())
        finally:
            with _size_lock:
                _size_pending.discard(p)

    if hit is None:
        threading.Thread(target=refresh, daemon=True).start()  # premiere mesure en fond
        return 0
    threading.Thread(target=refresh, daemon=True).start()
    return hit[0]


def prewarm_sizes():
    """Mesure les tailles au demarrage : l'interface affiche tout de suite juste."""
    for w in worlds():
        d = wdir(w)
        if d.exists():
            dir_size(d, ttl=0)


# --------------------------------------------------------------------------- #
# jobs
# --------------------------------------------------------------------------- #
class Job:
    def __init__(self, action, world_id, title):
        self.id = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)
        self.action = action
        self.world = world_id
        self.title = title
        self.status = "running"
        self.phase = "Initialisation"
        self.detail = ""
        self.done = 0
        self.total = 0
        self.started = time.time()
        self.ended = None
        self.error = None
        self.log = deque(maxlen=600)
        self.procs = []
        self.cancelled = False
        self.warn = 0        # préavis en jeu avant un arrêt, en minutes
        self.result = {}     # note / unchanged / skip_chain, lus par la file
        self._rate = 0.0
        self._sample = None
        self._lock = threading.Lock()

    # -- journal ---------------------------------------------------------- #
    def add(self, text):
        line = time.strftime("%H:%M:%S") + "  " + str(text)
        self.log.append(line)

    def phase_set(self, phase, detail=""):
        self.phase = phase
        self.detail = detail

    # -- progression ------------------------------------------------------ #
    def progress(self, done, total=None, detail=None):
        now = time.time()
        with self._lock:
            if total is not None:
                self.total = total
            if detail is not None:
                self.detail = detail
            self.done = done
            if self._sample:
                dt = now - self._sample[0]
                dd = done - self._sample[1]
                if dt >= 0.9:
                    inst = dd / dt
                    if inst >= 0:
                        self._rate = inst if self._rate == 0 else (0.65 * self._rate + 0.35 * inst)
                    self._sample = (now, done)
            else:
                self._sample = (now, done)
        if self.cancelled:
            raise JobCancelled()

    def snapshot(self):
        rate = self._rate
        eta = None
        if self.total and rate > 0:
            eta = max(0, (self.total - self.done) / rate)
        return {
            "id": self.id,
            "action": self.action,
            "world": self.world,
            "title": self.title,
            "status": self.status,
            "phase": self.phase,
            "detail": self.detail,
            "done": int(self.done),
            "total": int(self.total or 0),
            "rate": round(rate, 1),
            "eta": int(eta) if eta is not None else None,
            "started": int(self.started),
            "ended": int(self.ended) if self.ended else None,
            "error": self.error,
            "log": list(self.log)[-200:],
        }

    def finish(self, status, error=None):
        self.status = status
        self.error = error
        self.ended = time.time()
        self._rate = 0
        if status == "done":
            self.phase = "Terminé"
        elif status == "cancelled":
            self.phase = "Annulé"
        else:
            self.phase = "Échec"

    def cancel(self):
        self.cancelled = True
        self.add("Annulation demandée")
        for p in list(self.procs):
            try:
                p.terminate()
            except Exception:
                pass


JOBS = {}
JOBS_ORDER = deque(maxlen=20)
ACTIVE = None
JOB_LOCK = threading.RLock()


def active_job():
    with JOB_LOCK:
        if not ACTIVE:
            return None
        j = JOBS.get(ACTIVE)
        return j if j and j.status == "running" else None


def register_job(job):
    global ACTIVE
    with JOB_LOCK:
        JOBS[job.id] = job
        JOBS_ORDER.append(job.id)
        for old in [k for k in JOBS if k not in JOBS_ORDER]:
            JOBS.pop(old, None)
        ACTIVE = job.id


def run_job(job, fn):
    """Exécute une tâche dans le fil de la file d'attente (voir taskqueue.py)."""
    try:
        fn(job)
        job.finish("done")
    except JobCancelled:
        job.finish("cancelled")
    except Exception as exc:  # noqa: BLE001
        if job.cancelled:     # un processus coupé par l'annulation n'est pas une panne
            job.finish("cancelled")
        else:
            job.add("ERREUR: %s" % exc)
            job.finish("error", str(exc))
    finally:
        for p in list(job.procs):
            if p.poll() is None:
                try:
                    p.kill()
                except Exception:
                    pass
        job.add("Fin du job (%s)" % job.status)
    return job


# --------------------------------------------------------------------------- #
# mondes
# --------------------------------------------------------------------------- #
def worlds():
    return read_json(WORLDS_FILE, {"worlds": []}).get("worlds", [])


def world(wid):
    for w in worlds():
        if w.get("id") == wid:
            return w
    raise JobError("Monde inconnu : %s" % wid)


def save_worlds(items):
    write_json(WORLDS_FILE, {"worlds": items})


def wdir(w):
    return Path(w["dir"])


def ensure_dirs():
    for p in (STATE, LOGS_DIR, RUN_DIR, config.WORLDS, JAVA_ROOT, Path(config.RCLONE_CONFIG).parent):
        p.mkdir(parents=True, exist_ok=True)
    os.environ["RCLONE_CONFIG"] = config.RCLONE_CONFIG
    if config.REMOTE_IS_LOCAL:
        Path(REMOTE).mkdir(parents=True, exist_ok=True)


# --------------------------------------------------------------------------- #
# licence de Minecraft
# --------------------------------------------------------------------------- #
def eula():
    """{'by', 'at'} si quelqu'un a accepté la licence de Minecraft, sinon None."""
    data = read_json(EULA_FILE, None)
    return data if isinstance(data, dict) and data.get("at") else None


def accept_eula(user):
    write_json(EULA_FILE, {"by": str(user), "at": int(time.time()), "url": EULA_URL})


def require_eula():
    if not eula():
        raise JobError("La licence de Minecraft (CLUF) n'a pas encore été acceptée. Le propriétaire peut la lire et "
                       "l'accepter dans « Réglages ».")


def safety_save_on():
    """Au demarrage : si une sauvegarde a ete interrompue, le monde est reste en save-off."""
    for w in worlds():
        if find_java(wdir(w)):
            try:
                rcon_command(w, "save-on", timeout=5)
            except Exception:
                pass


def clean_partials():
    """Au démarrage : restes d'une sauvegarde locale coupée. Rien d'autre n'écrit de fichier .tar.zst.partial."""
    if config.REMOTE_IS_LOCAL:
        for f in Path(REMOTE).glob("*.tar.zst.partial"):
            if time.time() - f.stat().st_mtime > 3600:      # plus récent : peut-être une sauvegarde en ligne de commande
                f.unlink(missing_ok=True)


def trim_console_logs(limit=50 * 1024 ** 2):
    """La sortie d'un serveur qui tourne des semaines ne doit pas remplir le disque (le jeu a son propre journal)."""
    for f in LOGS_DIR.glob("*.console.log"):
        if f.stat().st_size > limit:
            os.truncate(f, 0)       # ouvert en ajout par le serveur : il continue au début


def secret_for(wid):
    data = read_json(SECRETS_FILE, {})
    item = data.get(wid) or {}
    if not item.get("rcon"):
        item["rcon"] = secrets.token_urlsafe(18)
        data[wid] = item
        write_json(SECRETS_FILE, data)
        os.chmod(SECRETS_FILE, 0o600)
    return item


# --------------------------------------------------------------------------- #
# processus Minecraft
# --------------------------------------------------------------------------- #
def find_java(dirpath):
    target = os.path.realpath(str(dirpath))
    found = None
    try:
        pids = os.listdir("/proc")
    except OSError:
        return None
    for pid in pids:
        if not pid.isdigit():
            continue
        try:
            if os.readlink("/proc/%s/cwd" % pid) != target:
                continue
            comm = Path("/proc/%s/comm" % pid).read_text().strip()
        except OSError:
            continue
        if comm == "java":
            found = int(pid)
    return found


def proc_start_time(pid):
    try:
        stat = Path("/proc/%d/stat" % pid).read_text().split()
        start_ticks = int(stat[21])
        btime = 0
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                btime = int(line.split()[1])
                break
        return btime + start_ticks / os.sysconf("SC_CLK_TCK")
    except Exception:
        return None


def leftovers(dirpath):
    """Processus restés dans le dossier d'un monde après le jeu : un script de lancement qui attend une touche."""
    target, found = os.path.realpath(str(dirpath)), []
    for pid in os.listdir("/proc"):
        if pid.isdigit() and int(pid) != os.getpid():
            try:
                if os.readlink("/proc/%s/cwd" % pid) == target:
                    found.append(int(pid))
            except OSError:
                continue
    return found


def clear_leftovers(w):
    for pid in leftovers(wdir(w)):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def running_worlds():
    res = []
    for w in worlds():
        pid = find_java(wdir(w))
        if pid:
            res.append((w, pid))
    return res


def log_file(w):
    return wdir(w) / "logs" / "latest.log"


def log_tail(w, lines=200):
    p = log_file(w)
    if not p.exists():
        return ""
    try:
        size = p.stat().st_size
        with open(p, "rb") as fh:
            fh.seek(max(0, size - 300000))
            data = fh.read().decode("utf-8", "replace")
        return "\n".join(data.splitlines()[-lines:])
    except Exception:
        return ""


def crash_detail(text, lines=20):
    """Ce qui aide dans la sortie d'un serveur qui n'a pas démarré : les causes, puis la fin sans la pile Java."""
    useful = [x for x in text.splitlines() if x.strip() and not re.match(r"\s+(at |\.\.\. \d+ more)", x)]
    end = useful[-lines:]
    causes = [x for x in useful[:-lines] if re.search(r"Caused by:|^\S*(Exception|Error)\b", x)]
    return "\n".join(x[:600] for x in list(dict.fromkeys(causes))[-8:] + end)


def log_ready(w):
    return "Done (" in log_tail(w, 120)


def log_ready_since(w, since):
    """Pret seulement si latest.log a ete reecrit apres le lancement."""
    p = log_file(w)
    try:
        if not p.exists() or p.stat().st_mtime < since:
            return False
    except OSError:
        return False
    return "Done (" in log_tail(w, 200)


def launch_command(w):
    if w.get("launch"):
        cmd = w["launch"]
        if cmd.startswith("./"):
            target = wdir(w) / cmd[2:].split()[0]
            if target.exists():
                try:
                    os.chmod(target, 0o755)
                except Exception:
                    pass
        return cmd
    d = wdir(w)
    for cand in ("run.sh", "start.sh"):
        if (d / cand).exists():
            try:
                os.chmod(d / cand, 0o755)
            except Exception:
                pass
            return "./" + cand

    if (d / "fabric-server-launch.jar").exists():
        return "java -jar fabric-server-launch.jar nogui"
    if (d / "server.jar").exists():
        return "java -jar server.jar nogui"
    raise JobError("Aucune commande de lancement détectée dans %s (renseigne \"launch\")." % d)


def java_for_mc(mc):
    """Version de Java minimale pour une version de Minecraft (None si inconnue)."""
    m = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?", str(mc or "").strip())
    if not m:
        return None
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    if 26 <= major <= 29:
        return 25
    if major != 1:
        return None
    if minor >= 21 or (minor == 20 and patch >= 5):
        return 21
    if minor >= 18:
        return 17
    if minor == 17:
        return 16
    return 8


def java_required(w):
    """Java a utiliser : le plus grand entre le reglage du monde et le minimum de la version MC."""
    asked = str(w.get("java") or "").strip()
    asked = int(asked) if asked.isdigit() else 0
    mc = w.get("mc_version")
    if not mc:
        mc = ""
        for cand in re.findall(r"\b(\d+\.\d+(?:\.\d+)?)\b", str(w.get("loader") or "")):
            if java_for_mc(cand):
                mc = cand
                break
    needed = java_for_mc(mc) or 0
    return max(asked, needed) or 17


class _JavaHomes(object):
    """Compatibilite : version -> JAVA_HOME. Toute version >= 8 est installable a la demande."""

    @staticmethod
    def _ok(v):
        return str(v).isdigit() and 8 <= int(str(v)) <= 40

    def __contains__(self, v):
        return self._ok(v)

    def __getitem__(self, v):
        if not self._ok(v):
            raise KeyError(v)
        return java_home(v) or str(JAVA_ROOT / str(v))

    def get(self, v, default=None):
        return self[v] if self._ok(v) else default

    def __iter__(self):
        found = set()
        if JAVA_ROOT.is_dir():
            found |= {x.name for x in JAVA_ROOT.iterdir() if x.name.isdigit() and (x / "bin" / "java").exists()}
        return iter(sorted(found, key=int))


JAVA_HOMES = _JavaHomes()


def java_home(version):
    """Dossier du JDK installe pour cette version, ou None."""
    home = JAVA_ROOT / str(version)
    return str(home) if (home / "bin" / "java").exists() else None


def ensure_java(version, job=None):
    """Retourne JAVA_HOME ; télécharge Temurin (Adoptium) dans data/java/<v> s'il manque."""
    home = java_home(version)
    if home:
        return home
    import platform
    import tarfile
    import urllib.request
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "aarch64", "arm64": "aarch64"}.get(
        platform.machine().lower())
    if not arch:
        raise JobError("Architecture non prise en charge pour Java : %s" % platform.machine())
    url = ("https://api.adoptium.net/v3/binary/latest/%s/ga/linux/%s/jdk/hotspot/normal/eclipse"
           % (version, arch))
    if job:
        job.add("Java %s absent : téléchargement de Temurin %s" % (version, version))
        job.phase_set("Installation de Java %s" % version, url)
    JAVA_ROOT.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="java-%s-" % version, dir=str(JAVA_ROOT)))
    try:
        archive = tmp / "jdk.tar.gz"
        req = urllib.request.Request(url, headers={"User-Agent": config.UA})
        with urllib.request.urlopen(req, timeout=60) as r, open(archive, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
        out = tmp / "x"
        out.mkdir()
        with tarfile.open(archive) as t:
            if hasattr(tarfile, "data_filter"):
                t.extractall(out, filter="data")
            else:
                t.extractall(out)
        subs = [x for x in out.iterdir() if (x / "bin" / "java").exists()]
        if not subs:
            raise JobError("Archive Java %s inattendue (pas de bin/java)." % version)
        probe = subprocess.run([str(subs[0] / "bin" / "java"), "-version"],
                               capture_output=True, text=True, timeout=30)
        if probe.returncode != 0:
            raise JobError("Java %s téléchargé mais inutilisable : %s" % (version, probe.stderr[-200:]))
        target = JAVA_ROOT / str(version)
        if target.exists() or target.is_symlink():
            shutil.rmtree(target, ignore_errors=True)
        subs[0].rename(target)
    except JobError:
        raise
    except Exception as e:
        raise JobError("Installation de Java %s impossible : %s" % (version, e))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if job:
        job.add("Java %s installé dans %s" % (version, JAVA_ROOT / str(version)))
    return str(JAVA_ROOT / str(version))


def java_env(w, home=None):
    home = home or java_home(java_required(w)) or "/usr"
    # liste fermée : un mod n'a pas à lire la clé CurseForge ou le secret OIDC dans son environnement
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "TMPDIR") if k in os.environ}
    env["JAVA_HOME"] = home
    env["PATH"] = home + "/bin:" + env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    return env


def patch_properties(w):
    require_eula()
    d = wdir(w)
    d.mkdir(parents=True, exist_ok=True)
    (d / "eula.txt").write_text("eula=true\n")
    props = d / "server.properties"
    lines = props.read_text(errors="replace").splitlines() if props.exists() else []
    want = {
        "enable-rcon": "true",
        "rcon.port": str(w.get("rcon_port", RCON_PORT)),
        "rcon.password": secret_for(w["id"])["rcon"],
        "server-port": str(w.get("port", PUBLIC_PORT)),
        "broadcast-rcon-to-ops": "true",
    }
    seen = set()
    out = []
    for line in lines:
        key = line.split("=", 1)[0]
        if key in want:
            out.append("%s=%s" % (key, want[key]))
            seen.add(key)
        elif line.strip():
            out.append(line)
    for key, value in want.items():
        if key not in seen:
            out.append("%s=%s" % (key, value))
    props.write_text("\n".join(out) + "\n")


# --------------------------------------------------------------------------- #
# RCON
# --------------------------------------------------------------------------- #
class RconError(Exception):
    pass


def _rcon_packet(rid, ptype, body):
    payload = struct.pack("<ii", rid, ptype) + body.encode("utf-8") + b"\x00\x00"
    return struct.pack("<i", len(payload)) + payload


def _rcon_read(sock):
    raw = sock.recv(4)
    if len(raw) < 4:
        raise RconError("réponse RCON vide")
    (length,) = struct.unpack("<i", raw)
    data = b""
    while len(data) < length:
        chunk = sock.recv(length - len(data))
        if not chunk:
            break
        data += chunk
    rid, ptype = struct.unpack("<ii", data[:8])
    return rid, ptype, data[8:-2].decode("utf-8", "replace")


def rcon_command(w, command, timeout=8):
    port = int(w.get("rcon_port", RCON_PORT))
    password = secret_for(w["id"])["rcon"]
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(_rcon_packet(1, 3, password))
            rid, _, _ = _rcon_read(sock)
            if rid == -1:
                raise RconError("mot de passe RCON refusé")
            sock.sendall(_rcon_packet(2, 2, command))
            _, _, body = _rcon_read(sock)
            return body
    except (OSError, struct.error) as exc:
        raise RconError(str(exc))


def players(w):
    try:
        out = rcon_command(w, "list", timeout=4)
    except Exception:
        return None
    if ":" in out:
        tail = out.split(":", 1)[1].strip()
        return [p for p in tail.split(",") if p.strip()] if tail else []
    return []


def player_count(w):
    """Nombre de joueurs, ou None si on ne peut pas l'affirmer (à ne jamais confondre avec 0)."""
    try:
        out = rcon_command(w, "list", timeout=4)
    except Exception:
        return None
    m = re.search(r"There are (\d+)", out) or re.search(r"(\d+)\s*(?:/|of a max)", out)
    return int(m.group(1)) if m else None


def warn_players(w, job):
    """Prévient les joueurs avant un arrêt. Sans joueur, l'arrêt est immédiat."""
    total = int(getattr(job, "warn", 0) or 0) * 60
    if total <= 0 or player_count(w) == 0:
        return

    def say(text):
        try:
            rcon_command(w, "say " + text, timeout=5)
        except RconError:
            pass

    marks = [total] + [m for m in (300, 60, 30, 10) if m < total]
    end = time.time() + total
    last_check = time.time()
    job.add("%s : préavis de %d min aux joueurs" % (w["name"], total // 60))
    while True:
        left = end - time.time()
        if job.cancelled:
            say("Arrêt du serveur annulé.")
            raise JobCancelled()
        if left <= 0:
            return
        if marks and left <= marks[0]:
            m = marks.pop(0)
            say("Le serveur s'arrête dans %s." % ("%d min" % (m // 60) if m >= 60 else "%d s" % m))
        job.phase_set("Préavis aux joueurs", "arrêt de %s dans %d s" % (w["name"], left))
        if time.time() - last_check >= 20:
            last_check = time.time()
            if player_count(w) == 0:
                job.add("Plus personne en ligne : arrêt sans attendre")
                return
        time.sleep(1)


# --------------------------------------------------------------------------- #
# métriques système
# --------------------------------------------------------------------------- #
METRICS_INTERVAL = 5
METRICS_KEEP = 12 * 3600 // METRICS_INTERVAL
METRICS = deque(maxlen=METRICS_KEEP)
_metrics_lock = threading.Lock()
_metrics_prev = {"cpu": None, "proc": {}}
_metrics_started = False


def _cpu_stat():
    try:
        with open("/proc/stat", "rb") as fh:
            parts = fh.readline().split()
        vals = [int(x) for x in parts[1:]]
    except Exception:
        return 0, 0
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return sum(vals), idle


def _meminfo():
    out = {}
    try:
        with open("/proc/meminfo", "rb") as fh:
            for line in fh:
                key, _, rest = line.decode("utf-8", "replace").partition(":")
                if rest:
                    out[key] = int(rest.split()[0]) * 1024
    except Exception:
        pass
    return out


def java_map():
    """cwd réel -> (pid, ticks CPU) de chaque JVM, en un seul balayage de /proc."""
    found = {}
    try:
        pids = os.listdir("/proc")
    except OSError:
        return found
    for pid in pids:
        if not pid.isdigit():
            continue
        try:
            if Path("/proc/%s/comm" % pid).read_text().strip() != "java":
                continue
            cwd = os.readlink("/proc/%s/cwd" % pid)
            stat = Path("/proc/%s/stat" % pid).read_text().split()
            found[cwd] = (int(pid), int(stat[13]) + int(stat[14]))
        except (OSError, IndexError, ValueError):
            continue
    return found


def _rss(pid):
    try:
        for line in Path("/proc/%d/status" % pid).read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 0


def sample_metrics():
    """Un point : CPU hôte, RAM, disque et consommation de la JVM en cours."""
    prev = _metrics_prev
    now = time.time()
    total, idle = _cpu_stat()
    cpu = 0.0
    if prev.get("cpu") and total > prev["cpu"][0]:
        d_total = total - prev["cpu"][0]
        d_idle = idle - prev["cpu"][1]
        cpu = max(0.0, min(100.0, 100.0 * (1 - d_idle / d_total)))
    prev["cpu"] = (total, idle)

    mem = _meminfo()
    mem_total = mem.get("MemTotal", 0)
    mem_used = mem_total - mem.get("MemAvailable", 0)
    disk = shutil.disk_usage(config.DATA)
    jmap = java_map()
    jvm = {"pid": None, "cpu": 0.0, "rss": 0, "world": None}
    for w in worlds():
        found = jmap.get(os.path.realpath(w["dir"]))
        if not found:
            continue
        pid, ticks = found
        before = prev.get("proc", {}).get(pid)
        pct = 0.0
        if before and now > before[0]:
            # % de la machine entiere (pas d'un seul coeur) : une JVM multithread
            # ne doit pas afficher 377 % a cote d'un CPU hote a 30 %.
            cores = os.cpu_count() or 1
            pct = (100.0 * (ticks - before[1])
                   / (os.sysconf("SC_CLK_TCK") * (now - before[0]) * cores))
        jvm = {"pid": pid, "cpu": round(max(0.0, pct), 1), "rss": _rss(pid), "world": w["id"]}
        prev["proc"] = {pid: (now, ticks)}
        break

    item = {
        "t": int(now),
        "cpu": round(cpu, 1),
        "mem": int(mem_used),
        "mem_total": int(mem_total),
        "disk": int(disk.used),
        "disk_total": int(disk.total),
        "jvm_cpu": jvm["cpu"],
        "jvm_rss": int(jvm["rss"]),
        "world": jvm["world"],
    }
    with _metrics_lock:
        METRICS.append(item)
    return item


def metrics_loop():
    while True:
        try:
            sample_metrics()
        except Exception:
            pass
        time.sleep(METRICS_INTERVAL)


def start_metrics():
    global _metrics_started
    if _metrics_started:
        return
    _metrics_started = True
    threading.Thread(target=metrics_loop, name="metrics", daemon=True).start()


def last_metric():
    with _metrics_lock:
        return dict(METRICS[-1]) if METRICS else None


def metrics(window=3600, points=180):
    """Série lissée pour les courbes : au plus `points` points sur la fenêtre."""
    now = time.time()
    with _metrics_lock:
        raw = [m for m in METRICS if m["t"] >= now - window]
    if not raw:
        return {"window": window, "samples": [], "now": int(now)}
    step = max(1, len(raw) // points)
    out = []
    for start in range(0, len(raw), step):
        chunk = raw[start:start + step]
        out.append({
            "t": chunk[-1]["t"],
            "cpu": round(sum(m["cpu"] for m in chunk) / len(chunk), 1),
            "mem": int(sum(m["mem"] for m in chunk) / len(chunk)),
            "disk": chunk[-1]["disk"],
        })
    return {"window": window, "samples": out, "now": int(now),
            "mem_total": raw[-1]["mem_total"], "disk_total": raw[-1]["disk_total"]}


# --------------------------------------------------------------------------- #
# console du monde (jamais un shell)
# --------------------------------------------------------------------------- #
# Connexions RCON locales du panneau : masquées à l'affichage, gardées dans latest.log.
RCON_NOISE = re.compile(r"Thread RCON Client /127\.0\.0\.1 (started|shutting down)")


def console_tail(w, offset=0, limit=200000):
    """Flux incrémental de logs/latest.log (le journal du serveur)."""
    p = log_file(w)
    try:
        size = p.stat().st_size
    except OSError:
        return {"data": "", "offset": 0, "size": 0, "reset": False}
    start = int(offset or 0)
    reset = False
    if start <= 0:
        start = max(0, size - 65536)
    elif start > size:
        start = max(0, size - 65536)
        reset = True
    with open(p, "rb") as fh:
        fh.seek(start)
        data = fh.read(limit)
    # On s'arrête sur une ligne complète, sinon le filtre raterait une ligne coupée.
    end = data.rfind(b"\n") + 1
    if end:
        data = data[:end]
    elif len(data) < limit:
        data = b""
    text = data.decode("utf-8", "replace")
    text = "".join(l for l in text.splitlines(True) if not RCON_NOISE.search(l))
    return {"data": text, "offset": start + len(data), "size": size, "reset": reset}


def stdin_path(w):
    return RUN_DIR / (w["id"] + ".in")


def stdin_send(w, command):
    """Écrit dans l'entrée standard du serveur : c'est la console Minecraft, pas un shell."""
    try:
        fd = os.open(stdin_path(w), os.O_WRONLY | os.O_NONBLOCK)
    except OSError:         # personne ne lit : le serveur ne tourne pas
        return False
    try:
        os.write(fd, (command + "\n").encode())
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def spawn(w, script, env, output):
    """Lance un serveur détaché du panneau. Son entrée est un tube nommé, ouvert aussi en écriture par lui-même :
    il ne voit donc jamais de fin de fichier, et le panneau peut redémarrer sans le couper."""
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    pipe = stdin_path(w)
    pipe.unlink(missing_ok=True)
    os.mkfifo(pipe, 0o600)
    fd = os.open(pipe, os.O_RDWR)
    try:
        with open(output, "ab") as out:
            proc = subprocess.Popen(["bash", "-c", script], cwd=w["dir"], env=env, stdin=fd, stdout=out,
                                    stderr=subprocess.STDOUT, start_new_session=True)
    finally:
        os.close(fd)
    threading.Thread(target=proc.wait, daemon=True).start()     # sinon il resterait en zombie
    return proc


def console_command(w, command):
    """Commande de console (droits opérateur) : RCON, sinon entrée standard du serveur."""
    command = " ".join(str(command).splitlines()).strip()[:500]
    if not command:
        raise JobError("commande vide")
    try:
        return {"output": rcon_command(w, command, timeout=10), "via": "rcon"}
    except RconError as exc:
        if stdin_send(w, command):
            return {"output": "", "via": "stdin"}
        raise RconError(str(exc))


# --------------------------------------------------------------------------- #
# sauvegardes distantes
# --------------------------------------------------------------------------- #
def rclone(args, timeout=None):
    proc = subprocess.run(["rclone"] + args, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise JobError("rclone %s : %s" % (args[0], msg[-1] if msg else "échec"))
    return proc.stdout


def archive_re(w):
    # date obligatoire juste après le préfixe : « monde » ne ramasse pas les archives de « monde-copie »
    return re.compile(r"^" + re.escape(w["prefix"]) + r"[_-]\d{4}-?\d\d-?\d\d[_-]\d{4}(_full)?\.tar\.zst$")


def list_backups(w):
    try:
        out = rclone(["lsf", REMOTE, "--files-only", "--format", "spt"], timeout=120)
    except JobError as exc:
        if "directory not found" in str(exc):       # rien n'a encore été sauvegardé
            return []
        raise
    pattern = archive_re(w)
    items = []
    for line in out.splitlines():
        parts = line.split(";")
        if len(parts) < 3:
            continue
        size_s, name, stamp = parts[0], parts[1], parts[2]
        if not pattern.match(name) or "_dim-" in name or name.endswith("_core.tar.zst"):
            continue
        items.append({"name": name, "size": int(size_s or 0), "time": stamp})
    items.sort(key=lambda it: it["time"], reverse=True)
    return items


def remote_size(remote):
    out = rclone(["size", "--json", remote], timeout=300)
    try:
        return int(json.loads(out).get("bytes", 0))
    except Exception:
        return 0


def record_backup(wid, name, size, sha256):
    data = read_json(BACKUPS_DB, {})
    data.setdefault(wid, [])
    data[wid] = [b for b in data[wid] if b.get("name") != name]
    data[wid].insert(0, {"name": name, "size": size, "sha256": sha256, "date": int(time.time())})
    write_json(BACKUPS_DB, data)


def known_backup(wid, name):
    for item in read_json(BACKUPS_DB, {}).get(wid, []):
        if item.get("name") == name:
            return item
    return None


def prune_backups(wid, keep=4, keep_full=1, dry=False):
    """Retire les archives les plus anciennes.

    On garde les `keep` dernieres sauvegardes courantes et les `keep_full`
    dernieres archives completes ; sans purge les sauvegardes ne font que grossir.
    """
    w = world(wid)
    timed = HOOKS["timed"]()        # copies à durée limitée : hors décompte, effacées à leur date
    items = [it for it in list_backups(w) if it["name"] not in timed]
    partials = [it for it in items if not it["name"].endswith("_full.tar.zst")]
    fulls = [it for it in items if it["name"].endswith("_full.tar.zst")]
    doomed = partials[keep:] + fulls[keep_full:]
    if not doomed:
        return []
    if dry:
        return [it["name"] for it in doomed]
    removed = []
    for item in doomed:
        try:
            rclone(["deletefile", "%s/%s" % (REMOTE, item["name"])], timeout=300)
        except JobError:
            continue
        removed.append(item["name"])
    if removed:
        data = read_json(BACKUPS_DB, {})
        data[wid] = [b for b in data.get(wid, []) if b.get("name") not in removed]
        write_json(BACKUPS_DB, data)
    return removed


# --------------------------------------------------------------------------- #
# relais de flux
# --------------------------------------------------------------------------- #
class ErrSink:
    """stderr vers fichier temporaire, pour ne jamais bloquer un tube."""

    def __init__(self):
        self.fh = tempfile.TemporaryFile()

    def read(self):
        try:
            self.fh.seek(0)
            return self.fh.read().decode("utf-8", "replace").strip()
        except Exception:
            return ""

    def close(self):
        try:
            self.fh.close()
        except Exception:
            pass


def relay(src, dst, on_chunk):
    try:
        while True:
            chunk = src.read(262144)
            if not chunk:
                break
            on_chunk(chunk)
            dst.write(chunk)
            dst.flush()
    except JobCancelled:
        pass
    except (BrokenPipeError, ValueError, OSError):
        pass
    finally:
        # fermer aussi la source : sinon, si l'aval meurt, l'amont reste bloqué en écriture pour toujours
        for end in (dst, src):
            try:
                end.close()
            except Exception:
                pass


STOP_WAIT = 300       # un gros monde met plusieurs minutes à s'enregistrer
STOP_GRACE = 120


def stop_world(w, job):
    pid = find_java(wdir(w))
    if not pid:
        clear_leftovers(w)
        HOOKS["stopping"](w)      # planté juste avant : l'arrêt est voulu, pas de relance automatique
        job.add("%s : déjà arrêté" % w["name"])
        return
    warn_players(w, job)
    HOOKS["stopping"](w)
    job.phase_set("Arrêt du serveur", w["name"])
    job.add("%s : arrêt propre (RCON stop)" % w["name"])
    try:
        rcon_command(w, "stop", timeout=10)      # « stop » enregistre le monde avant de quitter
    except RconError as exc:
        sent = stdin_send(w, "stop")            # sans effet si le jeu a déjà reçu l'ordre
        job.add("RCON muet (%s)%s" % (exc, ", arrêt demandé par la console" if sent else ""))
    deadline = time.time() + STOP_WAIT
    while time.time() < deadline:
        if not find_java(wdir(w)):
            break
        if job.cancelled:
            raise JobCancelled()
        time.sleep(1)
    else:
        job.add("%s : toujours en ligne après %d s, arrêt par signal" % (w["name"], STOP_WAIT))
        kill_world(w, STOP_GRACE)
    clear_leftovers(w)
    job.add("%s : arrêté" % w["name"])


def kill_world(w, grace=15):
    """SIGTERM (le jeu enregistre encore), puis SIGKILL après `grace` secondes."""
    HOOKS["stopping"](w)
    pid = find_java(wdir(w))
    if pid:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.kill(pid, sig)
            except OSError:
                break
            for _ in range(int(grace * 2)):
                if not find_java(wdir(w)):
                    break
                time.sleep(0.5)
            if not find_java(wdir(w)):
                break
    clear_leftovers(w)


def stop_others(w, job):
    for other, pid in running_worlds():
        if other["id"] == w["id"]:
            continue
        job.add("Arrêt de %s pour libérer le port %d" % (other["name"], PUBLIC_PORT))
        stop_world(other, job)


def start_world(wid, job):
    w = world(wid)
    d = wdir(w)
    if not d.exists():
        raise JobError("Le dossier %s n'existe pas : il faut d'abord charger une sauvegarde." % d)
    if find_java(d):
        job.add("%s tourne déjà" % w["name"])
        return
    refuse_incomplete(w)
    require_eula()
    stop_others(w, job)
    patch_properties(w)
    command = launch_command(w)
    need = java_required(w)
    if str(w.get("java") or "") != str(need):
        job.add("Java %s requis pour %s (réglage du monde : %s)" % (need, w.get("mc_version") or w.get("loader") or w["id"], w.get("java") or "aucun"))
    home = ensure_java(need, job)
    job.phase_set("Démarrage", command)
    job.add("Lancement : %s" % command)
    out_log = LOGS_DIR / ("%s.console.log" % w["id"])
    out_log.unlink(missing_ok=True)
    clear_leftovers(w)      # reste d'un crash : le script de lancement attend une touche
    HOOKS["starting"](w)
    spawn(w, "exec " + command, java_env(w, home), out_log)

    deadline = time.time() + 300
    started_at = time.time()
    while time.time() < deadline:
        if job.cancelled:
            raise JobCancelled()
        if find_java(d) and log_ready_since(w, started_at):
            job.add("%s : serveur prêt" % w["name"])
            HOOKS["started"](w, find_java(d))
            job.phase_set("En ligne")
            return
        if time.time() - started_at > 15 and not find_java(d):
            detail = ""
            try:
                detail = crash_detail(out_log.read_text(errors="replace"))
            except OSError:
                pass
            raise JobError("Le serveur n'a pas démarré.\n" + (detail or crash_detail(log_tail(w, 400))))
        time.sleep(2)
    if find_java(d):
        job.add("%s : le processus vit mais 'Done' n'apparaît pas encore, vérifie les logs" % w["name"])
    else:
        why = crash_detail(log_tail(w, 400))
        raise JobError("Le serveur s'est arrêté au démarrage.\n" + why)


def is_incomplete(wid):
    return wid in read_json(INCOMPLETE, {})


def set_incomplete(wid, flag):
    data = read_json(INCOMPLETE, {})
    if flag:
        data[wid] = int(time.time())
    else:
        data.pop(wid, None)
    write_json(INCOMPLETE, data)


def refuse_incomplete(w):
    if is_incomplete(w["id"]):
        raise JobError("La dernière restauration de %s n'est pas allée au bout, son dossier est incomplet. "
                       "Recharge d'abord une sauvegarde." % w.get("name", w["id"]))


def world_fingerprint(d, excludes=()):
    """Empreinte des noms, tailles et dates de tous les fichiers (journaux exclus).

    Le ctime est inclus : il change à la moindre écriture et ne peut pas être remis en arrière.
    """
    d = str(d)
    skip = {"logs", "crash-reports"} | {str(e).strip("/") for e in excludes}
    h = hashlib.sha256()
    for root, dirs, files in os.walk(d):
        rel = os.path.relpath(root, d)
        rel = "" if rel == "." else rel + "/"
        dirs[:] = sorted(x for x in dirs if rel + x not in skip)
        for name in sorted(files):
            if rel + name in skip:
                continue
            st = os.lstat(os.path.join(root, name))
            h.update(("%s\0%d\0%d\0%d\n" % (rel + name, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
                     .encode("utf-8", "surrogateescape"))
    return h.hexdigest()


def remember_backup_state(wid, full, fp, name, size):
    data = read_json(BACKUP_STATE, {})
    data.setdefault(wid, {})["full" if full else "normal"] = {"fp": fp, "name": name, "size": size}
    write_json(BACKUP_STATE, data)


def unchanged_backup(w, full, fp, strict=False):
    """Archive déjà identique au monde, ou None. `strict` : archive faite et vérifiée par nous."""
    known = read_json(BACKUP_STATE, {}).get(w["id"], {}).get("full" if full else "normal")
    if not known or known.get("fp") != fp:
        return None
    if strict and not known_backup(w["id"], known["name"]):
        return None
    try:
        if remote_size("%s/%s" % (REMOTE, known["name"])) != known["size"]:
            return None
    except Exception:
        return None
    return known["name"]


def resume_saving(w, job):
    """Réactive l'écriture du monde, à tout prix : sinon un crash ferait perdre la progression."""
    for attempt in range(6):
        if not find_java(wdir(w)):
            return
        try:
            rcon_command(w, "save-on", timeout=15)
            return
        except RconError:
            time.sleep(min(10, 2 + attempt * 2))
    if stdin_send(w, "save-on"):
        job.add("Écriture du monde réactivée par la console")
    else:
        job.add("ATTENTION : impossible de confirmer la réactivation de l'écriture (save-on)")


def do_backup(wid, job, label="sauvegarde", full=False, strict=False):
    w = world(wid)
    d = wdir(w)
    if not d.exists():
        raise JobError("Rien à sauvegarder : %s est absent." % d)
    refuse_incomplete(w)
    base = d.name
    parent = str(d.parent)
    stamp = time.strftime("%Y%m%d-%H%M")
    name = "%s_%s%s.tar.zst" % (w["prefix"], stamp, "_full" if full else "")
    excludes = [] if full else [f"{base}/{e}" for e in w.get("exclude") or []]

    total = du_bytes(d)
    if config.REMOTE_IS_LOCAL and free_bytes(REMOTE) < total + 1024 ** 3:
        raise JobError("Pas assez de place pour cette sauvegarde : %s libres, il en faut jusqu'à %s."
                       % (human(free_bytes(REMOTE)), human(total + 1024 ** 3)))
    if not full:
        for e in w.get("exclude") or []:
            target = d / e
            if target.exists():
                total -= du_bytes(target)
    job.phase_set("Sauvegarde complète" if full else "Sauvegarde", name)
    job.progress(0, total, name)
    job.add("Source : %s (%s)%s" % (d, human(total), " - archive complète" if full else ""))

    if not find_java(d):
        job.add("Serveur arrêté : copie à froid")
        fp = world_fingerprint(d, [] if full else w.get("exclude") or [])
        same = unchanged_backup(w, full, fp, strict)
        if same:
            job.progress(total, total, "déjà sauvegardé")
            job.add("Rien n'a changé depuis %s : aucune nouvelle archive" % same)
            HOOKS["reused"](same)
            job.result.update(unchanged=True, note="rien de nouveau depuis la dernière archive")
            return same
        return _send_backup(w, job, full, name, total, parent, base, excludes, fp=fp)

    resumed = []

    def release():
        if not resumed:
            resumed.append(True)
            resume_saving(w, job)

    try:
        try:
            rcon_command(w, "save-off", timeout=15)
            rcon_command(w, "save-all flush", timeout=180)
            job.add("Monde sauvegardé en mémoire, écriture disque suspendue")
            time.sleep(3)
        except RconError as exc:
            job.add("RCON indisponible : sauvegarde à chaud (%s)" % exc)
        return _send_backup(w, job, full, name, total, parent, base, excludes, copied=release)
    finally:
        release()   # même si save-off a expiré côté RCON : le jeu a pu l'exécuter


def _send_backup(w, job, full, name, total, parent, base, excludes, fp=None, copied=None):
    """Flux tar | zstd | rclone, puis contrôle de taille. `copied` est appelé dès la lecture finie."""
    wid = w["id"]
    remote = "%s/%s" % (REMOTE, name)
    partial = remote + ".partial"
    # GNU tar : les --exclude doivent précéder l'argument, sinon ils sont ignorés
    tar_cmd = (["tar", "-C", parent, "-cf", "-"]
               + ["--exclude=" + e for e in excludes] + [base])
    err_tar, err_z, err_r = ErrSink(), ErrSink(), ErrSink()
    p_tar = subprocess.Popen(tar_cmd, stdout=subprocess.PIPE, stderr=err_tar.fh)
    p_zst = subprocess.Popen(["zstd", "-T0", "-3", "-q", "-c"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=err_z.fh)
    p_rcl = subprocess.Popen(["rclone", "rcat", "--drive-chunk-size", "128M", partial],
                             stdin=subprocess.PIPE, stderr=err_r.fh)
    job.procs = [p_tar, p_zst, p_rcl]
    counters = {"read": 0, "sent": 0}
    hasher = hashlib.sha256()

    def on_tar(chunk):
        counters["read"] += len(chunk)
        job.progress(counters["read"], total)

    def on_zst(chunk):
        counters["sent"] += len(chunk)
        hasher.update(chunk)
        job.progress(counters["read"], total,
                     detail="%s écrits" % human(counters["sent"]))

    t1 = threading.Thread(target=relay, args=(p_tar.stdout, p_zst.stdin, on_tar), daemon=True)
    t2 = threading.Thread(target=relay, args=(p_zst.stdout, p_rcl.stdin, on_zst), daemon=True)
    t1.start()
    t2.start()
    rc_tar = p_tar.wait()
    if copied:
        copied()
    t1.join(timeout=30)
    rc_zst = p_zst.wait()
    t2.join(timeout=30)
    rc_rcl = p_rcl.wait()

    if job.cancelled:
        try:
            rclone(["deletefile", partial], timeout=180)
        except Exception:
            pass
        raise JobCancelled()
    # tar renvoie 1 pour "fichier modifié pendant la lecture" : normal à chaud
    if rc_tar not in (0, 1) or rc_zst != 0 or rc_rcl != 0:
        try:
            rclone(["deletefile", partial], timeout=180)
        except Exception:
            pass
        # la cause est en aval : l'amont meurt ensuite, faute de lecteur
        if rc_rcl != 0:
            raise JobError("rclone : %s" % (err_r.read()[-400:] or "code %s" % rc_rcl))
        if rc_zst != 0:
            raise JobError("zstd : %s" % (err_z.read()[-400:] or "code %s" % rc_zst))
        raise JobError("tar : %s" % (err_tar.read()[-400:] or "code %s" % rc_tar))
    if rc_tar == 1:
        job.add("Avertissement tar : fichiers modifiés pendant la copie (serveur actif), archive valide")

    job.phase_set("Vérification", name)
    uploaded = rclone_size_safe(partial)
    if uploaded != counters["sent"]:
        raise JobError("Taille incohérente après écriture (%s reçus, %s attendus)"
                       % (human(uploaded), human(counters["sent"])))
    rclone(["moveto", partial, remote], timeout=300)
    final = rclone_size_safe(remote)
    if final != counters["sent"]:
        raise JobError("Taille incohérente dans les sauvegardes (%s au lieu de %s)"
                       % (human(final), human(counters["sent"])))
    record_backup(wid, name, counters["sent"], hasher.hexdigest())
    if fp:
        remember_backup_state(wid, full, fp, name, counters["sent"])
    job.result["note"] = "%s écrits et vérifiés" % human(counters["sent"])
    job.progress(total, total, "%s vérifié (%s)" % (name, human(counters["sent"])))
    job.add("Sauvegarde terminée : %s (%s)" % (name, human(counters["sent"])))
    return name


def rclone_size_safe(remote):
    try:
        out = rclone(["lsjson", "--stat", "--no-mimetype", remote], timeout=120)
        data = json.loads(out)
        return int(data.get("Size") or 0)
    except Exception:
        return remote_size(remote)


def validate_archive(w, name):
    if not archive_re(w).match(name or ""):
        raise JobError("Nom d'archive invalide")
    if ".." in name or "/" in name:
        raise JobError("Nom d'archive invalide")


def restore_world(wid, job, archive, make_backup=True, start_after=True):
    require_eula()
    w = world(wid)
    d = wdir(w)
    validate_archive(w, archive)
    remote = "%s/%s" % (REMOTE, archive)
    size = remote_size(remote)
    if size <= 0:
        raise JobError("Archive introuvable ou vide : %s" % archive)
    job.add("Archive : %s (%s)" % (archive, human(size)))

    job.phase_set("Arrêt du serveur")
    stop_others(w, job)
    stop_world(w, job)

    old_size = 0
    if d.exists():
        old_size = du_bytes(d)
        if make_backup and old_size > 0 and not is_incomplete(wid):
            job.phase_set("Sauvegarde de sécurité")
            job.add("Sauvegarde de l'état actuel avant remplacement")
            do_backup(wid, job, strict=True)

    estimate = int(size * 1.45)
    free = free_bytes(d.parent)
    if free + old_size < estimate:
        raise JobError(
            "Espace insuffisant : %s libres, %s récupérables en supprimant l'ancien monde, "
            "%s estimés nécessaires." % (human(free), human(old_size), human(estimate))
        )

    if job.cancelled:
        raise JobCancelled()
    job.phase_set("Suppression de l'ancien monde")
    set_incomplete(wid, True)
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True, exist_ok=True)

    job.phase_set("Téléchargement et extraction", archive)
    job.progress(0, size, archive)
    err_r, err_z, err_t = ErrSink(), ErrSink(), ErrSink()
    p_rcl = subprocess.Popen(
        ["rclone", "cat", "--drive-chunk-size", "128M", "--multi-thread-streams", "8", remote],
        stdout=subprocess.PIPE, stderr=err_r.fh,
    )
    p_zst = subprocess.Popen(["zstd", "-dc"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=err_z.fh)
    p_tar = subprocess.Popen(
        ["tar", "-x", "--strip-components", str(int(w.get("strip", 1))),
         "-C", str(d), "--no-same-owner"],
        stdin=subprocess.PIPE, stderr=err_t.fh,
    )
    job.procs = [p_rcl, p_zst, p_tar]
    counters = {"read": 0}

    def on_rclone(chunk):
        counters["read"] += len(chunk)
        job.progress(counters["read"], size)

    t1 = threading.Thread(target=relay, args=(p_rcl.stdout, p_zst.stdin, on_rclone), daemon=True)
    t2 = threading.Thread(target=relay, args=(p_zst.stdout, p_tar.stdin, lambda c: None), daemon=True)
    try:
        t1.start()
        t2.start()
        rc_rcl = p_rcl.wait()
        t1.join(timeout=30)
        rc_zst = p_zst.wait()
        t2.join(timeout=30)
        rc_tar = p_tar.wait()
    finally:
        pass

    if job.cancelled:
        raise JobCancelled()
    if rc_tar != 0 and "Unexpected EOF" not in err_t.read():
        raise JobError("tar : %s" % (err_t.read()[-300:] or "code %s" % rc_tar))
    if rc_rcl != 0:
        raise JobError("rclone : %s" % (err_r.read()[-300:] or "code %s" % rc_rcl))
    if rc_zst != 0:
        raise JobError("zstd : %s" % (err_z.read()[-300:] or "code %s" % rc_zst))
    if rc_tar != 0:
        raise JobError("tar : %s" % (err_t.read()[-300:] or "code %s" % rc_tar))

    job.progress(size, size, "extraction terminée")
    patch_properties(w)
    set_incomplete(wid, False)
    _size_cache.pop(str(d), None)
    is_full = archive.endswith("_full.tar.zst")
    remember_backup_state(wid, is_full, world_fingerprint(d, [] if is_full else w.get("exclude") or []),
                          archive, size)
    job.result.clear()
    job.add("Extraction terminée dans %s" % d)
    if start_after:
        start_world(wid, job)


def verify_backup(wid, job, archive):
    w = world(wid)
    validate_archive(w, archive)
    remote = "%s/%s" % (REMOTE, archive)
    size = remote_size(remote)
    job.phase_set("Vérification", archive)
    job.progress(0, size, archive)
    hasher = hashlib.sha256()
    err = ErrSink()
    p = subprocess.Popen(["rclone", "cat", "--drive-chunk-size", "128M", remote],
                         stdout=subprocess.PIPE, stderr=err.fh)
    job.procs = [p]
    total = 0
    while True:
        chunk = p.stdout.read(1048576)
        if not chunk:
            break
        total += len(chunk)
        hasher.update(chunk)
        job.progress(total, size)
    rc = p.wait()
    if rc != 0:
        raise JobError("rclone : %s" % (err.read()[-300:] or "code %s" % rc))
    known = known_backup(wid, archive)
    digest = hasher.hexdigest()
    if known and known.get("sha256"):
        if known["sha256"] != digest:
            raise JobError("Empreinte différente : archive corrompue ou modifiée")
        job.add("SHA-256 identique à l'original : archive intacte")
    else:
        job.add("SHA-256 relevé : %s (pas de référence locale pour comparer)" % digest)
    job.progress(size, size, "vérifié")


def copy_world(wid, job, new_id, new_name):
    src = world(wid)
    if not new_id or not re.match(r"^[a-z0-9][a-z0-9_-]{1,30}$", new_id):
        raise JobError("Identifiant invalide (minuscules, chiffres, tirets)")
    items = worlds()
    if any(w.get("id") == new_id for w in items):
        raise JobError("Cet identifiant existe déjà")
    source_dir = wdir(src)
    if not source_dir.exists():
        raise JobError("Monde source absent")
    refuse_incomplete(src)
    new_dir = source_dir.parent / new_id
    if new_dir.exists():
        raise JobError("Le dossier %s existe déjà" % new_dir)
    total = du_bytes(source_dir)
    free = free_bytes(new_dir.parent)
    if free < total * 1.05:
        raise JobError("Espace insuffisant pour une copie : %s libres pour %s"
                       % (human(free), human(total)))
    job.phase_set("Copie", new_id)
    job.progress(0, total, new_id)
    new_dir.mkdir(parents=True, exist_ok=True)
    err_a, err_b = ErrSink(), ErrSink()
    p_tar = subprocess.Popen(["tar", "-C", str(source_dir), "-cf", "-", "."],
                             stdout=subprocess.PIPE, stderr=err_a.fh)
    p_ext = subprocess.Popen(["tar", "-C", str(new_dir), "-xf", "-", "--no-same-owner"],
                             stdin=subprocess.PIPE, stderr=err_b.fh)
    job.procs = [p_tar, p_ext]
    done = {"n": 0}

    def on_chunk(chunk):
        done["n"] += len(chunk)
        job.progress(done["n"], total)

    t = threading.Thread(target=relay, args=(p_tar.stdout, p_ext.stdin, on_chunk), daemon=True)
    t.start()
    rc1 = p_tar.wait()
    t.join(timeout=60)
    rc2 = p_ext.wait()
    if job.cancelled:
        raise JobCancelled()
    if rc2 != 0:
        raise JobError("tar : %s" % (err_b.read()[-300:] or "code %s" % rc2))
    if rc1 != 0:
        raise JobError("tar : %s" % (err_a.read()[-300:] or "code %s" % rc1))

    items.append({
        "id": new_id,
        "name": new_name or new_id,
        "loader": src.get("loader", ""),
        "dir": str(new_dir),
        "java": src.get("java", "17"),
        "launch": src.get("launch", ""),
        "port": PUBLIC_PORT,
        "rcon_port": RCON_PORT,
        "prefix": new_id,
        "strip": src.get("strip", 1),
        "exclude": src.get("exclude", []),
    })
    save_worlds(items)
    job.add("Copie enregistrée : %s (%s)" % (new_name or new_id, new_dir))


# --------------------------------------------------------------------------- #
# état
# --------------------------------------------------------------------------- #
_players_cache = {}
PLAYERS_TTL = 20  # chaque appel RCON ecrit deux lignes dans la console du jeu


def players_cached(w, ttl=PLAYERS_TTL):
    """Liste des joueurs en cache : RCON toutes les 20 s, pas a chaque requete."""
    now = time.time()
    hit = _players_cache.get(w["id"])
    if hit and now - hit[1] < ttl:
        return hit[0]
    value = players(w)
    _players_cache[w["id"]] = (value, now)
    return value


def world_status(w):
    d = wdir(w)
    pid = find_java(d)
    status = {
        "id": w["id"],
        "name": w.get("name", w["id"]),
        "loader": w.get("loader", ""),
        "dir": w["dir"],
        "java": str(java_required(w)),
        "exists": d.exists(),
        "incomplete": is_incomplete(w["id"]),
        "size": dir_size(d) if d.exists() else 0,
        "running": bool(pid),
        "pid": pid,
        "uptime": int(time.time() - proc_start_time(pid)) if pid and proc_start_time(pid) else 0,
        "players": None,
    }
    if pid:
        status["players"] = players_cached(w)
    return status


def state():
    ws = [world_status(w) for w in worlds()]
    perf = last_metric()
    for s in ws:
        s["cpu"] = perf["jvm_cpu"] if perf and perf.get("world") == s["id"] else 0
        s["rss"] = perf["jvm_rss"] if perf and perf.get("world") == s["id"] else 0
    running = next((s for s in ws if s["running"]), None)
    job = active_job()
    if job is None and JOBS_ORDER:
        last = JOBS.get(JOBS_ORDER[-1])
        job = last if last else None
    disk = shutil.disk_usage(config.DATA)
    return {
        "worlds": ws,
        "running": running,
        "job": job.snapshot() if job else None,
        "job_active": bool(active_job()),
        "disk": {"free": disk.free, "total": disk.total, "used": disk.used},
        "address": ADDRESS,
        "backups": config.REMOTE_LABEL,
        "load": round(os.getloadavg()[0], 2) if hasattr(os, "getloadavg") else 0,
        "perf": perf,
        "now": int(time.time()),
    }
