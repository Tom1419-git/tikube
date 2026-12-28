"""Connexion par un fournisseur OpenID Connect (Authentik, Keycloak, Authelia, Pocket ID…). Facultatif.

Parcours « authorization code » avec PKCE. Le jeton d'identité est reçu directement du fournisseur, en HTTPS et en réponse
à notre propre demande : la norme (OpenID Connect Core, 3.1.3.7) permet alors de s'appuyer sur TLS plutôt que sur la
signature. Émetteur, destinataire, date et nonce sont contrôlés. C'est pourquoi un fournisseur en http:// est refusé.
"""
import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import config
import mcengine as eng

TTL = 600
_lock = threading.Lock()
_pending = {}
_meta = {"at": 0, "data": None}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_open = urllib.request.build_opener(NoRedirect).open


def _https(url):
    host = urllib.parse.urlparse(str(url or ""))
    if host.scheme != "https" and not (host.scheme == "http" and host.hostname in ("localhost", "127.0.0.1")):
        raise eng.JobError("Le fournisseur SSO doit être en https.")
    return url


def _json(url, data=None, headers=None):
    req = urllib.request.Request(_https(url), data=data, headers=dict(
        {"User-Agent": config.UA, "Accept": "application/json"}, **(headers or {})))
    try:
        with _open(req, timeout=15) as r:
            return json.loads(r.read(1 << 20))
    except urllib.error.HTTPError as exc:
        raise eng.JobError("Le fournisseur SSO a refusé la demande (HTTP %d)." % exc.code)
    except (OSError, ValueError) as exc:
        raise eng.JobError("Fournisseur SSO injoignable : %s" % exc)


def _provider():
    if not _meta["data"] or time.time() - _meta["at"] > 3600:
        data = _json(config.OIDC["issuer"] + "/.well-known/openid-configuration")
        if str(data.get("issuer", "")).rstrip("/") != config.OIDC["issuer"]:
            raise eng.JobError("L'émetteur annoncé par le fournisseur SSO (%s) n'est pas celui configuré." % data.get("issuer"))
        _meta.update(at=time.time(), data=data)
    return _meta["data"]


def redirect_uri():
    return config.PUBLIC_URL + "/oidc/callback"


def _b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def begin():
    """(adresse où envoyer le navigateur, valeur du cookie qui lie ce navigateur à la demande)."""
    meta = _provider()
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    with _lock:
        now = time.time()
        for k in [k for k, v in _pending.items() if v["exp"] < now]:
            del _pending[k]
        if len(_pending) > 1000:
            raise eng.JobError("Trop de connexions en cours, réessaie dans quelques minutes.")
        _pending[state] = {"nonce": nonce, "verifier": verifier, "exp": now + TTL}
    query = urllib.parse.urlencode({
        "response_type": "code", "client_id": config.OIDC["client_id"], "redirect_uri": redirect_uri(),
        "scope": config.OIDC["scopes"], "state": state, "nonce": nonce,
        "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256"})
    url = _https(meta["authorization_endpoint"])
    return url + ("&" if "?" in url else "?") + query, state


def role_of(groups):
    if isinstance(groups, str):
        groups = [groups]
    have = {str(g) for g in groups or []}
    return next((r for r in ("owner", "admin", "member") if config.OIDC[r] and config.OIDC[r] in have), "")


def check_claims(token, nonce, now=None):
    try:
        part = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (AttributeError, IndexError, ValueError):
        raise eng.JobError("Réponse du SSO illisible.")
    now = now or time.time()
    aud = claims.get("aud")
    aud = aud if isinstance(aud, list) else [aud]
    client = config.OIDC["client_id"]
    if str(claims.get("iss", "")).rstrip("/") != config.OIDC["issuer"]:
        raise eng.JobError("SSO : émetteur inattendu.")
    if client not in aud or (len(aud) > 1 and claims.get("azp") != client):
        raise eng.JobError("SSO : ce jeton n'est pas destiné à MC Admin.")
    if not isinstance(claims.get("exp"), (int, float)) or claims["exp"] < now - 60:
        raise eng.JobError("SSO : jeton expiré. L'heure de la machine est-elle juste ?")
    if not hmac.compare_digest(str(claims.get("nonce") or ""), nonce):
        raise eng.JobError("SSO : réponse inattendue, recommence.")
    if not claims.get("sub"):
        raise eng.JobError("SSO : identité absente.")
    return claims


def finish(query, cookie):
    """(nom, rôle) du compte, après le retour du fournisseur."""
    state = query.get("state", [""])[0]
    with _lock:
        item = _pending.pop(state, None)
    if not item or item["exp"] < time.time() or not hmac.compare_digest(state, cookie or ""):
        raise eng.JobError("Connexion expirée ou commencée dans un autre navigateur, recommence.")
    if query.get("error"):
        raise eng.JobError("Le SSO a refusé la connexion.")
    meta = _provider()
    form = {"grant_type": "authorization_code", "code": query.get("code", [""])[0], "redirect_uri": redirect_uri(),
            "code_verifier": item["verifier"], "client_id": config.OIDC["client_id"]}
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    secret = config.OIDC["client_secret"]
    methods = meta.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
    if secret and "client_secret_basic" in methods:
        pair = "%s:%s" % tuple(urllib.parse.quote(x, safe="") for x in (config.OIDC["client_id"], secret))
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    elif secret:
        form["client_secret"] = secret
    got = _json(meta["token_endpoint"], urllib.parse.urlencode(form).encode(), headers)
    claims = check_claims(got.get("id_token"), item["nonce"])
    wanted = config.OIDC["groups_claim"]
    if wanted not in claims and meta.get("userinfo_endpoint") and got.get("access_token"):
        more = _json(meta["userinfo_endpoint"], headers={"Authorization": "Bearer " + got["access_token"]})
        if more.get("sub") == claims["sub"]:
            claims = dict(more, **claims)
    role = role_of(claims.get(wanted))
    if not role:
        raise PermissionError("Ton compte SSO n'est dans aucun groupe autorisé à utiliser MC Admin.")
    name = str(claims.get("preferred_username") or claims.get("name") or claims.get("email") or claims["sub"])
    return " ".join(name.split())[:60], role
