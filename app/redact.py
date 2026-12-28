"""Rien de secret ne sort : ni dans une réponse au navigateur, ni dans un journal, ni dans une notification.

Dernier filet, en plus du soin pris ailleurs : les valeurs secrètes connues sont cherchées dans chaque texte qui sort.
"""
import json
import os
import re
import threading
import time

import config

HIDDEN = "[masqué]"
NO_IP = "[adresse masquée]"
SECRETS_FILE, CF_KEY_FILE = config.STATE / "worlds-secrets.json", config.STATE / "curseforge-key"
SENSITIVE = re.compile(r"pass|secret|token|key|credential|auth", re.I)
QUAD = r"(?:25[0-5]|2[0-4]\d|1?\d?\d)"
# Une version de mod à quatre nombres (mod-1.2.3.4.jar) n'est pas une adresse
IPV4 = re.compile(r"(?<![\w.-])(?!127\.|0\.0\.0\.0)%s(?:\.%s){3}(?::\d+)?(?![\w-]|\.\w)" % (QUAD, QUAD))
IPV6 = re.compile(r"(?<=/)\[?(?=[0-9a-fA-F:.%]*:[0-9a-fA-F:.%]*:)[0-9a-fA-F:.]+(?:%\w+)?\]?(?::\d+)?"
                  r"|(?<![\w:])(?:[0-9a-fA-F]{1,4}:){2,7}(?::[0-9a-fA-F]{1,4}){1,6}(?![\w:])"
                  r"|(?<![\w:])(?:[0-9a-fA-F]{1,4}:){7}[0-9a-fA-F]{1,4}(?![\w:])")
_lock = threading.Lock()
_known = {"at": 0.0, "values": []}


def _leaves(data):
    if isinstance(data, dict):
        for v in data.values():
            yield from _leaves(v)
    elif isinstance(data, list):
        for v in data:
            yield from _leaves(v)
    elif isinstance(data, str):
        yield data


def _read(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _setting(value):
    """Une valeur rclone : simple, ou un jeton OAuth écrit en JSON."""
    yield value
    if value.startswith("{"):
        try:
            data = json.loads(value)
            yield from (str(v) for k, v in data.items() if SENSITIVE.search(k))
        except ValueError:
            pass


def _collect():
    found = [config.OIDC["client_secret"], config.NOTIFY_URL, os.environ.get("CURSEFORGE_API_KEY", "").strip(),
             _read(CF_KEY_FILE).strip()]
    try:
        found += _leaves(json.loads(_read(SECRETS_FILE) or "{}"))
    except ValueError:
        pass
    pairs = [x.split("=", 1) for x in _read(config.Path(config.RCLONE_CONFIG)).splitlines() if "=" in x]
    pairs += [(k, v) for k, v in os.environ.items() if k.startswith("RCLONE_")]
    for key, value in pairs:
        if SENSITIVE.search(key):
            found += _setting(value.strip())
    # les plus longs d'abord : un secret contenu dans un autre ne laisse pas de reste
    return sorted({x for x in found if len(x) >= 6}, key=len, reverse=True)


def forget():
    """Un secret vient de changer : la liste est relue tout de suite."""
    _known["at"] = 0.0


def secrets(text):
    with _lock:
        if time.time() - _known["at"] > 5:
            _known.update(at=time.time(), values=_collect())
        values = _known["values"]
    for v in values:
        for form in {v, json.dumps(v)[1:-1], json.dumps(v, ensure_ascii=False)[1:-1]}:
            if form in text:
                text = text.replace(form, HIDDEN)
    return text


def ips(text):
    return IPV6.sub(NO_IP, IPV4.sub(NO_IP, text))


def deep(data):
    """Masque les adresses dans toutes les chaînes d'une structure."""
    if isinstance(data, dict):
        return {k: deep(v) for k, v in data.items()}
    if isinstance(data, list):
        return [deep(v) for v in data]
    return ips(data) if isinstance(data, str) else data
