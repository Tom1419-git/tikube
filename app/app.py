#!/usr/bin/env python3
"""Interface web de gestion de serveurs Minecraft Java. Projet indépendant, non officiel."""
import fcntl
import getpass
import hmac
import ipaddress
import json
import os
import re
import secrets
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import accounts
import applog
import config
import insights as ins
import mcengine as eng
import clientpack
import worldzip
import lifecycle
import modpacks as packs
import mods as modman
import oidc
import saves
import scheduler
import taskqueue as tq
import tasks
import guard
import players as roster
import redact
import diskwatch

STATIC = Path(__file__).resolve().parent / "static"
MAX_JSON = 1024 ** 2        # corps d'une requête ordinaire ; les envois de fichiers ont leurs propres limites

# Console des membres : uniquement ces commandes. Liste d'autorisations et non d'interdictions,
# car « execute run op … », « minecraft:op » ou un mod de permissions contourneraient un filtre.
OPEN_COMMANDS = {"list", "say", "save-all", "time", "weather", "tps"}
# Ce qu'un membre peut demander. Tout le reste, y compris une action ajoutée plus tard, demande un administrateur.
MEMBER_ACTIONS = {"start", "stop", "backup", "switch", "sleep", "unsleep", "clientpack"}
MEMBER_POSTS = {"/api/action", "/api/console", "/api/queue", "/api/disk", "/api/job/cancel", "/api/account/password"}
ADMIN_GETS = {"/api/modpacks", "/api/upgrade", "/api/upgrade/mods", "/api/upgrade/report", "/api/worldzip",
              "/api/worldzip/file", "/api/mods/search", "/api/regulars", "/api/admin/presence", "/api/admin/logs",
              "/api/admin/audit"}
OWNER_POSTS = {"/api/accounts", "/api/eula"}
ADMIN_ONLY = "réservé aux administrateurs"
OWNER_ONLY = "réservé au propriétaire"
# Les adresses des joueurs et des visiteurs ne s'affichent jamais dans la page
IP_PATHS = ("/api/console", "/api/admin/")


def console_allowed(admin, command):
    words = command.strip().lstrip("/").split()
    return admin or bool(words) and words[0].lower() in OPEN_COMMANDS


def transferring():
    """Un changement de version occupe tout : personne ne lance ni ne modifie rien pendant ce temps."""
    t = tq.running_task()
    return bool(t and (t["action"] == "upgrade" or (t["action"] == "create" and t["save"])))


class Server(ThreadingHTTPServer):
    """File d'attente d'acceptation large.

    Un navigateur ouvre plusieurs connexions d'un coup (page + favicon + API) et
    chaque requete passe d'abord par l'authentification. Une file de 256 (valeur
    par defaut : 5) evite que le noyau ne jette des SYN quand plusieurs onglets
    arrivent en meme temps.

    """

    daemon_threads = True
    request_queue_size = 256
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    server_version = config.UA
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 65  # une connexion keep-alive inactive ne garde pas un thread

    # -- helpers ---------------------------------------------------------- #
    def cookies(self):
        raw = self.headers.get("Cookie") or ""
        out = {}
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                out[k] = v
        return out

    def behind_proxy(self):
        """Vrai si la requête vient d'un proxy déclaré : ses en-têtes X-Forwarded-* sont alors crus, sinon jamais."""
        try:
            ip = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        ip = getattr(ip, "ipv4_mapped", None) or ip
        return any(ip in net for net in config.TRUSTED_PROXIES)

    def ip(self):
        if self.behind_proxy():
            last = (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
            try:
                return str(ipaddress.ip_address(last))
            except ValueError:
                pass
        return self.client_address[0]

    def secure(self):
        https = config.HTTPS or (self.behind_proxy() and self.headers.get("X-Forwarded-Proto") == "https")
        return "; Secure" if https else ""

    def account(self):
        """{'name', 'role', 'sso'} de la personne connectée, ou None. Relu à chaque requête."""
        return accounts.who(self.cookies().get("panel_session"))

    @property
    def admin(self):
        me = self.account()
        return bool(me) and me["role"] in ("admin", "owner")

    @property
    def owner(self):
        me = self.account()
        return bool(me) and me["role"] == "owner"

    def session_cookies(self, token, ttl):
        return ["panel_session=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax%s" % (token, ttl, self.secure()),
                "panel_csrf=%s; Path=/; Max-Age=%d; SameSite=Lax%s" % (secrets.token_urlsafe(24), ttl, self.secure())]

    def csrf_ok(self):
        cookie = self.cookies().get("panel_csrf", "")
        header = self.headers.get("X-CSRF") or ""
        if cookie and hmac.compare_digest(cookie.encode(), header.encode()):
            return True
        return False

    def security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; object-src 'none'; form-action 'self'; img-src 'self' https: data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; "
            "base-uri 'self'",
        )

    def send_json(self, data, status=200, cookies=None):
        if status >= 400 or self.path.startswith(IP_PATHS):
            data = redact.deep(data)
        body = redact.secrets(json.dumps(data, ensure_ascii=False)).encode()
        self.send_response(status)
        self.security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for c in cookies or []:
            self.send_header("Set-Cookie", c)
        self.end_headers()
        self.wfile.write(body)

    def send_text(self, text, status=200, content_type="text/html; charset=utf-8", cookies=None):
        body = text.encode() if isinstance(text, str) else text
        self.send_response(status)
        self.security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for c in cookies or []:
            self.send_header("Set-Cookie", c)
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, download_name):
        with open(path, "rb") as fh:    # ouvert une fois : un zip refait pendant l'envoi ne le mélange pas
            st = os.fstat(fh.fileno())
            self._send_open_file(fh, st.st_size, '"%x-%x"' % (st.st_mtime_ns, st.st_size), download_name)

    def _send_open_file(self, fh, size, etag, download_name):
        """Envoi avec reprise : un gros téléchargement coupé repart où il en était."""
        start, end, status = 0, size - 1, 200
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", (self.headers.get("Range") or "").strip())
        if m and (m[1] or m[2]) and self.headers.get("If-Range", etag) == etag:
            if m[1]:
                start, end = int(m[1]), min(int(m[2]) if m[2] else size - 1, size - 1)
            else:
                start = max(0, size - int(m[2]))
            if start > end:
                self.send_response(416)
                self.security_headers()
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        self.send_response(status)
        self.security_headers()
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", etag)
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % download_name.replace('"', ""))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        fh.seek(start)
        left = end - start + 1
        while left:
            chunk = fh.read(min(1048576, left))
            if not chunk:
                break
            self.wfile.write(chunk)
            left -= len(chunk)

    def redirect(self, location, cookies=None):
        self.send_response(302)
        self.security_headers()
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        for c in cookies or []:
            self.send_header("Set-Cookie", c)
        self.end_headers()

    # -- auth ------------------------------------------------------------- #
    def require_post(self, path):
        me = self.account()
        if not me:
            self.close_connection = True        # le corps d'un envoi refusé n'est pas lu
            self.send_json({"error": "connexion nécessaire"}, 401)
            return None
        if not self.csrf_ok():
            self.close_connection = True
            self.send_json({"error": "page expirée, recharge-la"}, 403)
            return None
        why = ""
        if path in OWNER_POSTS and me["role"] != "owner":
            why = OWNER_ONLY
        elif path not in MEMBER_POSTS and me["role"] == "member":
            why = ADMIN_ONLY
        if why:
            ins.audit(me["name"], "refus", "", path)
            self.close_connection = True
            self.send_json({"error": why}, 403)
            return None
        if transferring() and not (path == "/api/job/cancel" and me["role"] != "member"):
            self.close_connection = True
            self.send_json({"error": "Un monde est en préparation : tout est bloqué jusqu'à ce qu'il soit prêt."}, 409)
            return None
        return me["name"]

    # -- routes ----------------------------------------------------------- #
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/healthz":
            return self.send_json({"ok": True})
        if path in ("/login", "/login/"):
            if accounts.needs_setup() and not config.OIDC_ON:
                return self.redirect("/setup")
            return self.send_text(login_page())
        if path == "/setup":
            return self.send_text(SETUP_PAGE) if accounts.needs_setup() else self.redirect("/login")
        if path == "/entry.css":
            return self.send_text(ENTRY_CSS, content_type="text/css; charset=utf-8")
        if path.startswith("/oidc/") and config.OIDC_ON:
            return self.oidc_get(path, query)
        if path == "/favicon.ico":
            return self.send_text("", 204)
        if path in ICONS:
            data, kind = ICONS[path]
            self.send_response(200)
            self.security_headers()
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(data)
            return None

        me = self.account()
        if path.startswith("/fonts/"):
            pass            # les polices servent aussi aux pages de connexion
        elif not me:
            if path.startswith("/api/"):
                return self.send_json({"error": "connexion nécessaire"}, 401)
            return self.redirect("/login")
        elif path in ADMIN_GETS and me["role"] == "member":
            return self.send_json({"error": ADMIN_ONLY}, 403)
        user = me["name"] if me else ""

        cookies = []
        if me and not self.cookies().get("panel_csrf"):
            cookies.append("panel_csrf=%s; Path=/; Max-Age=%d; SameSite=Lax%s"
                           % (secrets.token_urlsafe(24), accounts.SESSION_TTL, self.secure()))

        if path == "/":
            return self.send_text(INDEX_PAGE, cookies=cookies)
        if path.startswith("/fonts/"):
            # polices de l'interface, servies ici car la CSP n'autorise que 'self'
            name = path[len("/fonts/"):]
            font = STATIC / "fonts" / name
            if not re.fullmatch(r"[A-Za-z0-9_.-]+\.woff2", name) or not font.is_file():
                return self.send_json({"error": "introuvable"}, 404)
            data = font.read_bytes()
            self.send_response(200)
            self.security_headers()
            self.send_header("Content-Type", "font/woff2")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=2592000, immutable")
            self.end_headers()
            self.wfile.write(data)
            return None
        if path == "/api/world-icon":
            # icône du monde si elle existe (server-icon.png, sinon world/icon.png) ;
            # 404 sinon, la page dessine alors une tuile à la place
            try:
                w = eng.world(query.get("w", [""])[0])
            except eng.JobError:
                return self.send_json({"error": "monde inconnu"}, 404)
            for name in ("server-icon.png", "world/icon.png", "icon.png"):
                icon = eng.wdir(w) / name
                try:
                    if icon.is_file() and icon.stat().st_size < 2 * 1024 * 1024:
                        data = icon.read_bytes()
                        break
                except OSError:
                    continue
            else:
                return self.send_json({"error": "pas d'icône"}, 404)
            self.send_response(200)
            self.security_headers()
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=3600")
            self.end_headers()
            self.wfile.write(data)
            return None

        if path == "/api/state":
            data = eng.state()
            data["job"] = redact.deep(data["job"])
            data["queue"] = redact.deep(tq.snapshot())
            data["settings"] = tq.settings()
            data["idle"] = tq.idle_info()
            data["guard"] = guard.info()
            data["retention"] = lifecycle.info()
            data["transfer"] = transferring()
            data["user"] = user
            data["role"] = me["role"]
            data["sso"] = me["sso"]
            data["admin"] = me["role"] != "member"
            data["owner"] = me["role"] == "owner"
            data["eula"] = eng.eula()
            data["curseforge"] = bool(packs.cf_key())
            data["notify_ready"] = bool(config.NOTIFY_URL)
            data["reserve"] = config.MIN_FREE
            data["version"] = config.VERSION
            return self.send_json(data, cookies=cookies)

        if path == "/api/admin/presence":
            try:
                days = max(1, min(90, int(query.get("days", ["7"])[0])))
                return self.send_json(ins.presence(days, query.get("world", [""])[0]))
            except Exception as exc:  # noqa: BLE001
                return self.send_json({"error": str(exc)}, 500)

        if path == "/api/admin/logs":
            try:
                return self.send_json(ins.app_logs(
                    lines=int(query.get("lines", ["300"])[0] or 300),
                    query=query.get("q", [""])[0][:120],
                    level=query.get("level", ["all"])[0]))
            except Exception as exc:  # noqa: BLE001
                return self.send_json({"error": str(exc)}, 500)

        if path == "/api/admin/audit":
            try:
                return self.send_json(ins.audit_list(
                    limit=int(query.get("limit", ["200"])[0] or 200),
                    days=int(query.get("days", ["7"])[0] or 7)))
            except Exception as exc:  # noqa: BLE001
                return self.send_json({"error": str(exc)}, 500)

        if path == "/api/regulars":
            return self.send_json({"players": packs.regulars()})

        if path == "/api/accounts":
            if me["role"] != "owner":
                return self.send_json({"error": OWNER_ONLY}, 403)
            return self.send_json({"accounts": accounts.listing(), "oidc": config.OIDC_ON})

        if path == "/api/players":
            try:
                return self.send_json(roster.listing(eng.world(query.get("world", [""])[0])))
            except Exception as exc:  # noqa: BLE001
                return self.send_json({"error": str(exc)}, 500)

        if path == "/api/disk":
            try:
                return self.send_json(diskwatch.report())
            except Exception as exc:  # noqa: BLE001
                return self.send_json({"error": str(exc)}, 500)

        if path == "/api/backups":
            try:
                wid = query.get("world", [""])[0]
                w = eng.world(wid)
                items = [dict(b, expires=lifecycle.expiry(b["name"])) for b in eng.list_backups(w)]
                return self.send_json({"world": wid, "backups": items})
            except Exception as exc:  # noqa: BLE001
                return self.send_json({"error": str(exc)}, 500)

        if path == "/api/metrics":
            try:
                minutes = max(5, min(720, int(query.get("minutes", ["60"])[0])))
                return self.send_json(eng.metrics(minutes * 60))
            except Exception as exc:  # noqa: BLE001
                return self.send_json({"error": str(exc)}, 500)

        if path == "/api/console":
            try:
                w = eng.world(query.get("world", [""])[0])
                if not eng.find_java(eng.wdir(w)):
                    return self.send_json({"error": "ce monde ne tourne pas", "running": False}, 409)
                offset = int(query.get("offset", ["0"])[0] or 0)
                data = eng.console_tail(w, offset)
                data["running"] = True
                return self.send_json(data)
            except Exception as exc:  # noqa: BLE001
                return self.send_json({"error": str(exc)}, 500)

        if path == "/api/mods":
            try:
                w = eng.world(query.get("world", [""])[0])
                return self.send_json(modman.listing(w))
            except Exception as exc:  # noqa: BLE001
                return self.send_json({"error": str(exc)}, 500)

        if path == "/api/modpacks":
            try:
                return self.send_json({
                    "staged": packs.staged_list(),
                    "saves": saves.listing(),
                    "curseforge": packs.cf_status(),
                    "free": packs.free_space(),
                    "reserve": packs.MIN_FREE_AFTER,
                    "root": str(packs.SERVERS_ROOT),
                    "java": sorted(eng.JAVA_HOMES),
                    "ram_default": packs.DEFAULT_RAM,
                    "ram_max": packs.MAX_RAM,
                    "admin": True,
                })
            except Exception as exc:  # noqa: BLE001
                return self.send_json({"error": str(exc)}, 500)

        if path == "/api/clientpack":
            try:
                wid = query.get("world", [""])[0]
                eng.world(wid)
                return self.send_json({"world": wid, "exports": clientpack.exports(wid),
                                       "curseforge": packs.cf_status()["configured"]})
            except Exception as exc:  # noqa: BLE001
                return self.send_json({"error": str(exc)}, 500)

        if path == "/api/clientpack/file":
            try:
                wid = query.get("world", [""])[0]
                fmt = query.get("format", [""])[0]
                eng.world(wid)
                if fmt not in clientpack.FORMATS:
                    return self.send_json({"error": "format inconnu"}, 400)
                f = clientpack.export_path(wid, fmt)
                if not f.exists():
                    return self.send_json({"error": "pack pas encore préparé"}, 404)
                return self.send_file(f, "%s-joueurs%s" % (wid, clientpack.FORMATS[fmt]))
            except Exception as exc:  # noqa: BLE001
                return self.send_json({"error": str(exc)}, 500)

        if path == "/api/upgrade/report":
            try:
                return self.send_json({"report": lifecycle.report(eng.world(query.get("world", [""])[0]))})
            except eng.JobError as exc:
                return self.send_json({"error": str(exc)}, 409)

        if path in ("/api/upgrade", "/api/upgrade/mods"):
            try:
                w = eng.world(query.get("world", [""])[0])
                if path == "/api/upgrade":
                    loader, mc = lifecycle.current(w)
                    return self.send_json({
                        "loader": loader, "mc": mc, "versions": lifecycle.versions(w), "days": lifecycle.KEEP_DAYS,
                        "space": lifecycle.space(w), "space_down": lifecycle.space(w, True)})
                loader = query.get("loader", [""])[0]
                if loader not in packs.LOADER_LABEL:
                    raise eng.JobError("Loader inconnu.")
                return self.send_json({"mods": lifecycle.mod_support(w, loader)})
            except (eng.JobError, modman.ModsError) as exc:
                return self.send_json({"error": str(exc)}, 409)
            except Exception as exc:  # noqa: BLE001
                return self.send_json({"error": str(exc)}, 500)

        if path in ("/api/worldzip", "/api/worldzip/file"):
            try:
                wid = query.get("world", [""])[0]
                eng.world(wid)
                meta = worldzip.info(wid)
                if path == "/api/worldzip":
                    return self.send_json({"world": wid, "zip": meta, "keep_hours": worldzip.KEEP_HOURS})
                if not meta:
                    return self.send_json({"error": "zip pas encore préparé, ou effacé depuis"}, 404)
                if not self.headers.get("Range"):
                    ins.audit(user, "telecharge_monde", wid, eng.human(meta["size"]))
                return self.send_file(worldzip.zip_path(wid), "%s_%s.zip" % (
                    wid, time.strftime("%Y%m%d-%H%M", time.localtime(meta["built"]))))
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                self.close_connection = True     # téléchargement interrompu par le navigateur
                return None
            except Exception as exc:  # noqa: BLE001
                return self.send_json({"error": str(exc)}, 500)

        if path == "/api/mods/search":
            try:
                q = query.get("q", [""])[0][:120]
                source = query.get("source", ["modrinth"])[0]
                wid = query.get("world", [""])[0]
                if wid:
                    t = modman.target(eng.world(wid))
                    t["ok"] = t["ok"] and t["loader"] in modman.CF_LOADER
                else:  # monde pas encore créé : cible donnée par le formulaire
                    t = modman.target_of(query.get("loader", [""])[0], query.get("mc", [""])[0])
                return self.send_json(modman.search_any(source, t, q))
            except Exception as exc:  # noqa: BLE001
                return self.send_json({"error": str(exc)}, 502)

        return self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            return self.send_json({"error": "requête invalide"}, 400)
        if path == "/api/mods/upload":
            return self.mods_upload()
        if path == "/api/modpacks/upload":
            return self.modpack_upload()
        if path == "/api/saves/chunk":
            return self.save_chunk()
        if length > MAX_JSON:
            self.close_connection = True
            return self.send_json({"error": "requête trop grosse"}, 413)
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            return self.send_json({"error": "requête invalide"}, 400)

        if path in ("/api/login", "/api/setup"):
            return self.enter(path, payload)

        if path == "/api/logout":
            gone = accounts.close_session(self.cookies().get("panel_session")) if self.csrf_ok() else None
            if gone:
                ins.audit(gone.get("user"), "deconnexion")
            return self.send_json({"ok": True}, cookies=[
                "panel_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax%s" % self.secure()])

        user = self.require_post(path)
        if not user:
            return None

        try:
            if path == "/api/action":
                return self.action(payload, user)
            if path == "/api/console":
                return self.console(payload, user)
            if path == "/api/queue":
                return self.queue_post(payload, user)
            if path == "/api/players":
                w = eng.world(payload.get("world"))
                op, name = str(payload.get("op", "")), str(payload.get("name", ""))[:40]
                res = roster.act(w, op, name, payload.get("reason"))
                ins.audit(user, "joueur_" + op, w["id"], name)
                return self.send_json(dict(roster.listing(w), **res))
            if path == "/api/disk":
                diskwatch.scan_async()
                return self.send_json({"ok": True})
            if path == "/api/regulars":
                return self.regulars_post(payload, user)
            if path == "/api/accounts":
                return self.accounts_post(payload, user)
            if path == "/api/account/password":
                return self.own_password(payload, user)
            if path == "/api/eula":
                if payload.get("accept") is not True:
                    raise eng.JobError("coche la case pour accepter la licence")
                eng.accept_eula(user)
                ins.audit(user, "eula_acceptee")
                return self.send_json({"eula": eng.eula()})
            if path == "/api/settings":
                res = tq.set_settings(payload)
                ins.audit(user, "reglages", "", json.dumps(res, ensure_ascii=False))
                return self.send_json(res)
            if path == "/api/job/cancel":
                return self.cancel_job(payload, user)
            if path == "/api/mods/check":
                return self.send_json(modman.check_updates(payload.get("world"),
                                                           bool(payload.get("force"))))
            if path == "/api/mods/toggle":
                res = modman.set_enabled(payload.get("world"), str(payload.get("file", "")),
                                         bool(payload.get("enabled")))
                ins.audit(user, "mod_active" if res.get("enabled") else "mod_desactive",
                          payload.get("world"), str(payload.get("file", "")))
                return self.send_json(res)
            if path == "/api/mods/delete":
                res = modman.delete_mod(payload.get("world"), str(payload.get("file", "")))
                ins.audit(user, "mod_supprime", payload.get("world"),
                          str(payload.get("file", "")))
                return self.send_json(res)
            if path == "/api/mods/install":
                source = "curseforge" if payload.get("source") == "curseforge" else "modrinth"
                res = modman.install_any(payload.get("world"), source,
                                         str(payload.get("project_id", "")))
                ins.audit(user, "mod_installe", payload.get("world"),
                          str(res.get("file") or payload.get("project_id", "")))
                return self.send_json(res)
            if path == "/api/mods/update":
                res = modman.update_mod(payload.get("world"), str(payload.get("file", "")))
                ins.audit(user, "mod_maj", payload.get("world"),
                          "%s -> %s" % (payload.get("file", ""), res.get("to") or res.get("version") or "?"))
                return self.send_json(res)
            if path == "/api/saves/begin":
                return self.send_json(saves.begin(payload.get("name"), payload.get("size"), payload.get("stamp"), user))
            if path == "/api/saves/drop":
                saves.drop(payload.get("token"))
                return self.send_json({"ok": True})
            if path.startswith("/api/modpacks/"):
                return self.modpacks_post(path, payload, user)
            if path == "/api/mods/update_all":
                res = modman.update_all(payload.get("world"))
                ins.audit(user, "mods_maj_tous", payload.get("world"),
                          "%d maj, %d echecs" % (len(res.get("updated") or []),
                                                 len(res.get("failed") or [])))
                return self.send_json(res)
        except eng.JobError as exc:
            return self.send_json({"error": str(exc)}, 409)
        except Exception as exc:  # noqa: BLE001
            return self.send_json({"error": str(exc)}, 500)
        return self.send_json({"error": "not found"}, 404)

    # -- entrée : installation, connexion, SSO ------------------------------ #
    def enter(self, path, payload):
        ip = self.ip()
        if accounts.blocked(ip):
            return self.send_json({"error": "Trop d'essais. Attends dix minutes."}, 429)
        name, password = str(payload.get("user") or "").strip()[:80], str(payload.get("password") or "")[:200]
        note = ""
        try:
            if path == "/api/setup":
                accounts.create_first(payload.get("code"), name, password)
                if payload.get("eula") is True:
                    eng.accept_eula(name)
                    ins.audit(name, "eula_acceptee")
                player = str(payload.get("player") or "").strip()
                if player:
                    try:
                        self.add_regular(player, True)
                    except eng.JobError as exc:     # le compte est créé : ce n'est pas une raison d'échouer
                        note = "%s Tu pourras l'ajouter plus tard dans « Réglages »." % exc
            else:
                name = accounts.verify(name, password)
                if not name:
                    raise PermissionError("Nom ou mot de passe incorrect.")
        except PermissionError as exc:
            accounts.failed(ip)
            time.sleep(0.5)
            return self.send_json({"error": str(exc)}, 401)
        except eng.JobError as exc:
            return self.send_json({"error": str(exc)}, 409)
        accounts.succeeded(ip)
        token, ttl = accounts.open_session(name)
        ins.audit(name, "connexion", "", "depuis %s" % ip)
        return self.send_json({"ok": True, "note": note}, cookies=self.session_cookies(token, ttl))

    def oidc_get(self, path, query):
        flow = "panel_oidc=%s; Path=/oidc/; Max-Age=%d; HttpOnly; SameSite=Lax" + self.secure()
        try:
            if path == "/oidc/login":
                url, state = oidc.begin()
                return self.redirect(url, cookies=[flow % (state, oidc.TTL)])
            if path == "/oidc/callback":
                name, role = oidc.finish(query, self.cookies().get("panel_oidc", ""))
                if accounts.has(name):          # un compte local porte déjà ce nom : ne pas les confondre dans l'audit
                    name += " (SSO)"
                token, ttl = accounts.open_session(name, role)
                ins.audit(name, "connexion", "", "SSO, depuis %s" % self.ip())
                return self.redirect("/", cookies=self.session_cookies(token, ttl) + [flow % ("", 0)])
        except (eng.JobError, PermissionError) as exc:
            print("connexion SSO refusée : %s" % exc, flush=True)
            return self.send_text(login_page(str(exc)), 403)
        return self.send_json({"error": "introuvable"}, 404)

    # -- comptes et joueurs habituels --------------------------------------- #
    def own_password(self, payload, user):
        if self.account()["sso"]:
            raise eng.JobError("Ton mot de passe se change chez ton fournisseur SSO.")
        ip = self.ip()
        if accounts.blocked(ip):
            return self.send_json({"error": "Trop d'essais. Attends dix minutes."}, 429)
        if not accounts.verify(user, payload.get("old")):
            accounts.failed(ip)
            raise eng.JobError("L'ancien mot de passe n'est pas le bon.")
        accounts.set_password(user, payload.get("new"))
        ins.audit(user, "mot_de_passe")
        token, ttl = accounts.open_session(user)        # les autres sessions sont fermées, celle-ci continue
        return self.send_json({"ok": True}, cookies=self.session_cookies(token, ttl))

    def accounts_post(self, payload, user):
        op, name = payload.get("op"), str(payload.get("name") or "").strip()
        if op == "add":
            accounts.add(name, payload.get("password"), payload.get("role"))
        elif op == "role":
            accounts.set_role(name, payload.get("role"))
        elif op == "password":
            accounts.set_password(name, payload.get("password"))
        elif op == "remove":
            accounts.remove(name)
        else:
            raise eng.JobError("opération inconnue")
        ins.audit(user, "compte_" + op, "", "%s %s" % (name, payload.get("role") or ""))
        return self.send_json({"accounts": accounts.listing()})

    @staticmethod
    def add_regular(name, op):
        if not re.fullmatch(r"[A-Za-z0-9_]{2,16}", name):
            raise eng.JobError("Pseudo Minecraft invalide : 2 à 16 lettres, chiffres ou _.")
        uid, real = roster.profile(name)
        eng.write_json(packs.REGULARS_FILE, [x for x in packs.regulars() if x["uuid"] != uid]
                       + [{"uuid": uid, "name": real, "op": bool(op)}])

    def regulars_post(self, payload, user):
        name = str(payload.get("name") or "").strip()
        if payload.get("op") == "add":
            self.add_regular(name, payload.get("operator"))
        elif payload.get("op") == "remove":
            eng.write_json(packs.REGULARS_FILE, [x for x in packs.regulars() if x["name"].lower() != name.lower()])
        else:
            raise eng.JobError("opération inconnue")
        ins.audit(user, "habitue_" + payload["op"], "", name)
        return self.send_json({"players": packs.regulars()})

    # -- actions ---------------------------------------------------------- #
    def action(self, payload, user=None):
        """Place l'action dans la file. Une action refusée est notée comme telle dans l'audit."""
        wid, act = payload.get("world"), payload.get("action")
        try:
            return self._action(wid, act, payload, user)
        except eng.JobError as exc:
            ins.audit(user, "refus_%s" % (act or "?"), wid, str(exc))
            raise

    def enqueue(self, new, user, action, wid, detail=""):
        res = tq.add(new)
        if not res["duplicate"]:
            at = new[0]["at"]
            if at:
                detail = ("programmé pour le " + time.strftime("%d/%m %H:%M", time.localtime(at))
                          + (" · " + detail if detail else ""))
            ins.audit(user, action, wid, detail)
        return self.send_json(res)

    def _action(self, wid, act, payload, user):
        if not self.admin and (act not in MEMBER_ACTIONS or act == "switch" and (
                payload.get("archive_worlds") or payload.get("reload"))):
            raise eng.JobError(ADMIN_ONLY)
        if act == "put_back":       # monde retiré : il n'est plus au catalogue
            lifecycle.put_back(wid)
            ins.audit(user, act, wid)
            return self.send_json({"ok": True})
        w = eng.world(wid)
        label = w.get("name", wid)
        if act == "kill":       # l'arrêt forcé reste immédiat, hors file
            ins.audit(user, act, wid)
            eng.kill_world(w)
            return self.send_json({"ok": True})

        if act == "keep_old":
            lifecycle.keep(wid)
            ins.audit(user, act, wid)
            return self.send_json({"ok": True})

        if act in ("sleep", "unsleep"):     # simple autorisation, rien à exécuter
            if act == "sleep":
                if not eng.wdir(w).exists():
                    raise eng.JobError("Ce monde n'est pas chargé sur le serveur.")
                eng.refuse_incomplete(w)
                if eng.running_worlds():
                    raise eng.JobError("Un monde tourne : arrête-le d'abord.")
                guard.sleep(wid)
            else:
                guard.unsleep(wid)
            ins.audit(user, "veille" if act == "sleep" else "fin_veille", wid)
            return self.send_json({"ok": True})

        at = tq.parse_at(payload.get("at"))
        try:
            warn = int(payload.get("warn", tq.settings()["warn_minutes"]))
        except (TypeError, ValueError):
            raise eng.JobError("préavis invalide")
        warn = max(0, min(15, warn))
        detail = ""

        if act == "switch":
            new = self.plan_switch(w, payload, user, at, warn)
            return self.enqueue(new, user, act, wid, "%d étape(s)" % len(new))

        if act == "start":
            title, params = "Démarrage de %s" % label, {"warn": warn}
        elif act == "stop":
            title, params = "Arrêt de %s" % label, {"warn": warn, "sleep": bool(payload.get("sleep"))}
        elif act == "backup":
            full = bool(payload.get("full", False))
            title = ("Sauvegarde complète de %s" if full else "Sauvegarde de %s") % label
            params = {"full": full}
        elif act == "restore":
            archive = str(payload.get("archive") or "")
            if archive:
                eng.validate_archive(w, archive)
            title = "Restauration de %s" % label
            params = {"archive": archive, "make_backup": bool(payload.get("make_backup", True)),
                      "start_after": bool(payload.get("start_after", True)), "warn": warn}
            detail = archive or "dernière archive"
        elif act == "verify":
            archive = str(payload.get("archive") or "")
            eng.validate_archive(w, archive)
            title, params = "Vérification de %s" % archive, {"archive": archive}
            detail = archive
        elif act == "copy":
            new_id = str(payload.get("new_id", "")).strip().lower()
            title = "Copie de %s" % label
            params = {"new_id": new_id, "new_name": str(payload.get("new_name", "")).strip()[:60] or new_id}
            detail = new_id
        elif act == "clientpack":
            fmt = "curseforge" if payload.get("format") == "curseforge" else "mrpack"
            title, params = "Pack joueurs de %s (%s)" % (label, fmt), {"format": fmt}
        elif act == "upgrade":
            loader, mc = lifecycle.check_target(w, payload.get("loader"), payload.get("mc"))
            packs.resolve_loader_version(loader, mc)    # refus immédiat si le loader n'existe pas encore pour cette version
            skip = payload.get("skip") if isinstance(payload.get("skip"), list) else []
            title = "Passage de %s en %s %s" % (label, packs.LOADER_LABEL[loader], mc)
            params = {"loader": loader, "mc": mc, "name": str(payload.get("name") or "").strip()[:60],
                      "skip": sorted(str(x)[:200] for x in skip[:500]), "warn": warn,
                      "start_after": bool(payload.get("start_after"))}
            detail = "%s %s" % (loader, mc)
        elif act == "worldzip":
            title, params = "Zip à télécharger de %s" % label, {}
        elif act == "archive":
            title, params = "Archivage de %s et libération du disque" % label, {"warn": warn}
        elif act == "remove":
            if str(payload.get("confirm", "")).strip().upper() != "SUPPRIMER":
                raise eng.JobError("confirmation invalide : tape SUPPRIMER")
            title, params = "Suppression de %s" % label, {"delete_files": bool(payload.get("delete_files"))}
            detail = "dossier supprimé aussi" if params["delete_files"] else ""
        else:
            raise eng.JobError("action inconnue : %s" % act)
        return self.enqueue([tq.make(act, wid, title, params, user, at)], user, act, wid, detail)

    def plan_switch(self, w, payload, user, at, warn):
        """« Passer à ce monde » : met les autres à l'abri, charge celui-ci, le lance."""
        wid, label = w["id"], w.get("name", w["id"])
        names = payload.get("archive_worlds")
        names = [str(x) for x in names] if isinstance(names, list) else []
        others = [eng.world(x) for x in dict.fromkeys(names) if x != wid]
        others = [o for o in others if eng.wdir(o).exists()]
        reload_ = bool(payload.get("reload")) or not eng.wdir(w).exists() or eng.is_incomplete(wid)
        chain = "switch-" + secrets.token_hex(3)
        new = []

        def step(act, world, title, params):
            new.append(tq.make(act, world, title, params, user, at, chain))

        for o in others:
            eng.refuse_incomplete(o)
            step("archive", o["id"], "Archivage de %s et libération du disque" % o.get("name"), {"warn": warn})
        for o, _ in eng.running_worlds():       # le monde quitté est toujours sauvegardé
            if o["id"] != wid and o["id"] not in names:
                step("stop", o["id"], "Arrêt de %s" % o.get("name"), {"warn": warn})
                step("backup", o["id"], "Sauvegarde de %s" % o.get("name"), {"full": False})
        if reload_:
            last = tasks.latest_archive(w)
            room = eng.free_bytes(packs.SERVERS_ROOT.parent) + sum(eng.du_bytes(eng.wdir(o)) for o in others)
            if eng.wdir(w).exists():
                room += eng.du_bytes(eng.wdir(w))
            need = int(last["size"] * 1.45)
            if room < need:
                raise eng.JobError("Espace insuffisant pour charger %s : %s disponibles, %s nécessaires. "
                                   "Coche un monde de plus à archiver." % (label, eng.human(room), eng.human(need)))
            step("restore", wid, "Restauration de %s" % label,
                 {"archive": "", "make_backup": True, "start_after": False, "warn": warn})
        step("start", wid, "Démarrage de %s" % label, {"warn": warn})
        return new

    def queue_post(self, payload, user):
        op, tid = payload.get("op"), str(payload.get("id", ""))
        old = tq.find(tid)
        if not self.admin and (not old or old["user"] != user or op in ("up", "down")):
            raise eng.JobError("un membre ne gère que ses propres opérations")
        if op == "remove":
            gone = tq.remove(tid)
            ins.audit(user, "file_retrait", gone[0]["world"], ", ".join(t["title"] for t in gone))
        elif op in ("up", "down"):
            tq.move(tid, 1 if op == "down" else -1)
        elif op in ("resume", "retry"):
            t = tq.resume(tid) if op == "resume" else tq.retry(tid)
            ins.audit(user, "file_reprise", t["world"], t["title"])
        else:
            raise eng.JobError("opération inconnue")
        return self.send_json(tq.snapshot())

    def console(self, payload, user=None):
        w = eng.world(payload.get("world"))
        command = " ".join(str(payload.get("cmd", "")).splitlines()).strip()
        if not command:
            raise eng.JobError("commande vide")
        if len(command) > 500:
            raise eng.JobError("commande trop longue")
        if not console_allowed(self.admin, command):
            ins.audit(user, "refus_console", w.get("id"), command)
            return self.send_json({"error": "commande réservée aux administrateurs. Autorisées : "
                                   + ", ".join(sorted(OPEN_COMMANDS))}, 403)
        if not eng.find_java(eng.wdir(w)):
            raise eng.JobError("ce monde ne tourne pas")
        ins.audit(user, "console", w.get("id"), command)
        try:
            return self.send_json(eng.console_command(w, command))
        except eng.RconError as exc:
            raise eng.JobError("console : %s" % exc)

    def cancel_job(self, payload, user=None):
        job = eng.JOBS.get(payload.get("id"))
        if not job or job.status != "running":
            raise eng.JobError("job inactif")
        if not self.admin and (tq.running_task() or {}).get("user") != user:
            raise eng.JobError("un membre n'annule que ses propres opérations")
        ins.audit(user, "annulation", job.world, job.title)
        job.cancel()
        return self.send_json({"ok": True})

    # -- mods -------------------------------------------------------------- #
    def mods_upload(self):
        """Corps brut = contenu du .jar (nom dans ?name=), pas de multipart."""
        user = self.require_post("/api/mods/upload")
        if not user:
            return None
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return self.send_json({"error": "fichier vide"}, 400)
        if length > modman.MAX_UPLOAD:
            self.close_connection = True
            return self.send_json(
                {"error": "fichier trop gros (max %d Mo)" % (modman.MAX_UPLOAD // 1048576)}, 413)
        query = parse_qs(urlparse(self.path).query)
        try:
            w = eng.world(query.get("world", [""])[0])
            data = self.rfile.read(length)
            res = modman.save_upload(w, query.get("name", [""])[0], data)
        except modman.ModsError as exc:
            return self.send_json({"error": str(exc)}, 409)
        except Exception as exc:  # noqa: BLE001
            return self.send_json({"error": str(exc)}, 500)
        ins.audit(user, "mod_depose", w["id"], query.get("name", [""])[0][:120])
        return self.send_json(res)

    # -- modpacks ---------------------------------------------------------- #
    def modpack_upload(self):
        """Corps brut = archive .zip / .mrpack (nom dans ?name=), écrite en flux sur le disque."""
        user = self.require_post("/api/modpacks/upload")
        if not user:
            return None
        length = int(self.headers.get("Content-Length") or 0)
        name = parse_qs(urlparse(self.path).query).get("name", [""])[0]
        if length > packs.MAX_ARCHIVE:
            self.close_connection = True
            return self.send_json({"error": "archive trop grosse (max %s)" % eng.human(packs.MAX_ARCHIVE)}, 413)
        try:
            res = packs.receive_upload(self.rfile, length, name)
        except eng.JobError as exc:
            self.close_connection = True
            return self.send_json({"error": str(exc)}, 409)
        except Exception as exc:  # noqa: BLE001
            self.close_connection = True
            return self.send_json({"error": str(exc)}, 500)
        ins.audit(user, "modpack_depose", "", "%s (%s)" % (name, res.get("name")))
        return self.send_json(res)

    def save_chunk(self):
        """Corps brut = un morceau du zip de la save, à la position ?offset=."""
        user = self.require_post("/api/saves/chunk")
        if not user:
            return None
        q = parse_qs(urlparse(self.path).query)
        length = int(self.headers.get("Content-Length") or 0)
        try:
            if length > saves.CHUNK:
                raise eng.JobError("morceau trop gros")
            res = saves.chunk(q.get("token", [""])[0], int(q.get("offset", ["0"])[0]), self.rfile, length)
        except (eng.JobError, ValueError) as exc:
            self.close_connection = True
            return self.send_json({"error": str(exc)}, 409)
        except Exception as exc:  # noqa: BLE001
            self.close_connection = True
            return self.send_json({"error": str(exc)}, 500)
        if res.get("ready"):
            ins.audit(user, "save_deposee", "", "%s (%s)" % (res["name"], res["mc"]))
        return self.send_json(res)

    def modpacks_post(self, path, payload, user):
        if path == "/api/modpacks/fetch":
            source = str(payload.get("source", "")).strip()[:300]
            if not source:
                raise eng.JobError("colle un lien ou un code")
            packs.classify(source)  # erreur immédiate si le texte n'est pas reconnu
            return self.enqueue([tq.make("fetch", None, "Récupération du modpack", {"source": source}, user)],
                                user, "modpack_recupere", "", source)
        if path == "/api/modpacks/blank":
            return self.send_json(packs.blank(payload.get("loader"), payload.get("mc"), payload.get("name")))
        if path == "/api/modpacks/reanalyse":
            return self.send_json(packs.reanalyse(str(payload.get("token", ""))))
        if path == "/api/modpacks/drop":
            return self.send_json(packs.drop_staged(str(payload.get("token", ""))))
        if path == "/api/modpacks/create":
            token = str(payload.get("token", ""))
            a = packs.staged(token)
            wid = packs.validate_new_id(payload.get("id"))
            opts = {k: payload.get(k) for k in ("name", "ram", "loader", "mc", "loader_version", "motd",
                                                "difficulty", "seed", "copy_access", "start_after", "java", "save", "save_owner")}
            if opts["save"]:        # un refus se voit tout de suite, pas après l'installation
                saves.plan(opts["save"], opts.get("mc") or a.get("mc"))
            picks = payload.get("mods") if isinstance(payload.get("mods"), list) else []
            opts["mods"] = [{"source": "curseforge" if m.get("source") == "curseforge" else "modrinth",
                             "id": str(m.get("id") or "")[:64], "title": str(m.get("title") or "")[:120]}
                            for m in picks[:150] if isinstance(m, dict) and m.get("id")]
            opts["id"] = wid
            opts["name"] = str(opts.get("name") or "")[:60]
            params = {"token": token, "opts": opts, "warn": tq.settings()["warn_minutes"]}
            return self.enqueue([tq.make("create", wid, "Création du monde %s" % (opts["name"] or wid),
                                         params, user)],
                                user, "monde_cree", wid, "%s %s" % (a.get("name"), a.get("version") or ""))
        if path == "/api/modpacks/cfkey":
            res = packs.set_cf_key(payload.get("key"))
            redact.forget()
            ins.audit(user, "cle_curseforge", "", "enregistrée" if payload.get("key") else "retirée")
            return self.send_json(res)
        return self.send_json({"error": "not found"}, 404)

    def log_request(self, code="-", size="-"):
        """La page interroge l'état toutes les quelques secondes : seuls les envois et les refus sont journalisés."""
        if self.command != "GET" or not str(getattr(code, "value", code)).startswith(("2", "3")):
            super().log_request(code, size)

    def log_message(self, fmt, *args):
        line = re.sub(r"(/oidc/callback)\?\S*", r"\1", fmt % args)       # code de connexion : jamais dans un journal
        line = re.sub(r"(token=)[0-9a-f]+", r"\1…", line)
        sys.stderr.write("%s - %s\n" % (self.ip(), line.encode("unicode_escape", "replace").decode()
                                        if any(ord(c) < 32 for c in line) else line))

    def log_error(self, fmt, *args):
        # une connexion keep-alive fermee par le timeout est normale
        if "timed out" in (fmt % args):
            return
        super().log_error(fmt, *args)


# --------------------------------------------------------------------------- #
# pages
# --------------------------------------------------------------------------- #
def static_page(name):
    return (STATIC / name).read_text(encoding="utf-8").replace("{{NAME}}", config.NAME)


INDEX_PAGE = static_page("index.html")
SETUP_PAGE = static_page("setup.html").replace("{{PASSWORD_MIN}}", str(accounts.PASSWORD_MIN))


ICONS = {"/icon.svg": ((STATIC / "icon.svg").read_bytes(), "image/svg+xml"),
         "/icon.png": ((STATIC / "icon.png").read_bytes(), "image/png")}
ENTRY_CSS = (STATIC / "entry.css").read_text(encoding="utf-8")


def login_page(error=""):
    info = {"error": error, "oidc": config.OIDC["label"] if config.OIDC_ON else "", "local": not accounts.needs_setup()}
    text = json.dumps(info, ensure_ascii=False).replace("<", "\\u003c")
    return static_page("login.html").replace("{{INFO}}", text)


class ConsoleJob(eng.Job):
    """Job qui ecrit son journal sur la sortie standard (mode ligne de commande)."""

    def add(self, text):
        super().add(text)
        print(text, flush=True)


def backup_cli(args):
    """Sauvegarde en ligne de commande : `app.py backup [monde ...] [--dry-run]`."""
    dry = "--dry-run" in args
    keep, keep_full = tq.settings()["backup_keep"], 2       # comme la sauvegarde automatique
    targets = [a for a in args if not a.startswith("--")] or [w["id"] for w in eng.worlds()]

    service = not dry and tq.worker_alive()
    lock = None
    if not dry and not service:      # service arrêté : seul, mais sous le même verrou que la file
        eng.STATE.mkdir(parents=True, exist_ok=True)
        lock = open(tq.ENGINE_LOCK, "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("Une autre opération tourne déjà, abandon.", flush=True)
            return 1

    rc = 0
    for wid in targets:
        try:
            w = eng.world(wid)
        except eng.JobError:
            print("Monde inconnu : %s" % wid, flush=True)
            rc = 1
            continue
        if not eng.wdir(w).exists():
            print("%s : dossier absent, ignore." % wid, flush=True)
            continue
        if dry:
            print("[dry-run] %s -> %s" % (wid, eng.wdir(w)), flush=True)
            for item in eng.list_backups(w):
                print("    %8s  %s" % (eng.human(item["size"]), item["name"]), flush=True)
            for name in eng.prune_backups(wid, keep, keep_full, dry=True):
                print("    purge prevue : %s" % name, flush=True)
            continue

        if service:
            print("%s : ajouté à la file du service" % wid, flush=True)
            res = tq.submit_and_wait(wid, "Sauvegarde de %s" % w.get("name", wid),
                                     {"full": False, "keep": keep, "keep_full": keep_full})
            print("%s : %s %s" % (wid, res["status"], res.get("reason") or res.get("note") or ""), flush=True)
            if res["status"] != "done":
                rc = 1
            continue

        job = ConsoleJob("backup", wid, "Sauvegarde de %s" % w.get("name", wid))
        try:
            eng.do_backup(wid, job)
            job.finish("done")
        except Exception as exc:  # noqa: BLE001
            job.finish("error", str(exc))
            print("ECHEC %s : %s" % (wid, exc), flush=True)
            rc = 1
            continue
        for name in eng.prune_backups(wid, keep, keep_full):
            print("Purge : %s" % name, flush=True)
    return rc


def account_cli(args):
    """`app.py account list|add|password|role|remove`. Le mot de passe est demandé, jamais passé en argument."""
    usage = "app.py account list | add <nom> <member|admin|owner> | password <nom> | role <nom> <rôle> | remove <nom>"

    def ask():
        if not sys.stdin.isatty():
            return sys.stdin.readline().rstrip("\n")
        first = getpass.getpass("Nouveau mot de passe : ")
        if first != getpass.getpass("Encore une fois : "):
            raise eng.JobError("Les deux mots de passe sont différents.")
        return first
    try:
        op, rest = (args[0] if args else ""), args[1:]
        if op == "list" and not rest:
            for x in accounts.listing():
                print("%-32s %s" % (x["name"], x["role"]))
        elif op == "add" and len(rest) == 2:
            accounts.add(rest[0], ask(), rest[1])
        elif op == "password" and len(rest) == 1:
            accounts.set_password(rest[0], ask())
        elif op == "role" and len(rest) == 2:
            accounts.set_role(*rest)
        elif op == "remove" and len(rest) == 1:
            accounts.remove(rest[0])
        else:
            print(usage)
            return 2
    except eng.JobError as exc:
        print("Refusé : %s" % exc)
        return 1
    return 0


_leaving = threading.Event()


def leave(*_):
    """Arrêt demandé (docker stop, systemctl stop). Le monde est d'abord enregistré, puis arrêté."""
    if _leaving.is_set():
        return
    _leaving.set()

    def work():
        code = 0
        try:
            tq.stop()
            job = eng.active_job()
            if job:
                job.cancel()
                for _ in range(60):
                    if job.status != "running":
                        break
                    time.sleep(0.5)
            if config.STOP_ON_EXIT:
                for w, _pid in eng.running_worlds():
                    print("Arrêt du service : enregistrement de %s" % w.get("name", w["id"]), flush=True)
                    eng.stop_world(w, ConsoleJob("stop", w["id"], "Arrêt"))
                    guard.sleep(w["id"])        # un joueur connu le relance en se connectant
        except Exception as exc:  # noqa: BLE001
            print("arrêt : %s" % exc, flush=True)
            code = 1
        sys.stdout.flush()
        os._exit(code)
    threading.Thread(target=work, name="leave").start()


def main():
    os.umask(0o077)
    args = sys.argv[1:]
    eng.ensure_dirs()
    if args and args[0] == "backup":
        sys.exit(backup_cli(args[1:]))
    if args and args[0] == "account":
        sys.exit(account_cli(args[1:]))
    if args and args != ["serve"]:
        print("app.py serve | backup [monde ...] [--dry-run] | account ...")
        sys.exit(2)

    applog.start()
    if tq.worker_alive():
        sys.exit("%s tourne déjà avec ce dossier de données." % config.NAME)
    # réservé au service : en ligne de commande, save-on casserait une sauvegarde en cours
    for step in (eng.safety_save_on, eng.clean_partials, eng.prewarm_sizes, eng.start_metrics):
        try:
            step()
        except Exception as exc:  # noqa: BLE001
            print("démarrage : %s" % exc, flush=True)
    server = Server(config.BIND, Handler)
    tq.start()
    guard.start()
    diskwatch.start()
    worldzip.start()
    lifecycle.start()
    scheduler.start()
    signal.signal(signal.SIGTERM, leave)
    signal.signal(signal.SIGINT, leave)
    print("%s %s écoute sur http://%s:%d" % ((config.NAME, config.VERSION) + config.BIND), flush=True)
    if accounts.needs_setup():
        print("\n  Première installation : ouvre %s\n  Code d'installation : %s\n"
              % (config.PUBLIC_URL or "http://localhost:%d" % config.BIND[1], accounts.setup_code()), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
