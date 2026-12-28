"""Réglages de Tikube, tous lus dans les variables d'environnement (voir .env.example).

Aucun réglage n'est obligatoire. Toutes les données vivent sous PANEL_DATA : c'est le seul dossier où l'application écrit.
"""
import ipaddress
import os
from pathlib import Path

# Le nom affiché partout. compose.yaml et les README l'écrivent aussi.
NAME = "Tikube"
VERSION = "1.0.0"
UA = NAME.lower().replace(" ", "-") + "/" + VERSION


def _text(name, default=""):
    return os.environ.get(name, "").strip() or default


def _int(name, default):
    raw = _text(name)
    try:
        return int(raw) if raw else default
    except ValueError:
        raise SystemExit("%s doit être un nombre entier (reçu : %s)" % (name, raw))


def _bool(name, default=False):
    raw = _text(name).lower()
    return default if not raw else raw in ("1", "true", "yes", "oui", "on")


def _memory_gb():
    """Mémoire utilisable en Go : celle de la machine, ou la limite du conteneur si elle est plus basse."""
    found = []
    try:
        with open("/proc/meminfo") as fh:
            found.append(int(fh.readline().split()[1]) * 1024)
    except (OSError, ValueError, IndexError):
        pass
    try:
        raw = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        if raw.isdigit():
            found.append(int(raw))
    except OSError:
        pass
    return int(min(found) / 1024 ** 3) if found else 4


# -- dossiers -------------------------------------------------------------- #
DATA = Path(_text("PANEL_DATA", str(Path(__file__).resolve().parent.parent / "data"))).resolve()
STATE = DATA / "state"
WORLDS = DATA / "worlds"
JAVA = DATA / "java"
LOGS = DATA / "logs"
LOCAL_BACKUPS = DATA / "backups"

# -- interface web --------------------------------------------------------- #
BIND = (_text("PANEL_BIND", "127.0.0.1"), _int("PANEL_PORT", 8080))
PUBLIC_URL = _text("PANEL_PUBLIC_URL").rstrip("/")
HTTPS = PUBLIC_URL.startswith("https://")
try:
    TRUSTED_PROXIES = [ipaddress.ip_network(x.strip(), strict=False)
                       for x in _text("PANEL_TRUSTED_PROXIES").split(",") if x.strip()]
except ValueError as exc:
    raise SystemExit("PANEL_TRUSTED_PROXIES : %s" % exc)

# -- jeu ------------------------------------------------------------------- #
GAME_PORT = _int("PANEL_GAME_PORT", 25565)
RCON_PORT = _int("PANEL_RCON_PORT", 25575)
ADDRESS = _text("PANEL_GAME_ADDRESS", "localhost")
if ":" not in ADDRESS:
    ADDRESS += ":25565"
MAX_RAM = max(1, _int("PANEL_MAX_RAM_GB", max(2, _memory_gb() - 1)))
DEFAULT_RAM = max(1, min(MAX_RAM, _int("PANEL_DEFAULT_RAM_GB", 4)))
MIN_FREE = _int("PANEL_MIN_FREE_GB", 5) * 1024 ** 3
# Dans un conteneur, la fin de l'application tue le jeu : il faut l'arrêter proprement avant.
STOP_ON_EXIT = _bool("PANEL_STOP_ON_EXIT")

# -- sauvegardes ----------------------------------------------------------- #
REMOTE = _text("PANEL_BACKUP_REMOTE", str(LOCAL_BACKUPS)).rstrip("/")
REMOTE_IS_LOCAL = REMOTE.startswith("/")
# une destination rclone peut contenir des options (« :sftp,pass=... ») : seul son nom est montré
REMOTE_LABEL = "le dossier " + REMOTE if REMOTE_IS_LOCAL else REMOTE.split(",")[0]
RCLONE_CONFIG = _text("RCLONE_CONFIG", str(DATA / "rclone" / "rclone.conf"))

# -- divers ---------------------------------------------------------------- #
NOTIFY_URL = _text("PANEL_NOTIFY_URL")

OIDC = {
    "issuer": _text("PANEL_OIDC_ISSUER").rstrip("/"),
    "client_id": _text("PANEL_OIDC_CLIENT_ID"),
    "client_secret": _text("PANEL_OIDC_CLIENT_SECRET"),
    "scopes": _text("PANEL_OIDC_SCOPES", "openid profile email groups"),
    "groups_claim": _text("PANEL_OIDC_GROUPS_CLAIM", "groups"),
    "label": _text("PANEL_OIDC_LABEL", "Se connecter avec le SSO"),
    "owner": _text("PANEL_OIDC_OWNER_GROUP"),
    "admin": _text("PANEL_OIDC_ADMIN_GROUP"),
    "member": _text("PANEL_OIDC_MEMBER_GROUP"),
}
OIDC_ON = bool(OIDC["issuer"] and OIDC["client_id"])
if OIDC_ON:
    if not PUBLIC_URL:
        raise SystemExit("PANEL_PUBLIC_URL est nécessaire avec OIDC (adresse de retour après la connexion).")
    if not (OIDC["owner"] or OIDC["admin"] or OIDC["member"]):
        raise SystemExit("OIDC : indique au moins un groupe autorisé (PANEL_OIDC_OWNER_GROUP, _ADMIN_GROUP ou "
                         "_MEMBER_GROUP), sinon personne ne pourrait entrer.")
