"""Import de modpacks et création de nouveaux mondes.

Sources acceptées :
  - archive déposée : .mrpack (Modrinth), zip CurseForge (manifest.json + overrides),
    ou « server pack » (dossier serveur zippé, avec ou sans loader installé) ;
  - lien Modrinth (modrinth.com/modpack/<slug>) ;
  - lien ou identifiant de projet CurseForge (préférence pour le server pack officiel).

Tout passe par deux temps :
  1. préparation : l'archive est rangée dans state/import/<jeton>.zip et analysée
     (version de jeu, loader, mods, taille estimée) ; rien n'est encore installé ;
  2. création (job) : contrôle d'espace, installation dans un dossier temporaire,
     loader, mémoire, server.properties, puis bascule atomique et ajout au catalogue.

Le disque est souvent la contrainte principale : chaque création vérifie qu'il restera
au moins MIN_FREE_AFTER libres une fois le monde installé et un peu joué.
"""
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import config
import mcengine as eng

STAGING = eng.STATE / "import"
SERVERS_ROOT = config.WORLDS
CF_KEY_FILE = eng.STATE / "curseforge-key"
CF_API = "https://api.curseforge.com/v1"
MR_API = "https://api.modrinth.com/v2"
UA = config.UA

MiB = 1024 ** 2
GiB = 1024 ** 3
MIN_FREE_AFTER = config.MIN_FREE   # marge toujours laissée libre
WORLD_GROWTH = 3 * GiB          # premiers jours de jeu : génération de chunks, journaux
LOADER_OVERHEAD = 600 * MiB     # bibliothèques du loader + jar vanilla
MAX_ARCHIVE = 4 * GiB
STAGING_TTL = 48 * 3600
WORKERS = 6
DEFAULT_RAM = config.DEFAULT_RAM
MAX_RAM = config.MAX_RAM
MIN_RAM = min(2, MAX_RAM)
REGULARS_FILE = eng.STATE / "regulars.json"

# Inutiles (ou nuisibles) côté serveur : jamais copiés depuis un pack.
SKIP_PREFIXES = ("resourcepacks/", "shaderpacks/", "screenshots/", "saves/", "logs/",
                 "crash-reports/", "journeymap/data/", "xaero/", "schematics/")
SKIP_FILES = {"options.txt", "optionsof.txt", "optionsshaders.txt", "servers.dat",
              "instance.json", "minecraftinstance.json", "mmc-pack.json", "instance.cfg"}

# Mods purement client qui font planter un serveur dédié : désactivés (.disabled),
# jamais supprimés. Liste volontairement courte ; le reste se règle dans l'onglet Mods.
CLIENT_ONLY_IDS = {
    "oculus", "iris", "sodium", "rubidium", "embeddium", "magnesium", "optifine", "optifabric",
    "betterf3", "drippyloadingscreen", "fancymenu", "citresewn", "legendarytooltips",
    "toastcontrol", "notenoughanimations", "entity_model_features", "entity_texture_features",
    "skinlayers3d", "fpsreducer", "dynamiclightsreforged", "lambdynlights", "modernui",
    "watermedia", "waterframes_client", "zume", "controlling", "searchables", "blur",
    "mousetweaks", "itemphysiclite", "chat_heads", "chatheads", "betterpingdisplay",
    "loadingscreen", "immediatelyfast", "enhancedvisuals", "seamless_loading_screen",
    "missingmodschecker", "bettergrass", "distraction_free_recipes",
}

LOADER_LABEL = {"forge": "Forge", "neoforge": "NeoForge", "fabric": "Fabric",
                "quilt": "Quilt", "vanilla": "Vanilla"}

JVM_FLAGS = ("-XX:+UseG1GC -XX:+ParallelRefProcEnabled -XX:MaxGCPauseMillis=200 "
             "-XX:+UnlockExperimentalVMOptions -XX:+DisableExplicitGC -XX:G1NewSizePercent=30 "
             "-XX:G1MaxNewSizePercent=40 -XX:G1HeapRegionSize=8M -XX:G1ReservePercent=20 "
             "-XX:G1HeapWastePercent=5 -XX:G1MixedGCCountTarget=4 "
             "-XX:InitiatingHeapOccupancyPercent=15 -XX:G1MixedGCLiveThresholdPercent=90 "
             "-XX:G1RSetUpdatingPauseTimePercent=5 -XX:SurvivorRatio=32 "
             "-XX:+PerfDisableSharedMem -XX:MaxTenuringThreshold=1")

NO_KEY = ("CurseForge est désactivé tant qu'aucune clé personnelle n'est enregistrée. Sans clé : télécharge le "
          "« Server Pack » du modpack sur CurseForge (onglet Files) et dépose le zip ici, ou importe la "
          "version Modrinth du pack si elle existe.")


class PackError(eng.JobError):
    pass


# --------------------------------------------------------------------------- #
# utilitaires
# --------------------------------------------------------------------------- #
def _ver(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v or ""))[:3])


def java_for(mc):
    """JRE attendu par une version de jeu (17 jusqu'à 1.20.4, 21 ensuite)."""
    t = _ver(mc)
    if t and t[0] >= 26:
        return "25"
    return "21" if t >= (1, 20, 5) else "17"


def slugify(text, limit=24):
    text = str(text or "").lower()
    text = re.sub(r"[àáâä]", "a", text)
    text = re.sub(r"[éèêë]", "e", text)
    text = re.sub(r"[îï]", "i", text)
    text = re.sub(r"[ôö]", "o", text)
    text = re.sub(r"[ùûü]", "u", text)
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return (text[:limit].strip("-") or "monde")


def safe_rel(path):
    """Chemin relatif sans remontée ni racine ; None s'il est dangereux."""
    p = str(path or "").replace("\\", "/")
    if not p or p.startswith("/") or re.match(r"^[A-Za-z]:", p):
        return None
    parts = [x for x in p.split("/") if x not in ("", ".")]
    if not parts or any(x == ".." for x in parts):
        return None
    return "/".join(parts)


def skipped_path(rel):
    low = rel.lower()
    return low.startswith(SKIP_PREFIXES) or ("/" not in low and low in SKIP_FILES)


def _host(url):
    try:
        return urllib.parse.urlparse(url).hostname or url
    except Exception:
        return url


def http_json(url, headers=None, body=None, timeout=30):
    hdr = {"User-Agent": UA, "Accept": "application/json"}
    hdr.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        hdr["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdr)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403) and "curseforge" in url:
            raise PackError("CurseForge refuse la clé API (HTTP %d)." % exc.code)
        if exc.code == 404:
            raise PackError("Introuvable sur %s (HTTP 404)." % _host(url))
        raise PackError("%s : HTTP %d" % (_host(url), exc.code))
    except urllib.error.URLError as exc:
        raise PackError("%s injoignable : %s" % (_host(url), exc.reason))


def http_text(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise PackError("%s : HTTP %d" % (_host(url), exc.code))
    except urllib.error.URLError as exc:
        raise PackError("%s injoignable : %s" % (_host(url), exc.reason))


def download(url, dest, headers=None, on_chunk=None, limit=None, cancelled=None):
    """Télécharge en flux vers dest ; renvoie la taille. dest n'existe qu'en cas de succès."""
    hdr = {"User-Agent": UA}
    hdr.update(headers or {})
    req = urllib.request.Request(url, headers=hdr)
    part = Path(str(dest) + ".part")
    size = 0
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, open(part, "wb") as fh:
            total = int(resp.headers.get("Content-Length") or 0)
            if limit and total > limit:
                raise PackError("Fichier trop gros (%s, max %s)" % (eng.human(total), eng.human(limit)))
            while True:
                if cancelled and cancelled():
                    raise eng.JobCancelled()
                chunk = resp.read(1048576)
                if not chunk:
                    break
                size += len(chunk)
                if limit and size > limit:
                    raise PackError("Fichier trop gros (max %s)" % eng.human(limit))
                fh.write(chunk)
                if on_chunk:
                    on_chunk(len(chunk))
        os.replace(part, dest)
        return size
    except urllib.error.HTTPError as exc:
        raise PackError("Téléchargement refusé par %s (HTTP %d)" % (_host(url), exc.code))
    except urllib.error.URLError as exc:
        raise PackError("%s injoignable : %s" % (_host(url), exc.reason))
    finally:
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass


def file_hash(path, algo):
    h = hashlib.new(algo)
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1048576), b""):
            h.update(chunk)
    return h.hexdigest()


def free_space():
    target = SERVERS_ROOT if SERVERS_ROOT.exists() else SERVERS_ROOT.parent
    return eng.free_bytes(target)


def space_plan(estimate):
    free = free_space()
    need = int(estimate) + MIN_FREE_AFTER
    return {"free": free, "estimate": int(estimate), "reserve": MIN_FREE_AFTER,
            "need": need, "after": free - int(estimate), "ok": free >= need}


# --------------------------------------------------------------------------- #
# clé CurseForge
# --------------------------------------------------------------------------- #
def cf_key():
    env = os.environ.get("CURSEFORGE_API_KEY", "").strip()
    if env:
        return env
    try:
        return CF_KEY_FILE.read_text().strip()
    except OSError:
        return ""


def cf_status():
    return {"configured": bool(cf_key()),
            "from_env": bool(os.environ.get("CURSEFORGE_API_KEY", "").strip())}


def set_cf_key(value):
    value = str(value or "").strip().strip("'\"").strip()
    if not value:
        try:
            CF_KEY_FILE.unlink()
        except OSError:
            pass
        return {"configured": bool(cf_key())}
    if len(value) > 200 or any(c.isspace() for c in value):
        raise PackError("Clé invalide")
    # vérification réelle avant d'enregistrer
    try:
        http_json(CF_API + "/games/432", headers={"x-api-key": value}, timeout=20)
    except PackError as exc:
        if "403" in str(exc) or "401" in str(exc):
            raise PackError("CurseForge refuse cette clé (HTTP 403) : vérifie qu'elle est copiée en entier "
                            "avec le bouton « copier » de la console (elle commence par $2a$10$). "
                            "Pas besoin de clé pour Modrinth ni pour un Server Pack déposé.")
        raise
    eng.STATE.mkdir(parents=True, exist_ok=True)
    tmp = CF_KEY_FILE.with_name(CF_KEY_FILE.name + ".tmp")
    tmp.write_text(value + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, CF_KEY_FILE)
    return {"configured": True}


def cf(path, body=None, timeout=30):
    key = cf_key()
    if not key:
        raise PackError(NO_KEY)
    return http_json(CF_API + path, headers={"x-api-key": key}, body=body, timeout=timeout)


# --------------------------------------------------------------------------- #
# zone de préparation (state/import)
# --------------------------------------------------------------------------- #
_stage_lock = threading.Lock()


def _paths(token):
    if not re.fullmatch(r"[0-9a-f]{16}", str(token or "")):
        raise PackError("Jeton de préparation invalide")
    return STAGING / (token + ".zip"), STAGING / (token + ".json")


def cleanup_staging():
    if not STAGING.is_dir():
        return
    now = time.time()
    for p in STAGING.iterdir():
        try:
            if now - p.stat().st_mtime > STAGING_TTL:
                p.unlink()
        except OSError:
            pass


def save_analysis(a):
    STAGING.mkdir(parents=True, exist_ok=True)
    _, meta = _paths(a["token"])
    eng.write_json(meta, a)


def staged(token):
    _, meta = _paths(token)
    a = eng.read_json(meta, None)
    if not a:
        raise PackError("Préparation introuvable ou expirée : réimporte le modpack.")
    return a


def public(a):
    """Version allégée pour l'interface (sans la liste complète des fichiers)."""
    out = {k: v for k, v in a.items() if k not in ("files", "cf_entries")}
    out["space"] = space_plan(a.get("estimate", 0))
    out["java_ok"] = a.get("java") in eng.JAVA_HOMES
    return out


def staged_list():
    cleanup_staging()
    items = []
    if STAGING.is_dir():
        for meta in STAGING.glob("*.json"):
            a = eng.read_json(meta, None)
            if a and a.get("token"):
                items.append(public(a))
    items.sort(key=lambda x: x.get("created", 0), reverse=True)
    return items


def drop_staged(token):
    archive, meta = _paths(token)
    for p in (archive, meta):
        try:
            p.unlink()
        except OSError:
            pass
    return {"ok": True}


def _new_token():
    return secrets.token_hex(8)


# --------------------------------------------------------------------------- #
# analyse d'une archive
# --------------------------------------------------------------------------- #
def _zip_root(names):
    """Dossier racine unique qui enveloppe tout (server packs zippés avec leur dossier)."""
    tops = set()
    for n in names:
        n = n.lstrip("/")
        if not n:
            continue
        tops.add(n.split("/", 1)[0])
    if len(tops) == 1:
        top = tops.pop()
        if top.lower() in ("mods", "config", "overrides", "defaultconfigs", "kubejs", "libraries", "world"):
            return ""
        if any(n.startswith(top + "/") for n in names):
            return top + "/"
    return ""


def _split_loader(lid):
    """'forge-47.2.0' -> ('forge', '47.2.0') ; 'fabric-loader' (mrpack) géré à part."""
    lid = str(lid or "").lower()
    for name in ("neoforge", "forge", "fabric", "quilt"):
        if lid.startswith(name + "-"):
            return name, lid[len(name) + 1:]
    return "", ""


def find_save(z, prefixes):
    """Sauvegarde Minecraft embarquee dans le pack (saves/<nom>/level.dat) : (nom, taille, autres)."""
    found = {}
    for info in z.infolist():
        if info.is_dir():
            continue
        for pre in prefixes:
            if info.filename.startswith(pre):
                rel = safe_rel(info.filename[len(pre):])
                m = re.match(r"saves/([^/]+)/(.+)$", rel or "", re.I)
                if m:
                    e = found.setdefault(m.group(1), {"size": 0, "lvl": False})
                    e["size"] += info.file_size
                    if m.group(2).lower() == "level.dat":
                        e["lvl"] = True
                break
    cands = {k: v for k, v in found.items() if v["lvl"]}
    if not cands:
        return None, 0, []
    name = max(cands, key=lambda k: cands[k]["size"])
    return name, cands[name]["size"], sorted(k for k in cands if k != name)


def _extract_save(job, z, prefixes, d, counter):
    """Reprend la sauvegarde du pack comme dossier world/ du serveur (jamais d'ecrasement)."""
    name, size, others = find_save(z, prefixes)
    if not name:
        return 0
    dest_root = d / "world"
    if dest_root.exists() and any(dest_root.iterdir()):
        job.add("Le pack contient déjà un dossier world : la sauvegarde « %s » n'est pas copiée." % name)
        return 0
    base = ("saves/" + name + "/").lower()
    written = 0
    for info in z.infolist():
        if info.is_dir():
            continue
        for pre in prefixes:
            if info.filename.startswith(pre):
                rel = safe_rel(info.filename[len(pre):])
                if rel and rel.lower().startswith(base):
                    sub = safe_rel(rel[len(base):])
                    if sub and sub.lower() != "session.lock":
                        dest = dest_root / sub
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        with z.open(info) as src, open(dest, "wb") as out:
                            shutil.copyfileobj(src, out, 1048576)
                        counter(info.file_size)
                        written += 1
                break
    job.add("Sauvegarde « %s » du pack reprise comme monde du serveur (%s, %d fichiers)"
            % (name, eng.human(size), written))
    if others:
        job.add("Autres sauvegardes ignorées : %s" % ", ".join(others))
    return written


def _overrides_size(z, prefixes):
    total, count = 0, 0
    for info in z.infolist():
        if info.is_dir():
            continue
        for pre in prefixes:
            if info.filename.startswith(pre):
                rel = safe_rel(info.filename[len(pre):])
                if rel and not skipped_path(rel):
                    total += info.file_size
                    count += 1
                break
    total += find_save(z, prefixes)[1]
    return total, count


def _peek_jar_loader(z, members, limit=15):
    votes = {"fabric": 0, "forge": 0, "neoforge": 0, "quilt": 0}
    for m in members[:limit]:
        try:
            with zipfile.ZipFile(io.BytesIO(z.read(m))) as inner:
                names = set(inner.namelist())
        except Exception:
            continue
        if "META-INF/neoforge.mods.toml" in names:
            votes["neoforge"] += 1
        elif "META-INF/mods.toml" in names:
            votes["forge"] += 1
        elif "quilt.mod.json" in names:
            votes["quilt"] += 1
        elif "fabric.mod.json" in names:
            votes["fabric"] += 1
    best = max(votes, key=votes.get)
    return best if votes[best] else ""


def _neoforge_mc(lv):
    t = _ver(lv)
    if len(t) >= 2 and t[0] < 26:
        return "1.%d" % t[0] + (".%d" % t[1] if t[1] else "")
    return ""


def analyse_archive(path, source, label=""):
    """Analyse l'archive et produit la fiche de préparation (sans rien installer)."""
    path = Path(path)
    if not zipfile.is_zipfile(path):
        raise PackError("Ce fichier n'est pas une archive zip / mrpack valide.")
    a = {
        "token": path.stem, "source": source, "created": int(time.time()),
        "archive_size": path.stat().st_size, "name": label or path.stem, "version": "",
        "mc": "", "loader": "", "loader_version": "", "installed": False,
        "files": [], "mods_count": 0, "files_size": 0, "overrides_size": 0,
        "overrides": [], "root": "", "skipped": [], "blocked": [], "warnings": [],
        "needs_key": False,
    }
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        root = _zip_root(names)
        if root + "modrinth.index.json" in names or "modrinth.index.json" in names:
            root = root if root + "modrinth.index.json" in names else ""
            _analyse_mrpack(z, root, a)
        elif (root + "manifest.json" in names or "manifest.json" in names) and \
                _is_cf_manifest(z, root + "manifest.json" if root + "manifest.json" in names else "manifest.json"):
            root = root if root + "manifest.json" in names else ""
            _analyse_cf(z, root, a)
        else:
            _analyse_server_pack(z, root, names, a)
        a["root"] = root
    a["java"] = java_for(a["mc"]) if a["mc"] else "17"
    if a["mc"] and _ver(a["mc"]) < (1, 17):
        a["warnings"].append("Version %s : les serveurs < 1.17 attendent Java 8 ou 11 ; "
                             "le démarrage n'est pas garanti." % a["mc"])
    if eng.java_home(a["java"]) is None:
        a["warnings"].append("Java %s sera téléchargé automatiquement à l'installation." % a["java"])
    a["estimate"] = (a["files_size"] + a["overrides_size"]
                     + (0 if a["installed"] else LOADER_OVERHEAD) + WORLD_GROWTH)
    a["suggested_id"] = slugify(a["name"])
    return a


def _is_cf_manifest(z, member):
    try:
        data = json.loads(z.read(member).decode("utf-8", "replace"))
    except Exception:
        return False
    return isinstance(data, dict) and "minecraft" in data and isinstance(data.get("files"), list)


def _analyse_mrpack(z, root, a):
    idx = json.loads(z.read(root + "modrinth.index.json").decode("utf-8", "replace"))
    deps = idx.get("dependencies") or {}
    a["kind"] = "mrpack"
    a["name"] = idx.get("name") or a["name"]
    a["version"] = idx.get("versionId") or ""
    a["mc"] = deps.get("minecraft") or ""
    for key, loader in (("neoforge", "neoforge"), ("forge", "forge"),
                        ("fabric-loader", "fabric"), ("quilt-loader", "quilt")):
        if deps.get(key):
            a["loader"], a["loader_version"] = loader, str(deps[key])
            break
    if not a["loader"]:
        a["loader"] = "vanilla"
    for f in idx.get("files") or []:
        rel = safe_rel(f.get("path"))
        if not rel:
            a["warnings"].append("Chemin refusé : %s" % f.get("path"))
            continue
        env = f.get("env") or {}
        if env.get("server") == "unsupported" or skipped_path(rel):
            a["skipped"].append(rel.split("/")[-1])
            continue
        hashes = f.get("hashes") or {}
        a["files"].append({"path": rel, "urls": list(f.get("downloads") or []),
                           "sha1": hashes.get("sha1") or "", "sha512": hashes.get("sha512") or "",
                           "size": int(f.get("fileSize") or 0)})
    a["files_size"] = sum(f["size"] for f in a["files"])
    a["mods_count"] = sum(1 for f in a["files"] if f["path"].startswith("mods/"))
    a["overrides"] = [root + "overrides/", root + "server-overrides/"]
    a["overrides_size"], _ = _overrides_size(z, a["overrides"])


def _analyse_cf(z, root, a):
    man = json.loads(z.read(root + "manifest.json").decode("utf-8", "replace"))
    mc = man.get("minecraft") or {}
    a["kind"] = "curseforge"
    a["name"] = man.get("name") or a["name"]
    a["version"] = man.get("version") or ""
    a["mc"] = mc.get("version") or ""
    loaders = mc.get("modLoaders") or []
    primary = next((l for l in loaders if l.get("primary")), loaders[0] if loaders else {})
    a["loader"], a["loader_version"] = _split_loader(primary.get("id"))
    if not a["loader"]:
        a["loader"] = "vanilla"
    a["cf_entries"] = [{"projectID": int(e.get("projectID") or 0), "fileID": int(e.get("fileID") or 0),
                        "required": e.get("required", True)} for e in man.get("files") or []]
    a["mods_count"] = len(a["cf_entries"])
    over = (man.get("overrides") or "overrides").strip("/")
    a["overrides"] = [root + over + "/"]
    a["overrides_size"], _ = _overrides_size(z, a["overrides"])
    resolve_cf(a)


def _norm(text):
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def modrinth_twin(name, mc=""):
    """Même modpack publié sur Modrinth (API publique, sans clé) ; None sinon."""
    if not name:
        return None
    facets = [["project_type:modpack"]] + ([["versions:%s" % mc]] if mc else [])
    q = urllib.parse.urlencode({"query": name, "facets": json.dumps(facets), "limit": 5})
    try:
        hits = (http_json(MR_API + "/search?" + q, timeout=15) or {}).get("hits") or []
    except PackError:
        return None
    want = _norm(name)
    for h in hits:
        title = _norm(h.get("title"))
        if title and (title == want or title.startswith(want) or want.startswith(title)):
            return {"slug": h.get("slug"), "title": h.get("title"),
                    "url": "https://modrinth.com/modpack/%s" % h.get("slug")}
    return None


def _cf_unresolved(a, entries, reason):
    """Zip CurseForge sans API : on garde la fiche et on propose les chemins sans clé."""
    a["needs_key"] = True
    a["files_size"] = len(entries) * 2 * MiB   # estimation grossière
    a["warnings"] = [w for w in a["warnings"] if "CurseForge" not in w and "Modrinth" not in w]
    a["warnings"].append(reason + " Sans clé : télécharge le « Server Pack » de ce modpack sur CurseForge "
                         "(page du modpack, onglet Files) et dépose-le ici, il contient déjà tous les mods.")
    a["cf_search"] = "https://www.curseforge.com/minecraft/search?" + urllib.parse.urlencode(
        {"page": 1, "pageSize": 20, "sortBy": "relevancy", "class": "modpacks", "search": a.get("name") or ""})
    twin = modrinth_twin(a.get("name"), a.get("mc"))
    a["modrinth_twin"] = twin
    if twin:
        a["warnings"].append("Ce modpack existe aussi sur Modrinth (%s) : importable directement, sans clé."
                             % twin["title"])
    return a


def resolve_cf(a):
    """Résout les fichiers CurseForge (URL, taille, empreinte) ; sans clé, propose une autre voie."""
    entries = [e for e in a.get("cf_entries") or [] if e.get("fileID")]
    if not entries:
        return a
    if not cf_key():
        return _cf_unresolved(a, entries, "Les mods de ce zip ne sont que des numéros CurseForge : il faut "
                                          "l'API (et donc une clé) pour les télécharger.")
    files, mods = {}, {}
    try:
        ids = [e["fileID"] for e in entries]
        for i in range(0, len(ids), 500):
            data = cf("/mods/files", {"fileIds": ids[i:i + 500]}).get("data") or []
            for f in data:
                files[int(f.get("id"))] = f
        pids = sorted({e["projectID"] for e in entries})
        for i in range(0, len(pids), 500):
            data = cf("/mods", {"modIds": pids[i:i + 500], "filterPcOnly": False}).get("data") or []
            for m in data:
                mods[int(m.get("id"))] = m
    except PackError as exc:
        return _cf_unresolved(a, entries, "API CurseForge indisponible (%s)." % exc)
    a["modrinth_twin"] = None
    a["needs_key"] = False
    a["warnings"] = [w for w in a["warnings"]
                     if "CurseForge" not in w and "Modrinth" not in w and "à la main" not in w]
    a["files"], a["skipped"], a["blocked"] = [], [], []
    for e in entries:
        f = files.get(e["fileID"])
        m = mods.get(e["projectID"]) or {}
        title = m.get("name") or str(e["projectID"])
        if not f:
            a["blocked"].append({"name": title, "file": "", "url": (m.get("links") or {}).get("websiteUrl") or "",
                                 "reason": "fichier introuvable"})
            continue
        class_id = int(m.get("classId") or 6)
        fname = f.get("fileName") or "%s.jar" % e["fileID"]
        if class_id != 6:                       # packs de ressources, shaders, mondes…
            a["skipped"].append(fname)
            continue
        gv = [str(x).lower() for x in f.get("gameVersions") or []]
        if "client" in gv and "server" not in gv:
            a["skipped"].append(fname)
            continue
        sha1 = next((h.get("value") for h in f.get("hashes") or [] if h.get("algo") == 1), "")
        url = f.get("downloadUrl")
        if not url:
            a["blocked"].append({"name": title, "file": fname,
                                 "url": ((m.get("links") or {}).get("websiteUrl") or "") + "/files/%d" % e["fileID"],
                                 "reason": "distribution interdite par l'auteur"})
            continue
        rel = safe_rel("mods/" + fname)
        if rel:
            a["files"].append({"path": rel, "urls": [url], "sha1": sha1, "sha512": "",
                               "size": int(f.get("fileLength") or 0), "title": title})
    a["files_size"] = sum(f["size"] for f in a["files"]) + sum(2 * MiB for _ in a["blocked"])
    a["mods_count"] = len(a["files"])
    if a["blocked"]:
        a["warnings"].append("%d mod(s) à télécharger à la main (l'auteur bloque le téléchargement "
                             "automatique) : dépose-les ensuite dans l'onglet Mods." % len(a["blocked"]))
    a["estimate"] = (a["files_size"] + a["overrides_size"] + LOADER_OVERHEAD + WORLD_GROWTH)
    return a


def _analyse_server_pack(z, root, names, a):
    rels = [n[len(root):] for n in names if n.startswith(root)]
    files = [r for r in rels if r and not r.endswith("/")]
    a["kind"] = "serverpack"
    a["overrides"] = [root]
    a["overrides_size"], _ = _overrides_size(z, [root])
    jars = [r for r in files if r.startswith("mods/") and r.endswith(".jar")]
    a["mods_count"] = len(jars)
    if not jars and not any(r.endswith(".jar") for r in files):
        raise PackError("Archive non reconnue : ni modrinth.index.json, ni manifest.json, ni dossier mods/.")

    loader, lv, mc = "", "", ""
    # 1. variables.txt (scripts de server pack ATM / BMC)
    if "variables.txt" in files:
        txt = z.read(root + "variables.txt").decode("utf-8", "replace")
        kv = dict(re.findall(r"^\s*([A-Z_]+)\s*=\s*\"?([^\"\n]*)\"?", txt, re.M))
        mc = kv.get("MINECRAFT_VERSION", "")
        loader = kv.get("MODLOADER", "").lower()
        lv = kv.get("MODLOADER_VERSION", "")
    # 1b. forge-auto-install.txt / server_starter.conf (server.jar « auto-installeur »)
    for conf in ("forge-auto-install.txt", "server_starter.conf"):
        if conf in files and not mc:
            txt = z.read(root + conf).decode("utf-8", "replace")
            kv = {k.lower(): v.strip().strip("\"'") for k, v in
                  re.findall(r"^\s*([A-Za-z_.]+)\s*[=:]\s*(.*?)\s*$", txt, re.M)}
            mc = kv.get("minecraftversion") or kv.get("minecraft_version") or ""
            if not re.match(r"^1\.\d+(\.\d+)?$", mc):
                mc = ""
            lt = (kv.get("loadertype") or kv.get("modloader") or "").lower()
            if lt in ("forge", "neoforge", "fabric", "quilt"):
                loader = lt
            v = kv.get("loaderversion") or kv.get("forgeversion") or ""
            lv = "" if v.lower() in ("", "latest", "recommended") else v
    # 2. bibliothèques déjà installées
    for r in files:
        m = re.match(r"libraries/net/minecraftforge/forge/(1\.[\d.]+)-([\d.]+)/", r)
        if m:
            loader, mc, lv = "forge", m.group(1), m.group(2)
            break
        m = re.match(r"libraries/net/neoforged/neoforge/([\d.]+(?:-beta)?)/", r)
        if m:
            loader, lv = "neoforge", m.group(1)
            mc = mc or _neoforge_mc(lv)
            break
        m = re.match(r"libraries/net/fabricmc/fabric-loader/([\d.]+)/", r)
        if m:
            loader, lv = "fabric", m.group(1)
    # 3. installeur livré dans le pack
    if not loader:
        for r in files:
            base = r.split("/")[-1]
            m = re.match(r"neoforge-([\d.]+(?:-beta)?)-installer\.jar$", base)
            if m:
                loader, lv = "neoforge", m.group(1)
                mc = mc or _neoforge_mc(lv)
                break
            m = re.match(r"forge-(1\.[\d.]+)-([\d.]+)-installer\.jar$", base)
            if m:
                loader, mc, lv = "forge", m.group(1), m.group(2)
                break
    # 4. métadonnées des mods
    if not loader:
        loader = _peek_jar_loader(z, [root + j for j in jars])
        if loader:
            a["warnings"].append("Loader déduit des mods (%s) : vérifie la version de jeu et du loader."
                                 % LOADER_LABEL.get(loader, loader))
    if loader == "neoforge" and mc == "1.20.1":
        pass  # NeoForge 1.20.1 se publie sous net.neoforged:forge, géré à l'installation
    a["loader"], a["loader_version"], a["mc"] = loader or "", lv, mc
    a["installed"] = ("run.sh" in files and any(r.startswith("libraries/") for r in files)) or \
        any(r in files for r in ("fabric-server-launch.jar", "quilt-server-launch.jar"))
    if not mc:
        a["warnings"].append("Version de Minecraft introuvable dans le pack : indique-la avant de créer le serveur.")
    a["files_size"] = 0


# --------------------------------------------------------------------------- #
# réception : dépôt, lien, code
# --------------------------------------------------------------------------- #
def _check_room(incoming):
    free = free_space()
    if free < incoming + MIN_FREE_AFTER:
        raise PackError("Pas assez de place pour recevoir l'archive : %s libres, %s nécessaires "
                        "(archive + %s de réserve)." % (eng.human(free), eng.human(incoming + MIN_FREE_AFTER),
                                                       eng.human(MIN_FREE_AFTER)))


def receive_upload(stream, length, name):
    name = str(name or "modpack.zip").split("/")[-1].split("\\")[-1]
    if not re.search(r"\.(zip|mrpack)$", name, re.I):
        raise PackError("Formats acceptés : .zip ou .mrpack")
    if length <= 0:
        raise PackError("Fichier vide")
    if length > MAX_ARCHIVE:
        raise PackError("Archive trop grosse (max %s)" % eng.human(MAX_ARCHIVE))
    _check_room(length)
    STAGING.mkdir(parents=True, exist_ok=True)
    token = _new_token()
    archive, _ = _paths(token)
    part = Path(str(archive) + ".part")
    left = length
    try:
        with open(part, "wb") as fh:
            while left > 0:
                chunk = stream.read(min(1048576, left))
                if not chunk:
                    raise PackError("Envoi interrompu")
                fh.write(chunk)
                left -= len(chunk)
        os.replace(part, archive)
        label = re.sub(r"\.(zip|mrpack)$", "", name, flags=re.I)
        a = analyse_archive(archive, "dépôt : " + name, label)
        save_analysis(a)
        return public(a)
    except Exception:
        for p in (part, archive):
            try:
                p.unlink()
            except OSError:
                pass
        raise


def classify(text):
    t = str(text or "").strip()
    m = re.search(r"modrinth\.com/(?:modpack|project)/([\w.\-]+)(?:/version/([\w.\-+]+))?", t)
    if m:
        return {"type": "modrinth", "slug": m.group(1), "version": m.group(2) or ""}
    m = re.search(r"curseforge\.com/minecraft/modpacks/([\w\-]+)(?:/(?:files|download)/(\d+))?", t)
    if m:
        return {"type": "cf-project", "slug": m.group(1), "file": int(m.group(2) or 0)}
    if re.fullmatch(r"\d{4,9}", t):
        return {"type": "cf-project", "id": int(t), "file": 0}
    raise PackError("Je ne reconnais pas ce texte : colle un lien Modrinth/CurseForge, "
                    "ou un identifiant de projet CurseForge.")


def fetch_remote(job, text):
    """Job : récupère un modpack distant dans la zone de préparation et l'analyse."""
    src = classify(text)
    if src["type"] == "cf-project" and src.get("slug") and not cf_key():
        twin = modrinth_twin(src["slug"].replace("-", " "))
        if not twin:
            raise PackError("Pas de clé CurseForge et pas de version Modrinth de « %s ». %s" % (src["slug"], NO_KEY))
        job.add("Pas de clé CurseForge : version Modrinth trouvée, %s" % twin["title"])
        src = {"type": "modrinth", "slug": twin["slug"], "version": ""}
    elif src["type"] == "cf-project" and not cf_key():
        raise PackError(NO_KEY)
    STAGING.mkdir(parents=True, exist_ok=True)
    token = _new_token()
    archive, _ = _paths(token)
    label, origin = "", ""
    job.phase_set("Recherche du modpack", str(text)[:80])

    def fetch(url, headers=None, expected=0):
        _check_room(expected or 300 * MiB)
        got = {"n": 0}

        def on(n):
            got["n"] += n
            job.progress(got["n"], expected or None)
        job.phase_set("Téléchargement", url.split("?")[0].split("/")[-1][:80])
        download(url, archive, headers=headers, on_chunk=on, limit=MAX_ARCHIVE,
                 cancelled=lambda: job.cancelled)

    if src["type"] == "modrinth":
        versions = http_json(MR_API + "/project/%s/version" % urllib.parse.quote(src["slug"]))
        if not versions:
            raise PackError("Aucune version publiée pour ce modpack Modrinth.")
        ver = None
        if src["version"]:
            ver = next((v for v in versions if src["version"] in (v.get("id"), v.get("version_number"))), None)
        if not ver:
            releases = [v for v in versions if v.get("version_type") == "release"]
            ver = (releases or versions)[0]
        files = [f for f in ver.get("files") or [] if str(f.get("filename", "")).endswith(".mrpack")]
        f = next((x for x in files if x.get("primary")), files[0] if files else None)
        if not f:
            raise PackError("Cette version Modrinth ne contient pas de .mrpack.")
        label = ver.get("name") or src["slug"]
        origin = "Modrinth : %s %s" % (src["slug"], ver.get("version_number") or "")
        job.add("Modrinth : %s (%s)" % (label, eng.human(f.get("size"))))
        fetch(f["url"], expected=int(f.get("size") or 0))
        sha = (f.get("hashes") or {}).get("sha512")
        if sha and file_hash(archive, "sha512") != sha:
            archive.unlink()
            raise PackError("Empreinte du .mrpack invalide après téléchargement.")

    else:
        if not src.get("id") and src.get("file"):
            # lien « …/files/<id> » : le fichier donne le projet, sans passer par la recherche
            got = cf("/mods/files", {"fileIds": [src["file"]]}).get("data") or []
            if got:
                src["id"] = int(got[0].get("modId") or 0)
        if src.get("id"):
            mod = cf("/mods/%d" % src["id"]).get("data") or {}
        else:
            q = urllib.parse.urlencode({"gameId": 432, "classId": 4471, "slug": src["slug"]})
            try:
                hits = cf("/mods/search?" + q).get("data") or []
            except PackError as exc:
                if "403" not in str(exc):
                    raise
                raise PackError("CurseForge refuse la recherche par nom avec ta clé. Colle plutôt le lien "
                                "d'un fichier (…/files/<numéro>) ou le Project ID (page du modpack, "
                                "« More Details »).")
            if not hits:
                raise PackError("Modpack CurseForge introuvable : %s" % src["slug"])
            mod = hits[0]
        mid = int(mod.get("id"))
        if src.get("file"):
            fi = cf("/mods/%d/files/%d" % (mid, src["file"])).get("data") or {}
        else:
            lst = cf("/mods/%d/files?pageSize=50" % mid).get("data") or []
            lst.sort(key=lambda f: f.get("fileDate") or "", reverse=True)
            rel = [f for f in lst if f.get("releaseType") == 1 and not f.get("isServerPack")]
            fi = (rel or [f for f in lst if not f.get("isServerPack")] or lst or [{}])[0]
        if not fi.get("id"):
            raise PackError("Aucun fichier trouvé pour ce modpack.")
        label = mod.get("name") or src.get("slug") or str(mid)
        target = fi
        if fi.get("serverPackFileId"):
            sp = cf("/mods/%d/files/%d" % (mid, int(fi["serverPackFileId"]))).get("data") or {}
            if sp.get("id"):
                target = sp
                job.add("Server pack officiel disponible : %s" % sp.get("fileName"))
        url = target.get("downloadUrl")
        if not url:
            try:
                url = cf("/mods/%d/files/%d/download-url" % (mid, int(target["id"]))).get("data")
            except PackError:
                url = None
        if not url:
            raise PackError("L'auteur de %s interdit le téléchargement par l'API. Télécharge le zip "
                            "(server pack de préférence) depuis CurseForge et dépose-le ici." % label)
        origin = "CurseForge : %s (%s)" % (label, target.get("displayName") or target.get("fileName"))
        job.add(origin)
        fetch(url, expected=int(target.get("fileLength") or 0))

    job.phase_set("Analyse du modpack")
    try:
        a = analyse_archive(archive, origin, label)
    except Exception:
        try:
            archive.unlink()
        except OSError:
            pass
        raise
    save_analysis(a)
    job.add("Prêt : %s %s · Minecraft %s · %s · %d mods · ~%s à installer"
            % (a["name"], a["version"], a["mc"] or "?", LOADER_LABEL.get(a["loader"], a["loader"] or "?"),
               a["mods_count"], eng.human(a["estimate"])))
    return a["token"]


def reanalyse(token):
    a = staged(token)
    if a.get("kind") == "curseforge":
        resolve_cf(a)
        save_analysis(a)
    return public(a)


def blank(loader, mc, name):
    """Monde vierge : un loader (ou vanilla) sans modpack."""
    loader = str(loader or "").lower()
    if loader not in LOADER_LABEL:
        raise PackError("Loader inconnu : %s" % loader)
    mc = str(mc or "").strip()
    if not re.fullmatch(r"\d+\.\d+(\.\d+)?", mc):
        raise PackError("Version de Minecraft invalide (ex. 1.21.1)")
    STAGING.mkdir(parents=True, exist_ok=True)
    name = str(name or "").strip()[:60] or "Survie %s" % mc
    a = {"token": _new_token(), "source": "monde vierge", "created": int(time.time()), "kind": "blank",
         "archive_size": 0, "name": name, "version": "", "mc": mc, "loader": loader,
         "loader_version": "", "installed": False, "files": [], "mods_count": 0, "files_size": 0,
         "overrides_size": 0, "overrides": [], "root": "", "skipped": [], "blocked": [],
         "warnings": [], "needs_key": False}
    a["java"] = java_for(mc)
    a["estimate"] = LOADER_OVERHEAD + WORLD_GROWTH
    a["suggested_id"] = slugify(name)
    if eng.java_home(a["java"]) is None:
        a["warnings"].append("Java %s sera téléchargé automatiquement à l'installation." % a["java"])
    save_analysis(a)
    return public(a)


# --------------------------------------------------------------------------- #
# loaders
# --------------------------------------------------------------------------- #
def resolve_loader_version(loader, mc, lv=""):
    if lv or loader == "vanilla":
        return lv
    if loader == "fabric":
        data = http_json("https://meta.fabricmc.net/v2/versions/loader/%s" % mc)
        stable = [d["loader"]["version"] for d in data if (d.get("loader") or {}).get("stable")]
        if stable or data:
            return (stable or [data[0]["loader"]["version"]])[0]
    elif loader == "quilt":
        data = http_json("https://meta.quiltmc.org/v3/versions/loader/%s" % mc)
        vers = [d["loader"]["version"] for d in data if "beta" not in d["loader"]["version"]]
        if vers or data:
            return (vers or [data[0]["loader"]["version"]])[0]
    elif loader == "forge":
        promos = http_json("https://files.minecraftforge.net/net/minecraftforge/forge/promotions_slim.json")
        promos = promos.get("promos") or {}
        v = promos.get(mc + "-recommended") or promos.get(mc + "-latest")
        if v:
            return v
    elif loader == "neoforge":
        if mc == "1.20.1":
            vers = http_json("https://maven.neoforged.net/api/maven/versions/releases/net/neoforged/forge")
            vers = [v[len("1.20.1-"):] for v in vers.get("versions") or [] if v.startswith("1.20.1-")]
        else:
            t = _ver(mc)
            prefix = ("%d.%d." % (t[1], t[2] if len(t) > 2 else 0)) if t and t[0] == 1 else mc + "."
            vers = http_json("https://maven.neoforged.net/api/maven/versions/releases/net/neoforged/neoforge")
            vers = [v for v in vers.get("versions") or [] if v.startswith(prefix)]
        stable = [v for v in vers if "beta" not in v and "alpha" not in v]
        if stable or vers:
            return (stable or vers)[-1]
    raise PackError("Aucune version de %s trouvée pour Minecraft %s." % (LOADER_LABEL.get(loader, loader), mc))


def _run_installer(job, d, cmd, java, label):
    env = eng.java_env({"java": java})
    job.phase_set("Installation de %s" % label)
    job.add("$ %s" % " ".join(cmd[1:]))
    proc = subprocess.Popen(cmd, cwd=str(d), env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, errors="replace")
    job.procs = [proc]
    tail, n = [], 0
    deadline = time.time() + 1500
    for line in proc.stdout:
        n += 1
        line = line.rstrip()
        tail = (tail + [line])[-25:]
        if n % 40 == 0:
            job.phase_set("Installation de %s" % label, "%d lignes" % n)
        if job.cancelled:
            proc.terminate()
            raise eng.JobCancelled()
        if time.time() > deadline:
            proc.kill()
            raise PackError("Installation de %s trop longue, abandon." % label)
    rc = proc.wait()
    job.procs = []
    if rc != 0:
        raise PackError("L'installeur %s a échoué (code %s) :\n%s" % (label, rc, "\n".join(tail[-12:])))
    job.add("%s installé" % label)


def install_loader(job, d, loader, mc, lv, java):
    """Installe le loader dans d ; renvoie la commande de lancement (relative à d)."""
    java_bin = os.path.join(eng.ensure_java(java, job), "bin", "java")
    label = "%s %s" % (LOADER_LABEL.get(loader, loader), lv or mc)
    cancelled = lambda: job.cancelled  # noqa: E731
    if loader == "fabric":
        inst = http_json("https://meta.fabricmc.net/v2/versions/installer")
        iv = next((x["version"] for x in inst if x.get("stable")), inst[0]["version"])
        job.phase_set("Installation de %s" % label)
        download("https://meta.fabricmc.net/v2/versions/loader/%s/%s/%s/server/jar" % (mc, lv, iv),
                 d / "fabric-server-launch.jar", cancelled=cancelled)
        job.add("%s installé (lanceur serveur Fabric)" % label)
        return {"jar": "fabric-server-launch.jar"}
    if loader == "quilt":
        meta = http_text("https://maven.quiltmc.org/repository/release/org/quiltmc/quilt-installer/maven-metadata.xml")
        m = re.search(r"<release>([^<]+)</release>", meta)
        if not m:
            raise PackError("Version de l'installeur Quilt introuvable.")
        iv = m.group(1)
        jar = d / ".quilt-installer.jar"
        download("https://maven.quiltmc.org/repository/release/org/quiltmc/quilt-installer/%s/quilt-installer-%s.jar"
                 % (iv, iv), jar, cancelled=cancelled)
        _run_installer(job, d, [java_bin, "-jar", jar.name, "install", "server", mc, lv,
                                "--download-server", "--install-dir=."], java, label)
        jar.unlink()
        return {"jar": "quilt-server-launch.jar"}
    if loader in ("forge", "neoforge"):
        if loader == "forge":
            url = ("https://maven.minecraftforge.net/net/minecraftforge/forge/%s-%s/forge-%s-%s-installer.jar"
                   % (mc, lv, mc, lv))
        elif mc == "1.20.1":
            url = ("https://maven.neoforged.net/releases/net/neoforged/forge/1.20.1-%s/forge-1.20.1-%s-installer.jar"
                   % (lv, lv))
        else:
            url = ("https://maven.neoforged.net/releases/net/neoforged/neoforge/%s/neoforge-%s-installer.jar"
                   % (lv, lv))
        jar = d / ".installer.jar"
        job.phase_set("Téléchargement de l'installeur %s" % label)
        download(url, jar, cancelled=cancelled)
        _run_installer(job, d, [java_bin, "-jar", jar.name, "--installServer"], java, label)
        for leftover in (jar, d / ".installer.jar.log", d / "installer.log"):
            try:
                leftover.unlink()
            except OSError:
                pass
        if (d / "run.sh").exists():
            return {"run_sh": True}
        cands = sorted(p.name for p in d.glob("*.jar")
                       if re.match(r"(neo)?forge-.*\.jar$", p.name) and "installer" not in p.name)
        if not cands:
            raise PackError("Installation de %s : aucun lanceur produit." % label)
        return {"jar": cands[-1]}
    if loader == "vanilla":
        man = http_json("https://piston-meta.mojang.com/mc/game/version_manifest_v2.json")
        v = next((x for x in man.get("versions") or [] if x.get("id") == mc), None)
        if not v:
            raise PackError("Version vanilla inconnue : %s" % mc)
        srv = (http_json(v["url"]).get("downloads") or {}).get("server")
        if not srv:
            raise PackError("Pas de serveur officiel pour %s" % mc)
        job.phase_set("Téléchargement du serveur vanilla %s" % mc)
        download(srv["url"], d / "server.jar", cancelled=cancelled)
        if srv.get("sha1") and file_hash(d / "server.jar", "sha1") != srv["sha1"]:
            raise PackError("Empreinte du server.jar vanilla invalide")
        return {"jar": "server.jar"}
    raise PackError("Loader inconnu : %s" % loader)


def write_launch(d, launch, ram):
    """Mémoire et options JVM ; renvoie la commande de lancement du catalogue."""
    mem = "-Xms%dG -Xmx%dG" % (ram, ram)
    if launch.get("run_sh"):
        (d / "user_jvm_args.txt").write_text(
            "# Ecrit par le panneau : memoire et options de la JVM\n%s %s\n" % (mem, JVM_FLAGS))
        os.chmod(d / "run.sh", 0o755)
        return "./run.sh nogui"
    script = d / "panel-start.sh"
    script.write_text("#!/bin/sh\n# Ecrit par le panneau : memoire et options de la JVM\n"
                      "exec java %s %s -jar %s nogui\n" % (mem, JVM_FLAGS, launch["jar"]))
    os.chmod(script, 0o755)
    return "./panel-start.sh"


# --------------------------------------------------------------------------- #
# installation (job)
# --------------------------------------------------------------------------- #
def _props_escape(value):
    out = []
    for ch in str(value):
        if ord(ch) < 128:
            out.append(ch)
        else:  # \uXXXX (paires de substitution au-delà du BMP), lu à l'identique par Java
            b = ch.encode("utf-16-be")
            for i in range(0, len(b), 2):
                out.append("\\u%02x%02x" % (b[i], b[i + 1]))
    return "".join(out)


def write_properties(d, opts, name):
    props = d / "server.properties"
    lines = props.read_text(errors="replace").splitlines() if props.exists() else []
    want = {
        "motd": _props_escape((opts.get("motd") or name)[:59]),
        "difficulty": opts.get("difficulty") if opts.get("difficulty") in
        ("peaceful", "easy", "normal", "hard") else "normal",
        "gamemode": "survival",
        "online-mode": "true",
        "white-list": "true",
        "enforce-whitelist": "true",
        "view-distance": "8",
        "simulation-distance": "6",
        "max-players": "20",
        "spawn-protection": "0",
        "allow-flight": "true",
    }
    seed = str(opts.get("seed") or "").strip()
    if seed:
        want["level-seed"] = _props_escape(seed[:64])
    seen, out = set(), []
    for line in lines:
        key = line.split("=", 1)[0].strip()
        if key in want:
            out.append("%s=%s" % (key, want[key]))
            seen.add(key)
        elif line.strip():
            out.append(line)
    for k, v in want.items():
        if k not in seen:
            out.append("%s=%s" % (k, v))
    props.write_text("\n".join(out) + "\n")


def copy_access(d, source_id):
    """Reprend whitelist et opérateurs d'un monde existant (mêmes joueurs, mêmes admins)."""
    if not source_id:
        return []
    try:
        src = eng.wdir(eng.world(source_id))
    except eng.JobError:
        return []
    copied = []
    for name in ("whitelist.json", "ops.json", "banned-players.json", "banned-ips.json"):
        if (src / name).is_file():
            shutil.copy2(src / name, d / name)
            copied.append(name)
    return copied


# Joueurs habituels : autorisés d'office sur chaque nouveau monde (state/regulars.json, page Réglages).
def regulars():
    data = eng.read_json(REGULARS_FILE, [])
    return [x for x in data if isinstance(x, dict) and x.get("uuid") and x.get("name")] if isinstance(data, list) else []


def welcome_regulars(d, job):
    """Ajoute les joueurs habituels à la liste blanche d'un nouveau monde, et aux opérateurs ceux qui le sont."""
    for filename, people, extra in (("whitelist.json", regulars(), {}),
                                    ("ops.json", [x for x in regulars() if x.get("op")],
                                     {"level": 4, "bypassesPlayerLimit": False})):
        entries = eng.read_json(d / filename, [])
        entries = entries if isinstance(entries, list) else []
        known = {str(e.get("uuid", "")).lower() for e in entries if isinstance(e, dict)}
        new = [dict({"uuid": x["uuid"], "name": x["name"]}, **extra) for x in people if x["uuid"] not in known]
        if new:
            eng.write_json(d / filename, entries + new)
            job.add("%s : %s" % ("Autorisés" if filename == "whitelist.json" else "Opérateurs",
                                 ", ".join(x["name"] for x in new)))


def disable_client_only(d, job):
    mods = d / "mods"
    if not mods.is_dir():
        return []
    off = []
    for jar in sorted(mods.glob("*.jar")):
        modid, env = "", ""
        try:
            with zipfile.ZipFile(jar) as z:
                names = set(z.namelist())
                if "fabric.mod.json" in names:
                    data = json.loads(z.read("fabric.mod.json").decode("utf-8", "replace"), strict=False)
                    modid, env = str(data.get("id") or ""), str(data.get("environment") or "")
                elif "quilt.mod.json" in names:
                    data = json.loads(z.read("quilt.mod.json").decode("utf-8", "replace"), strict=False)
                    modid = str((data.get("quilt_loader") or {}).get("id") or "")
                    env = str((data.get("minecraft") or {}).get("environment") or "")
                else:
                    for entry in ("META-INF/neoforge.mods.toml", "META-INF/mods.toml"):
                        if entry in names:
                            m = re.search(r'modId\s*=\s*"([^"]+)"', z.read(entry).decode("utf-8", "replace"))
                            modid = m.group(1) if m else ""
                            break
        except Exception:
            continue
        if env == "client" or modid.lower() in CLIENT_ONLY_IDS:
            target = jar.with_name(jar.name + ".disabled")
            if not target.exists():
                os.replace(jar, target)
                off.append(jar.name)
    if off:
        job.add("Mods client désactivés (%d) : %s" % (len(off), ", ".join(off)))
    return off


def _extract(job, z, prefixes, d, counter):
    written = 0
    for info in z.infolist():
        if info.is_dir():
            continue
        rel = None
        for pre in prefixes:
            if info.filename.startswith(pre):
                rel = safe_rel(info.filename[len(pre):])
                break
        if not rel or skipped_path(rel):
            continue
        dest = d / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        with z.open(info) as src, open(dest, "wb") as out:
            while True:
                chunk = src.read(1048576)
                if not chunk:
                    break
                out.write(chunk)
                counter(len(chunk))
        if rel.endswith(".sh"):
            os.chmod(dest, 0o755)
        written += 1
    return written


def _download_files(job, files, d, counter):
    failed = []
    lock = threading.Lock()

    def one(f):
        dest = d / f["path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        last = ""
        for url in f["urls"]:
            try:
                download(url, dest, cancelled=lambda: job.cancelled,
                         on_chunk=lambda n: counter(n))
                if f.get("sha512") and file_hash(dest, "sha512") != f["sha512"]:
                    raise PackError("empreinte SHA-512 invalide")
                if f.get("sha1") and file_hash(dest, "sha1") != f["sha1"]:
                    raise PackError("empreinte SHA-1 invalide")
                return None
            except eng.JobCancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                last = str(exc)
                try:
                    dest.unlink()
                except OSError:
                    pass
        return "%s : %s" % (f["path"].split("/")[-1], last or "aucune URL")

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs = [pool.submit(one, f) for f in files]
        done = 0
        for fut in as_completed(futs):
            err = fut.result()
            done += 1
            if err:
                with lock:
                    failed.append(err)
            job.detail = "%d / %d fichiers" % (done, len(files))
    return failed


def validate_new_id(wid):
    wid = str(wid or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,30}", wid):
        raise PackError("Identifiant invalide : minuscules, chiffres, tirets (2 à 31 caractères).")
    for w in eng.worlds():
        if w.get("id") == wid:
            raise PackError("Un monde porte déjà l'identifiant « %s »." % wid)
        p = str(w.get("prefix") or "")
        if p == wid or p.startswith(wid + "_") or p.startswith(wid + "-") \
                or wid.startswith(p + "_") or wid.startswith(p + "-"):
            raise PackError("Identifiant trop proche du monde « %s » (les sauvegardes se mélangeraient)."
                            % w.get("name"))
    if (SERVERS_ROOT / wid).exists():
        raise PackError("Le dossier %s existe déjà." % (SERVERS_ROOT / wid))
    return wid


def install(job, token, opts):
    eng.require_eula()
    a = staged(token)
    wid = validate_new_id(opts.get("id"))
    name = str(opts.get("name") or a.get("name") or wid).strip()[:60]
    try:
        ram = int(opts.get("ram") or DEFAULT_RAM)
    except (TypeError, ValueError):
        ram = DEFAULT_RAM
    ram = max(MIN_RAM, min(MAX_RAM, ram))
    loader = str(opts.get("loader") or a.get("loader") or "").lower()
    mc = str(opts.get("mc") or a.get("mc") or "").strip()
    lv = str(opts.get("loader_version") or a.get("loader_version") or "").strip()
    if loader not in LOADER_LABEL:
        raise PackError("Loader inconnu ou non détecté : choisis-le avant de créer le serveur.")
    if not re.fullmatch(r"\d+\.\d+(\.\d+)?", mc):
        raise PackError("Version de Minecraft inconnue : indique-la avant de créer le serveur.")
    if a.get("needs_key"):
        raise PackError("Les mods CurseForge ne sont pas encore résolus : " + NO_KEY)
    java = str(opts.get("java") or java_for(mc))
    if java not in eng.JAVA_HOMES:
        raise PackError("Java %s n'est pas pris en charge." % java)
    archive, _ = _paths(token)
    if a.get("kind") != "blank" and not archive.exists():
        raise PackError("Archive de préparation absente : réimporte le modpack.")

    save, save_plan = str(opts.get("save") or ""), {"need": 0}
    if save:
        import saves        # import tardif : saves importe ce module
        save_plan = saves.plan(save, mc)

    # -- espace ------------------------------------------------------------- #
    job.phase_set("Contrôle de l'espace disque")
    plan = space_plan(a.get("estimate", 0) + save_plan["need"] + len(opts.get("mods") or []) * 8 * MiB)
    job.add("Espace : %s libres, ~%s à installer (jeu compris), %s de réserve gardés"
            % (eng.human(plan["free"]), eng.human(plan["estimate"]), eng.human(plan["reserve"])))
    if not plan["ok"]:
        raise PackError("Espace insuffisant : %s libres, il en faut %s (installation ~%s + réserve %s). "
                        "Archive un monde pour libérer de la place."
                        % (eng.human(plan["free"]), eng.human(plan["need"]), eng.human(plan["estimate"]),
                           eng.human(plan["reserve"])))

    SERVERS_ROOT.mkdir(parents=True, exist_ok=True)
    tmp = SERVERS_ROOT / (".installing-" + wid)
    final = SERVERS_ROOT / wid
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    total = int(a.get("overrides_size", 0)) + int(a.get("files_size", 0))
    progress = {"n": 0}
    plock = threading.Lock()

    def counter(n):
        with plock:
            progress["n"] += n
        if job.cancelled:
            raise eng.JobCancelled()

    report = {"failed": [], "disabled": [], "access": []}
    try:
        # -- fichiers du pack ---------------------------------------------- #
        if a.get("kind") != "blank":
            job.phase_set("Extraction des fichiers du pack")
            job.progress(0, total or None)
            with zipfile.ZipFile(archive) as z:
                prefixes = a.get("overrides") or [""]
                n = _extract(job, z, prefixes, tmp, counter)
                if not save:
                    _extract_save(job, z, prefixes, tmp, counter)
            job.add("%d fichiers du pack copiés" % n)
            job.progress(progress["n"], total or None)
            files = a.get("files") or []
            if files:
                job.phase_set("Téléchargement des mods", "0 / %d fichiers" % len(files))
                stop = threading.Event()

                def ticker():
                    while not stop.wait(1.0):
                        try:
                            job.progress(progress["n"], total or None)
                        except eng.JobCancelled:
                            return
                t = threading.Thread(target=ticker, daemon=True)
                t.start()
                try:
                    report["failed"] = _download_files(job, files, tmp, counter)
                finally:
                    stop.set()
                job.progress(progress["n"], total or None)
                job.add("%d fichiers téléchargés et vérifiés" % (len(files) - len(report["failed"])))
                if report["failed"]:
                    raise PackError("%d téléchargement(s) en échec :\n%s"
                                    % (len(report["failed"]), "\n".join(report["failed"][:15])))
            report["disabled"] = disable_client_only(tmp, job)

        # -- loader -------------------------------------------------------- #
        if a.get("installed") and ((tmp / "run.sh").exists() or (tmp / "fabric-server-launch.jar").exists()
                                   or (tmp / "quilt-server-launch.jar").exists()):
            job.add("Loader déjà installé dans le server pack")
            if (tmp / "run.sh").exists() and (tmp / "libraries").is_dir():
                launch = {"run_sh": True}
            else:
                launch = {"jar": "fabric-server-launch.jar" if (tmp / "fabric-server-launch.jar").exists()
                          else "quilt-server-launch.jar"}
        else:
            job.phase_set("Version du loader")
            lv = resolve_loader_version(loader, mc, lv)
            launch = install_loader(job, tmp, loader, mc, lv, java)
        # -- mods choisis à la création (Modrinth / CurseForge, dépendances incluses) -- #
        picks = opts.get("mods") or []
        if picks:
            import mods as modman  # import tardif : mods importe ce module à la demande
            t = modman.target_of(loader, mc)
            if not t["ok"]:
                job.add("Mods choisis ignorés : un monde %s n'en charge pas." % LOADER_LABEL.get(loader, loader))
            else:
                seen, added, failed = set(), [], []
                for i, m in enumerate(picks, 1):
                    if job.cancelled:
                        raise eng.JobCancelled()
                    job.phase_set("Ajout des mods choisis", "%d / %d · %s" % (i, len(picks), m.get("title") or m["id"]))
                    try:
                        added += modman.install_into(tmp / "mods", t, m["source"], m["id"], log=job.add, seen=seen)
                    except Exception as exc:  # noqa: BLE001
                        failed.append("%s : %s" % (m.get("title") or m["id"], exc))
                job.add("Mods choisis : %d fichiers ajoutés (dépendances comprises)" % len(added))
                for f in failed:
                    job.add("Non installé : " + f)
                report["picked_failed"] = failed
                report["disabled"] += disable_client_only(tmp, job)
        command = write_launch(tmp, launch, ram)
        if save:
            import lifecycle
            report["save"] = saves.place(save, tmp, mc, opts.get("save_owner"), job)
            lifecycle._clean_rules(tmp, loader, job)

        # -- réglages ------------------------------------------------------ #
        job.phase_set("Réglages du serveur")
        write_properties(tmp, opts, name)
        if save:
            props = tmp / "server.properties"
            props.write_text(re.sub(r"(?m)^level-name=.*\n?", "", props.read_text()) + "level-name=world\n")
        report["access"] = copy_access(tmp, opts.get("copy_access"))
        welcome_regulars(tmp, job)
        if report["access"]:
            job.add("Repris de %s : %s" % (opts.get("copy_access"), ", ".join(report["access"])))
        (tmp / "eula.txt").write_text("eula=true\n")
        (tmp / "panel-pack.json").write_text(json.dumps({
            "name": a.get("name"), "version": a.get("version"), "source": a.get("source"),
            "kind": a.get("kind"), "mc": mc, "loader": loader, "loader_version": lv,
            "installed_at": int(time.time()), "ram_gb": ram,
            "blocked": a.get("blocked") or [], "disabled": report["disabled"],
            **({"save": report["save"]} if save else {}),
        }, indent=2, ensure_ascii=False))
        os.replace(tmp, final)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise

    # -- catalogue --------------------------------------------------------- #
    label = "%s %s%s" % (LOADER_LABEL[loader], mc, (" (%s)" % lv) if lv else "")
    if a.get("kind") != "blank":
        label = "%s · %s" % (a.get("name") or name, label)
    entry = {
        "id": wid, "name": name, "loader": label,
        "mod_loader": loader if loader != "vanilla" else "", "mc_version": mc,
        "dir": str(final), "java": java, "launch": command,
        "port": eng.PUBLIC_PORT, "rcon_port": eng.RCON_PORT, "prefix": wid,
        "strip": 1, "exclude": [], "ram_gb": ram,
        "pack": {"name": a.get("name"), "version": a.get("version"), "source": a.get("source")},
    }
    if save:
        entry["imported"] = True
    items = eng.worlds()
    items.append(entry)
    eng.save_worlds(items)
    eng.patch_properties(entry)
    size = eng.du_bytes(final)
    job.add("Monde « %s » créé dans %s (%s sur le disque)" % (name, final, eng.human(size)))
    if a.get("blocked"):
        job.add("À ajouter à la main dans l'onglet Mods : " + ", ".join(b["name"] for b in a["blocked"]))
    drop_staged(token)
    if save:
        saves.drop(save)
        job.result["note"] = "avec la save « %s »" % report["save"]["name"]
    if opts.get("start_after") and not a.get("blocked"):
        eng.start_world(wid, job)
    elif opts.get("start_after"):
        job.add("Pas de démarrage automatique : des mods manquent encore.")
    return wid


# --------------------------------------------------------------------------- #
# libérer de la place
# --------------------------------------------------------------------------- #
def _guard_dir(d):
    """Seuls les dossiers placés directement dans data/worlds peuvent être effacés."""
    d = Path(d).resolve()
    if d.parent != SERVERS_ROOT.resolve() or d.name.startswith("."):
        raise PackError("Dossier refusé par sécurité : %s" % d)
    return d


def archive_and_free(wid, job):
    """Sauvegarde vérifiée, puis suppression du dossier local (monde « non chargé »)."""
    w = eng.world(wid)
    d = _guard_dir(eng.wdir(w))
    if not d.exists():
        raise PackError("%s n'est pas sur le disque." % w.get("name", wid))
    job.phase_set("Arrêt du serveur")
    eng.stop_world(w, job)
    name = eng.do_backup(wid, job, strict=True)
    if job.cancelled:
        raise eng.JobCancelled()
    if not eng.known_backup(wid, name):
        raise PackError("Sauvegarde non confirmée : rien n'est supprimé.")
    job.phase_set("Libération de l'espace", str(d))
    size = eng.du_bytes(d)
    shutil.rmtree(d)
    eng._size_cache.pop(str(d), None)
    job.result.clear()
    job.result["note"] = "%s libérés" % eng.human(size)
    job.add("%s retiré du disque : %s libérés. Rechargeable depuis %s (« Charger une sauvegarde »)."
            % (w.get("name", wid), eng.human(size), name))


def remove_world(wid, job, delete_files):
    """Retire un monde du catalogue ; supprime aussi son dossier si demandé. Les archives ne sont pas touchées."""
    w = eng.world(wid)
    d = eng.wdir(w)
    if eng.find_java(d):
        raise PackError("Arrête d'abord le monde.")
    if d.exists():
        if not delete_files:
            raise PackError("Le dossier existe encore : coche la suppression des fichiers ou archive le monde.")
        d = _guard_dir(d)
        job.phase_set("Suppression du dossier", str(d))
        size = eng.du_bytes(d)
        shutil.rmtree(d)
        eng._size_cache.pop(str(d), None)
        job.add("Dossier supprimé : %s libérés" % eng.human(size))
    eng.save_worlds([x for x in eng.worlds() if x.get("id") != wid])
    eng.set_incomplete(wid, False)
    job.add("%s retiré du catalogue (ses archives restent disponibles)." % w.get("name", wid))
