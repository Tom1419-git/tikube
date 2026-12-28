"""Comptes locaux, rôles, sessions et code de première installation.

Rôles, du plus fort au plus faible :
  - owner  : tout, y compris les comptes ;
  - admin  : mondes, mods, sauvegardes, joueurs, réglages. Peut installer un mod, donc exécuter du code dans le conteneur ;
  - member : regarder, lancer, arrêter, sauvegarder, passer d'un monde à l'autre.
"""
import hashlib
import hmac
import re
import secrets
import threading
import time

import config
import mcengine as eng

ROLES = ("member", "admin", "owner")
USERS_FILE = config.STATE / "users.json"
SESSIONS_FILE = config.STATE / "sessions.json"
SESSION_TTL = 7 * 86400
SSO_TTL = 86400             # un compte retiré du SSO garde l'accès un jour au plus
PASSWORD_MIN = 10
NAME_RE = re.compile(r"[A-Za-z0-9._-]{2,32}")
WINDOW, MAX_FAILS = 600, 8

_lock = threading.RLock()
_hashing = threading.Semaphore(2)     # 32 Mo par calcul : des essais en rafale ne remplissent pas la mémoire
_fails = {}
_setup_code = ""


# --------------------------------------------------------------------------- #
# mots de passe
# --------------------------------------------------------------------------- #
def _hash(password, salt):
    with _hashing:
        return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2 ** 15, r=8, p=1, dklen=32,
                              maxmem=64 * 1024 ** 2).hex()


def users():
    data = eng.read_json(USERS_FILE, {})
    return data if isinstance(data, dict) else {}


def _find(data, name):
    """Les noms ne se distinguent pas par la casse : « Alex » et « alex » sont le même compte."""
    return next((k for k in data if k.lower() == str(name or "").strip().lower()), None)


def has(name):
    return bool(_find(users(), name))


def _record(password, role):
    salt = secrets.token_hex(16)
    return {"salt": salt, "hash": _hash(password, salt), "role": role, "v": secrets.token_hex(8),
            "created": int(time.time())}


def _check_password(password):
    password = str(password or "")
    if len(password) < PASSWORD_MIN:
        raise eng.JobError("Mot de passe trop court : %d caractères au moins." % PASSWORD_MIN)
    if len(password) > 200:
        raise eng.JobError("Mot de passe trop long (200 caractères au plus).")
    return password


def add(name, password, role):
    name = str(name or "").strip()
    if not NAME_RE.fullmatch(name):
        raise eng.JobError("Nom de compte invalide : 2 à 32 lettres sans accent, chiffres, point, tiret ou _.")
    if role not in ROLES:
        raise eng.JobError("Rôle inconnu.")
    record = _record(_check_password(password), role)
    with _lock:
        data = users()
        if _find(data, name):
            raise eng.JobError("Ce compte existe déjà.")
        data[name] = record
        eng.write_json(USERS_FILE, data)


def set_password(name, password):
    """Change le mot de passe et ferme toutes les sessions ouvertes avec l'ancien."""
    _check_password(password)
    with _lock:
        data = users()
        key = _find(data, name)
        if not key:
            raise eng.JobError("Compte inconnu.")
        old = data[key]
        data[key] = dict(_record(password, old["role"]), created=old.get("created", 0))
        eng.write_json(USERS_FILE, data)


def _keep_an_owner(data, key):
    if data[key]["role"] == "owner" and sum(1 for u in data.values() if u["role"] == "owner") < 2:
        raise eng.JobError("Il faut garder au moins un propriétaire.")


def set_role(name, role):
    if role not in ROLES:
        raise eng.JobError("Rôle inconnu.")
    with _lock:
        data = users()
        key = _find(data, name)
        if not key:
            raise eng.JobError("Compte inconnu.")
        if role != "owner":
            _keep_an_owner(data, key)
        data[key]["role"] = role
        eng.write_json(USERS_FILE, data)


def remove(name):
    with _lock:
        data = users()
        key = _find(data, name)
        if not key:
            raise eng.JobError("Compte inconnu.")
        _keep_an_owner(data, key)
        del data[key]
        eng.write_json(USERS_FILE, data)


def listing():
    return [{"name": k, "role": v["role"], "created": v.get("created", 0)}
            for k, v in sorted(users().items(), key=lambda x: x[0].lower())]


_DUMMY = {"salt": "00" * 16, "hash": "00" * 32}


def verify(name, password):
    """Nom exact du compte, ou None. Un compte inconnu prend le même temps qu'un mot de passe faux."""
    data = users()
    key = _find(data, name)
    record = data.get(key) or _DUMMY
    good = hmac.compare_digest(_hash(str(password or "")[:200], record["salt"]), record["hash"])
    return key if key and good else None


# --------------------------------------------------------------------------- #
# essais ratés
# --------------------------------------------------------------------------- #
def blocked(ip):
    now = time.time()
    with _lock:
        for k in [k for k, v in _fails.items() if now - v[-1] > WINDOW]:
            del _fails[k]
        return len([t for t in _fails.get(ip, []) if now - t < WINDOW]) >= MAX_FAILS


def failed(ip):
    with _lock:
        _fails.setdefault(ip, []).append(time.time())
        del _fails[ip][:-MAX_FAILS]


def succeeded(ip):
    with _lock:
        _fails.pop(ip, None)


# --------------------------------------------------------------------------- #
# sessions : seule l'empreinte du jeton est écrite sur le disque
# --------------------------------------------------------------------------- #
def _key(token):
    return hashlib.sha256(str(token or "").encode()).hexdigest()


def _load_sessions():
    now = time.time()
    return {k: v for k, v in eng.read_json(SESSIONS_FILE, {}).items() if v.get("exp", 0) > now}


_sessions = None


def _all():
    global _sessions
    if _sessions is None:
        _sessions = _load_sessions()
    return _sessions


def open_session(name, sso_role=""):
    """(jeton, durée). Avec le SSO, le rôle vient des groupes et reste dans la session."""
    token = secrets.token_urlsafe(32)
    ttl = SSO_TTL if sso_role else SESSION_TTL
    entry = {"user": name, "exp": time.time() + ttl}
    if sso_role:
        entry["sso"] = sso_role
    else:
        entry["v"] = users()[name]["v"]
    with _lock:
        data = _all()
        for k in [k for k, v in data.items() if v["exp"] < time.time()]:
            del data[k]
        data[_key(token)] = entry
        eng.write_json(SESSIONS_FILE, data)
    return token, ttl


def close_session(token):
    with _lock:
        gone = _all().pop(_key(token), None)
        if gone:
            eng.write_json(SESSIONS_FILE, _all())
    return gone


def who(token):
    """{'name', 'role', 'sso'} ou None. Relu à chaque requête : un rôle retiré l'est tout de suite."""
    entry = _all().get(_key(token)) if token else None
    if not entry or entry["exp"] < time.time():
        return None
    if entry.get("sso"):
        if not config.OIDC_ON or entry["sso"] not in ROLES:
            return None
        return {"name": entry["user"], "role": entry["sso"], "sso": True}
    record = users().get(entry["user"])
    if not record or record["v"] != entry.get("v"):
        return None
    return {"name": entry["user"], "role": record["role"], "sso": False}


# --------------------------------------------------------------------------- #
# première installation
# --------------------------------------------------------------------------- #
def needs_setup():
    return not users()


def setup_code():
    """Code affiché dans les journaux au démarrage : le premier venu sur la page ne peut pas prendre la main."""
    global _setup_code
    if not _setup_code:
        raw = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(12))
        _setup_code = "-".join((raw[:4], raw[4:8], raw[8:]))
    return _setup_code


def create_first(code, name, password):
    with _lock:
        if not needs_setup():
            raise eng.JobError("Le compte propriétaire existe déjà.")
        clean = re.sub(r"[^A-Z0-9]", "", str(code or "").upper())
        if not hmac.compare_digest(clean, setup_code().replace("-", "")):
            raise PermissionError("Code d'installation incorrect.")
        add(name, password, "owner")
