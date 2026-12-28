"""Règles internes : mots de passe, sessions, planificateur, chemins, SSO. Aucun réseau, aucun serveur Minecraft."""
import base64
import datetime
import json
import os
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

TMP = tempfile.TemporaryDirectory()
os.environ.update(PANEL_DATA=TMP.name, PANEL_PUBLIC_URL="https://mc.example.org", PANEL_OIDC_ISSUER="https://sso.example.org",
                  PANEL_OIDC_CLIENT_ID="mc", PANEL_OIDC_ADMIN_GROUP="mc-admins", PANEL_OIDC_MEMBER_GROUP="mc-members")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import accounts  # noqa: E402
import app  # noqa: E402
import config  # noqa: E402
import mcengine as eng  # noqa: E402
import modpacks as packs  # noqa: E402
import mods  # noqa: E402
import oidc  # noqa: E402
import redact  # noqa: E402
import scheduler  # noqa: E402
import taskqueue as tq  # noqa: E402

PW = "un-mot-de-passe"


class Accounts(unittest.TestCase):
    def setUp(self):
        eng.ensure_dirs()
        accounts.USERS_FILE.unlink(missing_ok=True)
        accounts._fails.clear()

    def test_first_install_needs_the_code(self):
        with self.assertRaises(PermissionError):
            accounts.create_first("AAAA-AAAA-AAAA", "alex", PW)
        accounts.create_first(accounts.setup_code().lower().replace("-", " "), "alex", PW)
        self.assertEqual(accounts.listing()[0]["role"], "owner")
        with self.assertRaises(eng.JobError):
            accounts.create_first(accounts.setup_code(), "steve", PW)

    def test_password_is_hashed_and_checked(self):
        accounts.add("Alex", PW, "owner")
        self.assertNotIn(PW, accounts.USERS_FILE.read_text())
        self.assertEqual(accounts.verify("alex", PW), "Alex")
        self.assertIsNone(accounts.verify("alex", PW + "x"))
        self.assertIsNone(accounts.verify("inconnu", PW))

    def test_bad_accounts_refused(self):
        for name, pw, role in (("a", PW, "member"), ("é" * 5, PW, "member"), ("alex", "court", "member"), ("alex", PW, "root")):
            with self.assertRaises(eng.JobError):
                accounts.add(name, pw, role)

    def test_last_owner_stays(self):
        accounts.add("alex", PW, "owner")
        with self.assertRaises(eng.JobError):
            accounts.remove("alex")
        with self.assertRaises(eng.JobError):
            accounts.set_role("alex", "member")

    def test_sessions(self):
        accounts.add("alex", PW, "owner")
        accounts.add("steve", PW, "admin")
        token, _ = accounts.open_session("steve")
        self.assertNotIn(token, accounts.SESSIONS_FILE.read_text())
        self.assertEqual(accounts.who(token)["role"], "admin")
        accounts.set_role("steve", "member")
        self.assertEqual(accounts.who(token)["role"], "member")
        accounts.set_password("steve", PW + "2")
        self.assertIsNone(accounts.who(token))
        self.assertIsNone(accounts.who("faux"))

    def test_too_many_failures(self):
        for _ in range(accounts.MAX_FAILS):
            self.assertFalse(accounts.blocked("192.0.2.1"))
            accounts.failed("192.0.2.1")
        self.assertTrue(accounts.blocked("192.0.2.1"))
        self.assertFalse(accounts.blocked("192.0.2.2"))


class Rules(unittest.TestCase):
    def test_member_console(self):
        self.assertTrue(app.console_allowed(False, "list"))
        for cmd in ("op alex", "/op alex", "execute run op alex", "stop", "LIST; op alex", "minecraft:op alex"):
            self.assertFalse(app.console_allowed(False, cmd), cmd)
        self.assertTrue(app.console_allowed(True, "op alex"))

    def test_only_world_folders_can_be_deleted(self):
        packs._guard_dir(config.WORLDS / "essai")
        for bad in ("/", "/etc", config.DATA, config.WORLDS, config.WORLDS / "a" / "b", config.WORLDS / ".." / "state",
                    config.WORLDS / ".cache"):
            with self.assertRaises(eng.JobError):
                packs._guard_dir(bad)

    def test_eula_required(self):
        with self.assertRaises(eng.JobError):
            eng.require_eula()

    def test_settings_are_bounded(self):
        s = tq.set_settings({"backup_every": "toujours", "backup_hour": 99, "backup_keep": 0, "warn_minutes": -3, "inconnu": 1})
        self.assertEqual((s["backup_every"], s["backup_hour"], s["backup_keep"], s["warn_minutes"]), ("week", 23, 1, 0))
        self.assertNotIn("inconnu", s)

    def test_schedule(self):
        now = datetime.datetime(2026, 1, 7, 12, 0)     # mercredi
        week = scheduler.last_due({"backup_every": "week", "backup_day": 6, "backup_hour": 5}, now.timestamp())
        self.assertEqual(datetime.datetime.fromtimestamp(week), datetime.datetime(2026, 1, 4, 5, 10))
        same = scheduler.last_due({"backup_every": "week", "backup_day": 2, "backup_hour": 20}, now.timestamp())
        self.assertEqual(datetime.datetime.fromtimestamp(same), datetime.datetime(2025, 12, 31, 20, 10))
        day = scheduler.last_due({"backup_every": "day", "backup_day": 0, "backup_hour": 5}, now.timestamp())
        self.assertEqual(datetime.datetime.fromtimestamp(day), datetime.datetime(2026, 1, 7, 5, 10))


class Redact(unittest.TestCase):
    def test_player_addresses(self):
        for line in ("[12:01:02] [Server thread/INFO]: Lina[/203.0.113.7:51234] logged in with entity id 1",
                     "Lina[/[2001:db8:0:0:0:0:0:1]:51234] logged in", "Banned IP 203.0.113.7: Banned by an operator.",
                     "com.mojang.authlib.GameProfile (/2001:db8::1:51234) lost connection", "connexion depuis 2001:db8::1"):
            out = redact.ips(line)
            self.assertIn("masquée", out)
            self.assertNotIn("203.0.113", out)
            self.assertNotIn("2001:db8", out)
        for same in ("[12:01:02] [main/INFO]: prêt", "mod-1.20.1-2.3.4.5.jar chargé", "Starting Minecraft server on 0.0.0.0:25565",
                     "minecraft:overworld", "neoforge-21.1.1.2", "Position: 10.5, 64.0, -3.2"):
            self.assertEqual(redact.ips(same), same)

    def test_known_secrets(self):
        eng.ensure_dirs()
        rcon = eng.secret_for("essai")["rcon"]
        conf = Path(config.RCLONE_CONFIG)
        conf.parent.mkdir(parents=True, exist_ok=True)
        conf.write_text('[nuage]\ntype = drive\nclient_secret = secret-client-1\n'
                        'token = {"access_token":"jeton-acces-1","refresh_token":"jeton-suite-1","expiry":"2026"}\n')
        self.addCleanup(conf.unlink)
        with unittest.mock.patch.dict(os.environ, CURSEFORGE_API_KEY='$2a$10$cle"bizarre'):
            redact.forget()
            text = "erreur %s secret-client-1 jeton-acces-1 jeton-suite-1 type drive" % rcon
            self.assertEqual(redact.secrets(text), "erreur [masqué] [masqué] [masqué] [masqué] type drive")
            self.assertNotIn("bizarre", redact.secrets(json.dumps({"error": 'x $2a$10$cle"bizarre'})))
        redact.forget()


class CurseForge(unittest.TestCase):
    """Sans clé fournie par l'utilisateur, rien ne part vers CurseForge."""

    def setUp(self):
        eng.ensure_dirs()
        os.environ.pop("CURSEFORGE_API_KEY", None)
        packs.CF_KEY_FILE.unlink(missing_ok=True)
        self.calls = []

        def spy(opener, req, *args, **kwargs):
            self.calls.append(req if isinstance(req, str) else req.full_url)
            raise OSError("aucun réseau pendant les tests")
        patch = unittest.mock.patch("urllib.request.OpenerDirector.open", spy)
        patch.start()
        self.addCleanup(patch.stop)

    def test_no_key_means_no_call(self):
        self.assertFalse(packs.cf_status()["configured"])
        target = mods.target_of("fabric", "1.21.1")
        job = eng.Job("fetch", None, "essai")
        tries = (lambda: packs.cf("/games/432"),
                 lambda: mods.search_any("curseforge", target, "sodium"),
                 lambda: mods.search_any("curseforge", target, "394468"),
                 lambda: mods.install_into(Path(TMP.name) / "mods", target, "curseforge", "394468"),
                 lambda: packs.fetch_remote(job, "394468"),
                 lambda: packs.fetch_remote(job, "https://www.curseforge.com/minecraft/modpacks/un-pack"))
        for i, attempt in enumerate(tries):
            with self.assertRaises((eng.JobError, OSError), msg=str(i)):    # OSError : recherche d'un équivalent Modrinth
                attempt()
        self.assertEqual([u for u in self.calls if "curseforge" in u or "forgecdn" in u], [])

    def test_spy_sees_calls_with_a_key(self):
        with unittest.mock.patch.dict(os.environ, CURSEFORGE_API_KEY="essai"), self.assertRaises(Exception):
            packs.cf("/games/432")
        self.assertEqual(self.calls, ["https://api.curseforge.com/v1/games/432"])


def token(**change):
    claims = {"iss": "https://sso.example.org", "aud": "mc", "exp": time.time() + 60, "nonce": "n", "sub": "1"}
    claims.update(change)
    return "x.%s.x" % base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()


class Sso(unittest.TestCase):
    def test_claims(self):
        self.assertEqual(oidc.check_claims(token(), "n")["sub"], "1")
        self.assertTrue(oidc.check_claims(token(aud=["mc", "x"], azp="mc"), "n"))
        for bad in ({"iss": "https://autre.example.org"}, {"aud": "autre"}, {"aud": ["mc", "x"]}, {"exp": 1}, {"exp": None},
                    {"nonce": "autre"}, {"nonce": None}, {"sub": ""}):
            with self.assertRaises(eng.JobError, msg=str(bad)):
                oidc.check_claims(token(**bad), "n")

    def test_groups(self):
        self.assertEqual(oidc.role_of(["mc-members", "mc-admins"]), "admin")
        self.assertEqual(oidc.role_of("mc-members"), "member")
        for nobody in ([], None, ["autre"], [""]):       # le groupe propriétaire n'est pas réglé : "" ne doit rien donner
            self.assertEqual(oidc.role_of(nobody), "")

    def test_provider_must_be_https(self):
        with self.assertRaises(eng.JobError):
            oidc._https("http://sso.example.org/")


class CrashDetail(unittest.TestCase):
    def test_cause_kept_without_the_stack(self):
        text = "\n".join(["Chargement", "java.util.ServiceConfigurationError: mod casse"]
                         + ["\tat a.b(C.java:%d)" % i for i in range(40)]
                         + ["Caused by: java.lang.IllegalStateException: la vraie raison"]
                         + ["\tat d.e(F.java:%d)" % i for i in range(40)] + ["\t... 12 more"]
                         + ["ligne %d" % i for i in range(25)])
        out = eng.crash_detail(text)
        self.assertIn("mod casse", out)
        self.assertIn("la vraie raison", out)
        self.assertNotIn("\tat ", out)
        self.assertTrue(out.endswith("ligne 24"))


if __name__ == "__main__":
    unittest.main()
