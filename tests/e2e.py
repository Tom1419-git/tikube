#!/usr/bin/env python3
"""Essai complet avec un vrai serveur Minecraft : installation, compte, monde, sauvegarde, restauration, arrêt.

Sans Docker, dans un dossier temporaire :
    python3 tests/e2e.py --accept-eula
Contre une installation Docker toute neuve (le code vient de « docker compose logs panel ») :
    python3 tests/e2e.py --accept-eula --url http://localhost:8080 --code XXXX-XXXX-XXXX

--accept-eula veut dire que TU acceptes la licence de Minecraft : https://aka.ms/MinecraftEULA
Le jeu (environ 60 Mo) et Java (environ 50 Mo) sont téléchargés chez Mojang et Adoptium.
"""
import argparse
import http.cookiejar
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PASSWORD = "essai-seulement-1234"
CHECKS = []


def ok(name, good, detail=""):
    CHECKS.append(name)
    print("%s  %s%s" % ("ok   " if good else "ÉCHEC", name, " : %s" % detail if detail and not good else ""), flush=True)
    if not good:
        raise SystemExit(1)


class Client:
    def __init__(self, url):
        self.url, self.jar = url, http.cookiejar.CookieJar()
        self.open = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                urllib.request.HTTPCookieProcessor(self.jar)).open

    def __call__(self, path, body=None, csrf=True):
        headers = {"Content-Type": "application/json"}
        token = next((c.value for c in self.jar if c.name == "panel_csrf"), "")
        if csrf and token:
            headers["X-CSRF"] = token
        req = urllib.request.Request(self.url + path, None if body is None else json.dumps(body).encode(), headers)
        try:
            with self.open(req, timeout=60) as r:
                status, raw = r.status, r.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, raw.decode("utf-8", "replace")


class Native:
    """le panneau lancé sans Docker, sur des ports à part."""

    def __init__(self, data, shift, java):
        self.log = Path(data) / "sortie.txt"
        self.env = dict(os.environ, PANEL_DATA=str(Path(data) / "data"), PANEL_PORT=str(18080 + shift),
                        PANEL_GAME_PORT=str(25965 + shift), PANEL_RCON_PORT=str(26965 + shift), PANEL_STOP_ON_EXIT="1", PANEL_DEFAULT_RAM_GB="2",
                        PANEL_MIN_FREE_GB="1")
        self.env.setdefault("RCLONE_CONFIG", str(Path(data) / "rclone.conf"))
        if java:
            Path(java).mkdir(parents=True, exist_ok=True)
            Path(self.env["PANEL_DATA"]).mkdir()
            (Path(self.env["PANEL_DATA"]) / "java").symlink_to(Path(java).resolve())
        self.start()

    def start(self):
        self.out = open(self.log, "w")
        self.proc = subprocess.Popen([sys.executable, str(ROOT / "app" / "app.py")], env=self.env, stdout=self.out,
                                     stderr=subprocess.STDOUT)

    def text(self):
        return "\n".join(x for x in self.log.read_text(encoding="utf-8").splitlines() if "GET /api/state" not in x)

    def stop(self):
        self.proc.send_signal(signal.SIGTERM)
        return self.proc.wait(timeout=240)


def wait_up(url):
    api = Client(url)
    for _ in range(120):
        try:
            if api("/healthz")[0] == 200:
                return
        except OSError:
            pass
        time.sleep(0.5)
    raise SystemExit("le panneau ne répond pas sur " + url)


def finished(api, limit=900):
    """Attend la fin de la file et rend la dernière opération."""
    end = time.time() + limit
    while time.time() < end:
        s = api("/api/state")[1]
        q = s["queue"]
        if not q["running"] and not s["job_active"] and not [t for t in q["tasks"] if not t["at"]]:
            return s, q["history"][0] if q["history"] else {}
        if [t for t in q["tasks"] if t["status"] == "held"]:
            return s, q["tasks"][0]
        time.sleep(1)
    raise SystemExit("opération trop longue")


def do(api, name, body, path="/api/action", want="done", limit=900):
    status, res = api(path, body)
    ok(name + " (demande acceptée)", status == 200, res)
    state, last = finished(api, limit)
    if last.get("status") != want:
        print(json.dumps(state.get("job"), indent=1, ensure_ascii=False)[-4000:])
    ok(name, last.get("status") == want, last)
    return state


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--accept-eula", action="store_true")
    p.add_argument("--url")
    p.add_argument("--code")
    p.add_argument("--mc", default="1.21.1")
    p.add_argument("--loader", default="vanilla")
    p.add_argument("--upgrade", metavar="VERSION", help="essaie aussi un changement de version du monde")
    p.add_argument("--part", choices=("tout", "restauration", "arret"), default="tout",
                   help="les deux parties peuvent tourner en même temps")
    p.add_argument("--java", metavar="DOSSIER", help="garde Java ici d'un essai à l'autre (sans Docker)")
    p.add_argument("--hold", type=int, default=0, help=argparse.SUPPRESS)
    args = p.parse_args()
    if not args.accept_eula:
        p.error("ajoute --accept-eula après avoir lu https://aka.ms/MinecraftEULA")

    tmp, native = tempfile.mkdtemp(prefix="panel-e2e-"), None
    try:
        if not args.url:
            shift = 1 if args.part == "arret" else 0
            native = Native(tmp, shift, args.java)
            args.url = "http://127.0.0.1:%d" % (18080 + shift)
        wait_up(args.url)
        if native:
            args.code = re.search(r"Code d'installation : (\S+)", native.text()).group(1)
        run(args, native)
        print("\n%d contrôles réussis" % len(CHECKS))
    except BaseException:
        if native:
            print("\n--- journal du panneau ---\n" + native.text()[-6000:])
        raise
    finally:
        if native and native.proc.poll() is None:
            native.stop()
        shutil.rmtree(tmp, ignore_errors=True)


def run(args, native):
    anon, api, friend = Client(args.url), Client(args.url), Client(args.url)

    # -- installation et comptes ---------------------------------------------- #
    ok("page d'installation proposée", "Code d'installation" in anon("/")[1])
    ok("API fermée sans compte", anon("/api/state")[0] == 401)
    first = {"code": "AAAA-AAAA-AAAA", "user": "essai", "password": PASSWORD, "eula": False}
    ok("mauvais code refusé", anon("/api/setup", first)[0] == 401)
    status, res = api("/api/setup", dict(first, code=args.code))
    ok("compte propriétaire créé", status == 200, res)
    ok("seconde installation refusée", anon("/api/setup", dict(first, code=args.code))[0] == 409)
    s = api("/api/state")[1]
    ok("propriétaire connecté, aucun monde", s["role"] == "owner" and s["worlds"] == [] and not s["eula"], s)
    ok("requête sans jeton CSRF refusée", api("/api/eula", {"accept": True}, csrf=False)[0] == 403)
    ok("compte membre créé", api("/api/accounts", {"op": "add", "name": "ami", "password": PASSWORD, "role": "member"})[0] == 200)
    ok("membre connecté", friend("/api/login", {"user": "ami", "password": PASSWORD})[0] == 200)
    ok("membre : comptes interdits", friend("/api/accounts")[0] == 403)

    # -- monde ---------------------------------------------------------------- #
    blank = {"loader": args.loader, "mc": args.mc, "name": "Essai"}
    ok("membre : création interdite", friend("/api/modpacks/blank", blank)[0] == 403)
    token = api("/api/modpacks/blank", blank)[1]["token"]
    create = {"token": token, "id": "essai", "name": "Essai", "ram": 2, "loader": args.loader, "mc": args.mc,
              "start_after": True}
    status, res = api("/api/modpacks/create", create)
    if status == 200:
        _, last = finished(api)
        ok("pas de monde sans accord sur la licence", last["status"] != "done" and "licence" in last["reason"], last)
        tid = last["id"]
        api("/api/queue", {"op": "remove", "id": tid})
    else:
        ok("pas de monde sans accord sur la licence", "licence" in res["error"], res)
    ok("licence acceptée", api("/api/eula", {"accept": True})[0] == 200)
    s = do(api, "monde créé et lancé", create, "/api/modpacks/create")
    ok("le monde tourne", (s["running"] or {}).get("id") == "essai", s["running"])

    def cmd(text, who=api):
        return who("/api/console", {"world": "essai", "cmd": text})
    ok("console : list", "players online" in cmd("list")[1].get("output", ""), cmd("list"))
    cmd("say Lina[/203.0.113.7:51234] logged in")
    time.sleep(1)
    text = api("/api/console?world=essai")[1].get("data", "")
    ok("adresses des joueurs masquées, même pour le propriétaire", "adresse masquée" in text and "203.0.113" not in text)
    ok("membre : console limitée", cmd("list", friend)[0] == 200 and cmd("op essai", friend)[0] == 403)

    # -- sauvegarde et restauration -------------------------------------------- #
    cmd("scoreboard objectives add avant dummy")
    if args.part != "arret":
        restoring(api, friend, cmd)
    if args.upgrade:
        upgrading(api, args.upgrade)
        return
    if args.hold:
        print("en attente, %d s" % args.hold, flush=True)
        time.sleep(args.hold)

    # -- arrêt et reprise ------------------------------------------------------- #
    if args.part == "restauration" or not native:
        do(api, "arrêt du monde", {"world": "essai", "action": "stop", "warn": 0})
        return
    world_log = Path(native.env["PANEL_DATA"]) / "worlds" / "essai" / "logs" / "latest.log"
    ok("arrêt du panneau sans erreur", native.stop() == 0, native.text()[-1500:])
    ok("le monde a été enregistré avant l'arrêt", "All dimensions are saved" in world_log.read_text())
    ok("aucun serveur Java oublié", not subprocess.run(["pgrep", "-f", "panel-e2e-.*server.jar"], capture_output=True).stdout)
    native.start()
    wait_up(args.url)
    ok("pas de nouveau code après la première installation", "Code d'installation" not in native.text())
    s = api("/api/state")[1]
    ok("session et monde retrouvés", s["user"] == "essai" and [w["id"] for w in s["worlds"]] == ["essai"], s)
    ok("le monde est en veille", ((s["guard"].get("asleep") or {}).get("world") == "essai"), s["guard"])
    do(api, "archivage et libération du disque", {"world": "essai", "action": "archive", "warn": 0})
    ok("dossier du monde retiré", not world_log.exists())
    s = do(api, "monde rechargé depuis l'archive et lancé", {"world": "essai", "action": "switch", "warn": 0})
    ok("le repère est toujours là", "avant" in cmd("scoreboard objectives list")[1].get("output", ""))
    do(api, "arrêt du monde", {"world": "essai", "action": "stop", "warn": 0})


def upgrading(api, mc):
    s = do(api, "changement de version", {"world": "essai", "action": "upgrade", "name": "Essai neuf", "mc": mc,
                                          "loader": "vanilla", "start_after": True, "skip": []}, limit=2400)
    now = s["running"] or {}
    ok("le nouveau monde tourne en " + mc, now.get("id") not in (None, "essai") and mc in now.get("loader", ""), now)
    out = api("/api/console", {"world": now["id"], "cmd": "scoreboard objectives list"})[1].get("output", "")
    ok("le contenu a suivi", "avant" in out, out)
    ok("l'ancien monde est gardé", any(w["id"] == "essai" and w["exists"] for w in s["worlds"]))
    do(api, "arrêt du monde", {"world": now["id"], "action": "stop", "warn": 0})


def restoring(api, friend, cmd):
    do(friend, "sauvegarde par un membre", {"world": "essai", "action": "backup"})
    items = api("/api/backups?world=essai")[1]["backups"]
    ok("une archive existe", len(items) == 1 and items[0]["size"] > 1000, items)
    do(api, "archive relue et vérifiée", {"world": "essai", "action": "verify", "archive": items[0]["name"]})
    cmd("scoreboard objectives add apres dummy")
    ok("les deux repères sont dans le monde", all(x in cmd("scoreboard objectives list")[1]["output"] for x in ("avant", "apres")))
    do(api, "restauration", {"world": "essai", "action": "restore", "archive": items[0]["name"], "warn": 0,
                             "make_backup": False, "start_after": True})
    out = cmd("scoreboard objectives list")[1].get("output", "")
    ok("retour à l'état sauvegardé", "avant" in out and "apres" not in out, out)


if __name__ == "__main__":
    main()
