#!/usr/bin/env python3
"""Essais plus longs, lancés à la main dans la CI (.github/workflows/essais-reels.yml).

    python3 tests/real.py modpack --accept-eula --url http://localhost:8080 --code XXXX --source LIEN --mods 300
    python3 tests/real.py sso --url http://localhost:18080 --user lina --password ... --role owner

--accept-eula veut dire que TU acceptes la licence de Minecraft : https://aka.ms/MinecraftEULA
"""
import argparse
import html
import http.cookiejar
import re
import urllib.error
import urllib.parse
import urllib.request

from e2e import CHECKS, PASSWORD, Client, do, finished, ok, wait_up


def modpack(args):
    if not args.accept_eula:
        raise SystemExit("ajoute --accept-eula après avoir lu https://aka.ms/MinecraftEULA")
    api = Client(args.url)
    wait_up(args.url)
    status, res = api("/api/setup", {"code": args.code, "user": "essai", "password": PASSWORD, "eula": True})
    ok("compte créé, licence acceptée", status == 200, res)
    do(api, "modpack récupéré et analysé", {"source": args.source}, "/api/modpacks/fetch", limit=1800)
    pack = api("/api/modpacks")[1]["staged"][0]
    print("     %s %s, %s %s" % (pack.get("name"), pack.get("version"), pack.get("loader"), pack.get("mc")))
    s = do(api, "monde créé et lancé", {"token": pack["token"], "id": "gros", "name": "Gros modpack", "ram": args.ram,
                                        "loader": pack["loader"], "mc": pack["mc"], "start_after": True},
           "/api/modpacks/create", limit=3600)
    ok("le monde tourne", (s["running"] or {}).get("id") == "gros", s["running"])
    mods = api("/api/mods?world=gros")[1].get("mods") or []
    on = sum(bool(m.get("enabled")) for m in mods)
    print("     %d mods actifs, monde de %.1f Go" % (on, s["running"]["size"] / 2 ** 30))
    ok("au moins %d mods actifs" % args.mods, on >= args.mods, on)
    ok("console : list", "players online" in api("/api/console", {"world": "gros", "cmd": "list"})[1].get("output", ""))
    do(api, "sauvegarde", {"world": "gros", "action": "backup-full"}, limit=1800)
    item = api("/api/backups?world=gros")[1]["backups"][0]
    print("     archive de %.2f Go" % (item["size"] / 2 ** 30))
    do(api, "restauration et relance", {"world": "gros", "action": "restore", "archive": item["name"], "warn": 0,
                                        "make_backup": False, "start_after": True}, limit=3600)
    do(api, "arrêt du monde", {"world": "gros", "action": "stop", "warn": 0})


def sso(args):
    """Le parcours d'un navigateur : panneau, formulaire du fournisseur, retour au panneau."""
    wait_up(args.url)
    api = Client(args.url)
    # essai en http sur localhost : le fournisseur marque quand même ses cookies « Secure »
    api.jar = http.cookiejar.CookieJar(http.cookiejar.DefaultCookiePolicy(secure_protocols=("http", "https")))
    api.open = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                           urllib.request.HTTPCookieProcessor(api.jar)).open
    with api.open(args.url + "/oidc/login", timeout=60) as r:
        page = r.read().decode()
    form = html.unescape(re.search(r'<form[^>]*action="([^"]+)"', page).group(1))
    ok("formulaire du fournisseur affiché", not form.startswith(args.url), form)
    data = urllib.parse.urlencode({"username": args.user, "password": args.password}).encode()
    try:
        with api.open(form, data, timeout=60) as r:
            r.read()
    except urllib.error.HTTPError as exc:
        exc.read()
    status, s = api("/api/state")
    if args.role == "refus":
        ok("compte hors des groupes refusé", status == 401, s)
        return
    ok("connecté avec le rôle %s" % args.role, status == 200 and s["role"] == args.role and s["sso"], s)
    ok("nom repris du fournisseur", s["user"] == args.user, s["user"])
    ok("déconnexion", api("/api/logout", {})[0] == 200 and api("/api/state")[0] == 401)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("quoi", choices=("modpack", "sso"))
    p.add_argument("--url", required=True)
    p.add_argument("--accept-eula", action="store_true")
    p.add_argument("--code")
    p.add_argument("--source")
    p.add_argument("--mods", type=int, default=200)
    p.add_argument("--ram", type=int, default=8)
    p.add_argument("--user")
    p.add_argument("--password")
    p.add_argument("--role")
    a = p.parse_args()
    {"modpack": modpack, "sso": sso}[a.quoi](a)
    print("\n%d contrôles réussis" % len(CHECKS))
