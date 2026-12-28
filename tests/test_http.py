"""L'application lancée pour de vrai, avec un faux fournisseur SSO local. Aucun accès à internet."""
import base64
import http.server
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from pathlib import Path

from e2e import PASSWORD, ROOT, Client


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Idp(http.server.BaseHTTPRequestHandler):
    """Accepte tout le monde et rend les groupes choisis par le test."""
    groups, seen = ["mc-members"], {}

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if url.path == "/auth":
            q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            Idp.seen = q
            self.send_response(302)
            self.send_header("Location", q["redirect_uri"] + "?" + urllib.parse.urlencode({"code": "c1", "state": q["state"]}))
            self.send_header("Content-Length", "0")
            return self.end_headers()
        base = "http://127.0.0.1:%d" % self.server.server_port
        return self.reply({"issuer": base, "authorization_endpoint": base + "/auth", "token_endpoint": base + "/token"})

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        claims = {"iss": "http://127.0.0.1:%d" % self.server.server_port, "aud": "mc", "exp": time.time() + 60, "sub": "7",
                  "nonce": Idp.seen["nonce"], "preferred_username": "steve", "groups": Idp.groups}
        part = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
        self.reply({"id_token": "x.%s.x" % part})

    def reply(self, data):
        raw = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


class Http(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.idp = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Idp)
        threading.Thread(target=cls.idp.serve_forever, daemon=True).start()
        cls.tmp = tempfile.TemporaryDirectory()
        port = free_port()
        cls.url = "http://127.0.0.1:%d" % port
        env = {k: v for k, v in os.environ.items() if not k.startswith("PANEL_") and not k.lower().endswith("_proxy")}
        env.update(PANEL_DATA=cls.tmp.name, PANEL_PORT=str(port), PANEL_GAME_PORT=str(free_port()), PANEL_PUBLIC_URL=cls.url,
                   PANEL_OIDC_ISSUER="http://127.0.0.1:%d" % cls.idp.server_port, PANEL_OIDC_CLIENT_ID="mc",
                   PANEL_OIDC_CLIENT_SECRET="s", PANEL_OIDC_MEMBER_GROUP="mc-members")
        cls.log = Path(cls.tmp.name) / "sortie.txt"
        cls.out = open(cls.log, "w")
        cls.proc = subprocess.Popen([sys.executable, str(ROOT / "app" / "app.py")], env=env, stdout=cls.out, stderr=subprocess.STDOUT)
        cls.addClassCleanup(cls.close)
        for _ in range(100):
            try:
                if Client(cls.url)("/healthz")[0] == 200 and "Code d'installation" in cls.log.read_text():
                    break
            except OSError:
                pass
            time.sleep(0.1)
        cls.owner = Client(cls.url)
        code = re.search(r"Code d'installation : (\S+)", cls.log.read_text()).group(1)
        status, res = cls.owner("/api/setup", {"code": code, "user": "alex", "password": PASSWORD, "eula": False})
        assert status == 200, res

    @classmethod
    def close(cls):
        if cls.proc.poll() is None:
            cls.proc.kill()
        cls.proc.wait()
        cls.out.close()
        cls.idp.shutdown()
        cls.idp.server_close()
        cls.tmp.cleanup()

    def test_everything_needs_an_account(self):
        source = (ROOT / "app" / "app.py").read_text(encoding="utf-8")
        paths = set(re.findall(r'"(/api/[a-z_/]+)"', source)) - {"/api/login", "/api/setup", "/api/logout"}
        self.assertGreater(len(paths), 30)
        for path in paths:
            self.assertEqual(Client(self.url)(path)[0], 401, "GET " + path)
            self.assertEqual(Client(self.url)(path, {})[0], 401, "POST " + path)

    def test_member_cannot_administrate(self):
        self.owner("/api/accounts", {"op": "add", "name": "membre", "password": PASSWORD, "role": "member"})
        api = Client(self.url)
        self.assertEqual(api("/api/login", {"user": "membre", "password": PASSWORD})[0], 200)
        self.assertEqual(api("/api/state")[1]["role"], "member")
        for path in ("/api/accounts", "/api/regulars", "/api/modpacks", "/api/admin/audit", "/api/admin/logs", "/api/worldzip"):
            self.assertEqual(api(path)[0], 403, path)
        for path in ("/api/accounts", "/api/eula", "/api/settings", "/api/players", "/api/regulars", "/api/mods/install",
                     "/api/mods/upload", "/api/modpacks/blank", "/api/modpacks/create", "/api/modpacks/cfkey", "/api/saves/begin"):
            self.assertEqual(api(path, {})[0], 403, path)
        self.assertEqual(api("/api/state", {}, csrf=False)[0], 403)

    def test_headers_and_odd_requests(self):
        with self.owner.open(self.url + "/") as r:
            self.assertEqual(r.headers["X-Frame-Options"], "DENY")
            self.assertIn("default-src 'self'", r.headers["Content-Security-Policy"])
        for path in ("/fonts/../app.py", "/fonts/%2e%2e/index.html", "/app.py", "/static/index.html"):
            self.assertEqual(self.owner(path)[0], 404, path)
        self.assertEqual(self.owner("/api/world-icon?w=../../etc")[0], 404)
        self.assertEqual(self.owner("/api/action", ["liste"])[0], 400)
        self.assertEqual(self.owner("/api/console", {"world": "absent", "cmd": "list"})[0], 409)

    def test_sso(self):
        Idp.groups = ["mc-members"]
        api = Client(self.url)
        api("/oidc/login")
        s = api("/api/state")[1]
        self.assertEqual((s["user"], s["role"], s["sso"]), ("steve", "member", True))
        self.assertEqual(Idp.seen["code_challenge_method"], "S256")
        Idp.groups = ["autre"]
        api = Client(self.url)
        self.assertEqual(api("/oidc/login")[0], 403)
        self.assertEqual(api("/api/state")[0], 401)
        self.assertEqual(Client(self.url)("/oidc/callback?code=c1&state=devine")[0], 403)
        self.assertNotIn("code=c1", self.log.read_text())

    def test_files_are_private(self):
        for name in ("users.json", "sessions.json"):
            self.assertEqual((Path(self.tmp.name) / "state" / name).stat().st_mode & 0o077, 0, name)

    def test_curseforge_key_never_comes_back(self):
        self.assertFalse(self.owner("/api/state")[1]["curseforge"])
        secret, file = "$2a$10$cle.secrete.essai", Path(self.tmp.name) / "state" / "curseforge-key"
        self.assertNotEqual(self.owner("/api/modpacks/cfkey", {"key": secret + " mal collée"})[0], 200)
        file.write_text(secret + "\n")
        self.assertTrue(self.owner("/api/state")[1]["curseforge"])
        for path in ("/", "/api/state", "/api/modpacks", "/api/admin/audit", "/api/admin/logs"):
            self.assertNotIn("cle.secrete", json.dumps(self.owner(path)[1]), path)
        self.assertEqual(self.owner("/api/modpacks/cfkey", {"key": ""})[1], {"configured": False})
        self.assertFalse(file.exists())
        self.assertNotIn("cle.secrete", self.log.read_text())

    def test_z_clean_exit(self):
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(timeout=20), 0)


if __name__ == "__main__":
    unittest.main()
