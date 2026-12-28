"""Gestion des mods d'un monde : jar locaux et synchronisation Modrinth.

L'identité d'un mod est l'empreinte SHA-512 de son .jar : elle ne dépend ni du
nom de fichier ni d'une base locale, et c'est exactement ce que Modrinth attend
pour retrouver un projet (`/v2/version_files`). Un mod désactivé est simplement
renommé `.jar.disabled`, convention répandue.
"""
import hashlib
import json
import os
import re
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

API = "https://api.modrinth.com/v2"
UA = config.UA
CACHE_FILE = eng.STATE / "mods-cache.json"
TRASH = eng.STATE / "mods-trash"
CACHE_TTL = 900          # 15 min : au-delà, un nouveau relevé est proposé
MAX_UPLOAD = 250 * 1024 * 1024
WORKERS = 6              # requêtes Modrinth en parallèle (limite : 300/min)
META_FILES = ("fabric.mod.json", "quilt.mod.json",
              "META-INF/mods.toml", "META-INF/neoforge.mods.toml")


class ModsError(Exception):
    pass


# --------------------------------------------------------------------------- #
# cibles (loader + version de jeu)
# --------------------------------------------------------------------------- #
def mods_dir(w):
    return eng.wdir(w) / "mods"


def target(w):
    """(loader, version Minecraft) attendus par le serveur de ce monde."""
    loader = str(w.get("mod_loader") or "").strip().lower()
    mc = str(w.get("mc_version") or "").strip()
    if not loader:
        text = str(w.get("loader") or "").lower()
        for name in ("neoforge", "forge", "fabric", "quilt"):
            if name in text:
                loader = name
                break
    if not loader or not mc:
        d = eng.wdir(w)
        forge = d / "libraries" / "net" / "minecraftforge" / "forge"
        if not mc and forge.is_dir():
            for item in sorted(forge.iterdir()):
                cand = item.name.split("-")[0]
                if re.match(r"^\d+\.\d+", cand):
                    mc = cand
                    break
        if not mc:
            m = re.search(r"(1\.\d+(?:\.\d+)?)", str(w.get("loader") or ""))
            if m:
                mc = m.group(1)
    if not loader:
        d = eng.wdir(w)
        if (d / "fabric-server-launcher.jar").exists() or (d / "fabric-server-launch.jar").exists():
            loader = "fabric"
    return {"loader": loader, "mc": mc, "ok": bool(loader and mc)}


# --------------------------------------------------------------------------- #
# lecture des jars
# --------------------------------------------------------------------------- #
_meta_cache = {}
_hash_cache = {}


def _sha512(path):
    try:
        st = path.stat()
    except OSError:
        return ""
    key = (str(path), st.st_size, int(st.st_mtime))
    hit = _hash_cache.get(key)
    if hit:
        return hit
    digest = hashlib.sha512()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1048576), b""):
                digest.update(chunk)
    except OSError:
        return ""
    value = digest.hexdigest()
    _hash_cache[key] = value
    return value


def _toml_block(text):
    """Premier bloc [[mods]] d'un mods.toml, sans dépendre d'un parseur TOML."""
    start = text.find("[[mods]]")
    if start < 0:
        return {}
    body = text[start + len("[[mods]]"):]
    end = body.find("\n[[")
    if end >= 0:
        body = body[:end]
    out = {}
    for line in body.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.split("#", 1)[0].strip().strip('"').strip("'")
        out[key.strip()] = value
    return out


def _clean_version(value):
    value = str(value or "").strip()
    if not value or value.startswith("${") or "gradle" in value.lower():
        return ""
    return value


def _read_jar(path):
    try:
        st = path.stat()
    except OSError:
        return {"name": "", "version": "", "modid": "", "source": ""}
    key = (str(path), st.st_size, int(st.st_mtime))
    hit = _meta_cache.get(key)
    if hit:
        return hit
    meta = {"name": "", "version": "", "modid": "", "source": ""}
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            raw = b""
            if "fabric.mod.json" in names:
                raw = z.read("fabric.mod.json")
                data = json.loads(raw.decode("utf-8", "replace"))
                meta.update(name=str(data.get("name") or ""),
                            version=_clean_version(data.get("version")),
                            modid=str(data.get("id") or ""), source="fabric")
            elif "quilt.mod.json" in names:
                data = json.loads(z.read("quilt.mod.json").decode("utf-8", "replace"))
                loader = (data.get("quilt_loader") or {})
                meta.update(name=str(loader.get("metadata", {}).get("name") or ""),
                            version=_clean_version(loader.get("version")),
                            modid=str(loader.get("id") or ""), source="quilt")
            elif "META-INF/mods.toml" in names or "META-INF/neoforge.mods.toml" in names:
                entry = "META-INF/mods.toml" if "META-INF/mods.toml" in names else "META-INF/neoforge.mods.toml"
                block = _toml_block(z.read(entry).decode("utf-8", "replace"))
                meta.update(name=str(block.get("displayName") or ""),
                            version=_clean_version(block.get("version")),
                            modid=str(block.get("modId") or ""), source="forge")
            if not meta["name"] and "META-INF/MANIFEST.MF" in names:
                for line in z.read("META-INF/MANIFEST.MF").decode("utf-8", "replace").splitlines():
                    if line.lower().startswith("implementation-title:"):
                        meta["name"] = line.split(":", 1)[1].strip()
                    elif line.lower().startswith("implementation-version:") and not meta["version"]:
                        meta["version"] = _clean_version(line.split(":", 1)[1])
    except Exception:
        pass
    if not meta["name"]:
        stem = path.name
        for suffix in (".jar.disabled", ".jar"):
            if stem.endswith(suffix):
                stem = stem[: -len(suffix)]
                break
        meta["name"] = re.sub(r"[-_](?:fabric|forge|quilt|neoforge)?[-_]?v?\d.*$", "", stem,
                              flags=re.I) or stem
    _meta_cache[key] = meta
    return meta


# --------------------------------------------------------------------------- #
# cache Modrinth (state/mods-cache.json)
# --------------------------------------------------------------------------- #
_cache_lock = threading.Lock()


def _load_cache():
    return eng.read_json(CACHE_FILE, {})


def _save_cache(data):
    with _cache_lock:
        eng.write_json(CACHE_FILE, data)


_CHK_LOCK = threading.Lock()
CHECKS = {}


def check_state(wid):
    with _CHK_LOCK:
        cur = CHECKS.get(wid)
        if cur:
            return {k: cur.get(k) for k in ("running", "done", "total", "error", "started")}
    cache = _load_cache().get(wid) or {}
    return {"running": False, "done": 0, "total": 0, "error": None,
            "checked_at": cache.get("checked_at")}


# --------------------------------------------------------------------------- #
# liste locale
# --------------------------------------------------------------------------- #
def list_mods(w):
    d = mods_dir(w)
    if not d.is_dir():
        return []
    cache = (_load_cache().get(w["id"]) or {})
    by_hash = cache.get("mods") or {}
    items = []
    for p in sorted(d.iterdir()):
        if not p.is_file():
            continue
        name = p.name
        if name.endswith(".jar.disabled"):
            enabled = False
        elif name.endswith(".jar"):
            enabled = True
        else:
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        meta = _read_jar(p)
        digest = _sha512(p)
        info = by_hash.get(digest) or {}
        latest = info.get("latest_version") or ""
        items.append({
            "file": name,
            "enabled": enabled,
            "size": st.st_size,
            "mtime": int(st.st_mtime),
            "name": meta.get("name") or name,
            "version": meta.get("version") or "",
            "modid": meta.get("modid") or "",
            "source": meta.get("source") or "",
            "sha512": digest,
            "known": bool(info),
            "title": info.get("title") or "",
            "slug": info.get("slug") or "",
            "project_id": info.get("project_id") or "",
            "icon": info.get("icon") or "",
            "latest": latest,
            "latest_id": info.get("latest_id") or "",
            "update": bool(info.get("update")),
            "url": "https://modrinth.com/mod/%s" % info["slug"] if info.get("slug") else "",
        })
    items.sort(key=lambda m: (not m["update"], (m["name"] or m["file"]).lower()))
    return items


def listing(w):
    t = target(w)
    items = list_mods(w)
    return {
        "world": w["id"],
        "name": w.get("name", w["id"]),
        "dir": str(mods_dir(w)),
        "exists": mods_dir(w).is_dir(),
        "target": t,
        "mods": items,
        "updates": sum(1 for m in items if m["update"]),
        "running": bool(eng.find_java(eng.wdir(w))),
        "check": check_state(w["id"]),
    }


# --------------------------------------------------------------------------- #
# client Modrinth
# --------------------------------------------------------------------------- #
def _api(path, body=None, timeout=20):
    url = API + path
    headers = {"User-Agent": UA, "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    for attempt in (0, 1):
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt == 0:
                time.sleep(2)
                continue
            if exc.code == 404:
                return None
            raise ModsError("Modrinth : HTTP %d" % exc.code)
        except urllib.error.URLError as exc:
            raise ModsError("Modrinth injoignable : %s" % exc.reason)
    return None


def _identify(hashes):
    """sha512 -> version Modrinth, par lots de 100."""
    out = {}
    hashes = [h for h in hashes if h]
    for i in range(0, len(hashes), 100):
        data = _api("/version_files", {"hashes": hashes[i:i + 100], "algorithm": "sha512"})
        if isinstance(data, dict):
            out.update(data)
    return out


def _pick_version(versions):
    if not versions:
        return None
    releases = [v for v in versions if v.get("version_type") == "release"]
    return (releases or versions)[0]


def _latest(project_id, loader, mc):
    query = urllib.parse.urlencode({
        "loaders": json.dumps([loader]),
        "game_versions": json.dumps([mc]),
    })
    return _pick_version(_api("/project/%s/version?%s" % (project_id, query)) or [])


def _project_infos(ids):
    out = {}
    ids = [i for i in ids if i]
    for i in range(0, len(ids), 50):
        chunk = ids[i:i + 50]
        data = _api("/projects?" + urllib.parse.urlencode({"ids": json.dumps(chunk)})) or []
        if isinstance(data, list):
            for item in data:
                out[item.get("id")] = item
    return out


def _pick_file(version):
    files = version.get("files") or []
    jars = [f for f in files if str(f.get("filename") or "").endswith(".jar")]
    for f in jars:
        if f.get("primary"):
            return f
    return jars[0] if jars else None


# --------------------------------------------------------------------------- #
# vérification des mises à jour
# --------------------------------------------------------------------------- #
def check_updates(wid, force=False):
    w = eng.world(wid)
    t = target(w)
    if not t["ok"]:
        raise ModsError("Loader ou version Minecraft inconnus pour ce monde.")
    cache = _load_cache().get(wid) or {}
    fresh = time.time() - (cache.get("checked_at") or 0) < CACHE_TTL
    with _CHK_LOCK:
        cur = CHECKS.get(wid)
        if cur and cur.get("running"):
            return {"running": True, "done": cur.get("done", 0), "total": cur.get("total", 0)}
    if fresh and not force and cache.get("mods") is not None:
        return {"running": False, "cached": True, "checked_at": cache.get("checked_at")}
    items = list_mods(w)
    if not items:
        return {"running": False, "cached": False, "total": 0}
    with _CHK_LOCK:
        CHECKS[wid] = {"running": True, "done": 0, "total": len(items),
                       "error": None, "started": time.time()}
    threading.Thread(target=_run_check, args=(w, t, items), daemon=True).start()
    return {"running": True, "done": 0, "total": len(items)}


def _run_check(w, t, items):
    wid = w["id"]
    try:
        found = _identify([m["sha512"] for m in items])
        projects = {}
        for digest, ver in found.items():
            projects.setdefault(ver.get("project_id"), ver)
        infos = _project_infos(list(projects))
        latest = {}
        done = 0
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = {pool.submit(_latest, pid, t["loader"], t["mc"]): pid for pid in projects}
            for fut in as_completed(futures):
                pid = futures[fut]
                try:
                    latest[pid] = fut.result()
                except Exception:
                    latest[pid] = None
                done += 1
                with _CHK_LOCK:
                    if wid in CHECKS:
                        CHECKS[wid]["done"] = done
        table = {}
        for digest, ver in found.items():
            pid = ver.get("project_id")
            info = infos.get(pid) or {}
            new = latest.get(pid)
            new_file = _pick_file(new) if new else None
            table[digest] = {
                "project_id": pid,
                "slug": info.get("slug") or "",
                "title": info.get("title") or "",
                "icon": info.get("icon_url") or "",
                "installed_version": ver.get("version_number") or "",
                "installed_id": ver.get("id") or "",
                "latest_version": (new or {}).get("version_number") or "",
                "latest_id": (new or {}).get("id") or "",
                "latest_file": {
                    "url": new_file.get("url") if new_file else "",
                    "filename": new_file.get("filename") if new_file else "",
                    "sha512": ((new_file or {}).get("hashes") or {}).get("sha512") or "",
                    "size": int((new_file or {}).get("size") or 0),
                },
                "update": bool(new and new.get("id") != ver.get("id")),
                "type": (new or {}).get("version_type") or "",
            }
        data = _load_cache()
        data[wid] = {"checked_at": int(time.time()), "loader": t["loader"],
                     "mc": t["mc"], "mods": table}
        _save_cache(data)
        with _CHK_LOCK:
            CHECKS[wid] = {"running": False, "done": len(items), "total": len(items),
                           "error": None, "started": None}
    except Exception as exc:  # noqa: BLE001
        with _CHK_LOCK:
            CHECKS[wid] = {"running": False, "done": 0, "total": len(items),
                           "error": str(exc), "started": None}


# --------------------------------------------------------------------------- #
# opérations sur les fichiers
# --------------------------------------------------------------------------- #
def _safe_name(name):
    name = str(name or "").strip().replace("\\", "/").split("/")[-1]
    name = re.sub(r"[^\w.\-+()\[\] ]", "_", name, flags=re.UNICODE)
    if not name or name.startswith("."):
        raise ModsError("Nom de fichier invalide")
    return name[:160]


def _entry(w, filename):
    for item in list_mods(w):
        if item["file"] == filename:
            return item
    raise ModsError("Mod introuvable : %s" % filename)


def _trash(w, path):
    folder = TRASH / w["id"]
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = folder / ("%s-%s" % (stamp, path.name))
    os.replace(path, dest)
    return dest


def _download(url, dest):
    headers = {"User-Agent": UA}
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as fh:
            while True:
                chunk = resp.read(1048576)
                if not chunk:
                    break
                fh.write(chunk)
    except urllib.error.HTTPError as exc:
        raise ModsError("Téléchargement refusé (HTTP %d)" % exc.code)
    except urllib.error.URLError as exc:
        raise ModsError("Téléchargement impossible : %s" % exc.reason)


def _install_version(w, ver, keep_disabled=False):
    d = mods_dir(w)
    d.mkdir(parents=True, exist_ok=True)
    f = _pick_file(ver)
    if not f:
        raise ModsError("Cette version ne contient aucun .jar")
    filename = _safe_name(f.get("filename") or "%s.jar" % ver.get("project_id"))
    if not filename.endswith(".jar"):
        filename += ".jar"
    if keep_disabled:
        filename += ".disabled"
    sha = ((f.get("hashes") or {}).get("sha512")) or ""
    size = int(f.get("size") or 0)
    dest = d / filename
    if dest.exists() and sha and _sha512(dest) == sha:
        return {"ok": True, "file": filename, "version": ver.get("version_number"),
                "message": "déjà à jour"}
    if size and eng.free_bytes(d) < size * 1.2 + 64 * 1048576:
        raise ModsError("Espace disque insuffisant pour ce mod (%s)" % eng.human(size))
    part = d / (".%s.part" % filename)
    try:
        _download(f["url"], part)
        if sha and _sha512(part) != sha:
            raise ModsError("Empreinte invalide après téléchargement, fichier écarté")
        _remove_other_variants(w, ver.get("project_id"), filename)
        if dest.exists():
            _trash(w, dest)
        os.replace(part, dest)
    finally:
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass
    return {"ok": True, "file": filename, "version": ver.get("version_number"),
            "message": "installé"}


def _remove_other_variants(w, project_id, keep):
    if not project_id:
        return
    for item in list_mods(w):
        if item["project_id"] != project_id or item["file"] == keep:
            continue
        try:
            _trash(w, mods_dir(w) / item["file"])
        except OSError:
            pass


def install_project(wid, project_id):
    w = eng.world(wid)
    t = target(w)
    if not t["ok"]:
        raise ModsError("Loader ou version Minecraft inconnus pour ce monde.")
    ver = _latest(project_id, t["loader"], t["mc"])
    if not ver:
        raise ModsError("Aucune version compatible %s %s pour ce mod." % (t["loader"], t["mc"]))
    return _install_version(w, ver)


def update_mod(wid, filename):
    w = eng.world(wid)
    entry = _entry(w, filename)
    if not entry["latest_id"]:
        raise ModsError("Pas de mise à jour connue : lance d'abord une vérification.")
    ver = _api("/version/" + entry["latest_id"])
    if not ver:
        raise ModsError("Version introuvable sur Modrinth.")
    res = _install_version(w, ver, keep_disabled=not entry["enabled"])
    res["from"] = entry["version"]
    res["to"] = ver.get("version_number")
    return res


def update_all(wid):
    w = eng.world(wid)
    done, failed = [], []
    for entry in [m for m in list_mods(w) if m["update"]]:
        try:
            res = update_mod(wid, entry["file"])
            done.append("%s %s → %s" % (entry["name"], entry["version"], res.get("to")))
        except Exception as exc:  # noqa: BLE001
            failed.append("%s : %s" % (entry["name"], exc))
    return {"updated": done, "failed": failed}


def set_enabled(wid, filename, enabled):
    w = eng.world(wid)
    d = mods_dir(w)
    entry = _entry(w, filename)
    if entry["enabled"] == enabled:
        return {"ok": True, "file": filename, "enabled": enabled}
    source = d / filename
    if enabled:
        if not filename.endswith(".disabled"):
            raise ModsError("Ce fichier n'est pas désactivé")
        dest = d / filename[:-len(".disabled")]
    else:
        dest = d / (filename + ".disabled")
    if dest.exists():
        raise ModsError("Un fichier porte déjà ce nom : %s" % dest.name)
    os.replace(source, dest)
    return {"ok": True, "file": dest.name, "enabled": enabled}


def delete_mod(wid, filename):
    w = eng.world(wid)
    entry = _entry(w, filename)
    dest = _trash(w, mods_dir(w) / filename)
    return {"ok": True, "file": filename, "trash": str(dest), "name": entry["name"]}


def save_upload(w, name, data):
    d = mods_dir(w)
    d.mkdir(parents=True, exist_ok=True)
    filename = _safe_name(name)
    if not (filename.endswith(".jar") or filename.endswith(".jar.disabled")):
        raise ModsError("Seuls les fichiers .jar sont acceptés")
    if len(data) > MAX_UPLOAD:
        raise ModsError("Fichier trop gros (max %d Mo)" % (MAX_UPLOAD // 1048576))
    tmp = d / (".upload-%d.part" % int(time.time() * 1000))
    try:
        tmp.write_bytes(data)
        if not zipfile.is_zipfile(tmp):
            raise ModsError("Ce fichier n'est pas un .jar valide")
        with zipfile.ZipFile(tmp) as z:
            names = set(z.namelist())
        if not (names & set(META_FILES)):
            raise ModsError("Archive sans métadonnées de mod (fabric.mod.json ou mods.toml)")
        if eng.free_bytes(d) < len(data) * 1.2 + 64 * 1048576:
            raise ModsError("Espace disque insuffisant")
        dest = d / filename
        if dest.exists():
            _trash(w, dest)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return {"ok": True, "file": filename, "size": len(data)}


# --------------------------------------------------------------------------- #
# recherche
# --------------------------------------------------------------------------- #
def search(w, query, limit=12):
    t = target(w)
    if not t["ok"]:
        raise ModsError("Loader ou version Minecraft inconnus pour ce monde.")
    facets = [["project_type:mod"], ["categories:%s" % t["loader"]], ["versions:%s" % t["mc"]]]
    params = urllib.parse.urlencode({
        "query": query or "",
        "limit": int(limit),
        "index": "relevance",
        "facets": json.dumps(facets),
    })
    data = _api("/search?" + params) or {}
    hits = []
    for hit in data.get("hits") or []:
        hits.append({
            "project_id": hit.get("project_id") or "",
            "slug": hit.get("slug") or "",
            "title": hit.get("title") or "",
            "description": hit.get("description") or "",
            "icon": hit.get("icon_url") or "",
            "downloads": int(hit.get("downloads") or 0),
            "author": hit.get("author") or "",
            "latest_version": hit.get("latest_version") or "",
            "categories": hit.get("categories") or [],
        })
    return {"query": query, "loader": t["loader"], "mc": t["mc"], "total": data.get("total_hits", 0),
            "hits": hits}


# --------------------------------------------------------------------------- #
# sources multiples (Modrinth + CurseForge) et dépendances
# --------------------------------------------------------------------------- #
CF_LOADER = {"forge": 1, "fabric": 4, "quilt": 5, "neoforge": 6}
CF_REQUIRED = 3          # relationType CurseForge : dépendance requise
MAX_DEPS = 60            # garde-fou contre une chaîne de dépendances sans fin


def target_of(loader, mc):
    loader = str(loader or "").strip().lower()
    mc = str(mc or "").strip()
    return {"loader": loader, "mc": mc, "ok": bool(loader in CF_LOADER and mc)}


def _cf(path):
    import modpacks  # import tardif : modpacks n'importe pas ce module
    return modpacks.cf(path)


def search_any(source, t, query, limit=12):
    """Recherche de mods compatibles (loader + version) sur Modrinth ou CurseForge."""
    if not t.get("ok"):
        raise ModsError("Loader ou version Minecraft inconnus (un monde Vanilla n'a pas de mods).")
    if source != "curseforge":
        facets = [["project_type:mod"], ["categories:%s" % t["loader"]], ["versions:%s" % t["mc"]]]
        params = urllib.parse.urlencode({"query": query or "", "limit": int(limit), "index": "relevance",
                                         "facets": json.dumps(facets)})
        data = _api("/search?" + params) or {}
        hits = [{"source": "modrinth", "project_id": h.get("project_id") or "", "slug": h.get("slug") or "",
                 "title": h.get("title") or "", "description": h.get("description") or "",
                 "icon": h.get("icon_url") or "", "downloads": int(h.get("downloads") or 0),
                 "author": h.get("author") or "", "latest_version": h.get("latest_version") or "",
                 "url": "https://modrinth.com/mod/%s" % h.get("slug")} for h in data.get("hits") or []]
        return {"source": "modrinth", "query": query, "loader": t["loader"], "mc": t["mc"],
                "total": data.get("total_hits", 0), "hits": hits}
    q = str(query or "").strip()
    m_id = re.search(r"(?:projectid=|^)(\d{3,9})$", q, re.I)
    if m_id:  # ID de projet : lecture directe, autorisée même quand la recherche ne l'est pas
        one = (_cf("/mods/%d" % int(m_id.group(1))).get("data") or {})
        if one and int(one.get("classId") or 6) != 6:
            raise ModsError("Ce projet CurseForge n'est pas un mod (classe %s)." % one.get("classId"))
        data = {"data": [one] if one else [], "pagination": {"totalCount": 1 if one else 0}}
    else:
        params = urllib.parse.urlencode({"gameId": 432, "classId": 6, "searchFilter": q,
                                         "gameVersion": t["mc"], "modLoaderType": CF_LOADER[t["loader"]],
                                         "sortField": 2, "sortOrder": "desc", "pageSize": int(limit)})
        try:
            data = _cf("/mods/search?" + params)
        except Exception as exc:  # noqa: BLE001
            if "403" in str(exc):
                raise ModsError("CurseForge refuse la recherche avec ta clé (accès limité). Colle plutôt "
                                "l'ID du projet, affiché sur la page du mod (« Project ID »), ou cherche "
                                "sur Modrinth.")
            raise
    hits = []
    for m in data.get("data") or []:
        hits.append({"source": "curseforge", "project_id": str(m.get("id")), "slug": m.get("slug") or "",
                     "title": m.get("name") or "", "description": m.get("summary") or "",
                     "icon": (m.get("logo") or {}).get("thumbnailUrl") or "",
                     "downloads": int(m.get("downloadCount") or 0),
                     "author": ((m.get("authors") or [{}])[0]).get("name") or "", "latest_version": "",
                     "url": (m.get("links") or {}).get("websiteUrl") or ""})
    return {"source": "curseforge", "query": query, "loader": t["loader"], "mc": t["mc"],
            "total": (data.get("pagination") or {}).get("totalCount", len(hits)), "hits": hits}


def _jar_modids(d):
    ids = {}
    if d.is_dir():
        for p in d.iterdir():
            if p.is_file() and (p.name.endswith(".jar") or p.name.endswith(".jar.disabled")):
                mid = _read_jar(p).get("modid")
                if mid:
                    ids[mid] = p.name
    return ids


def _cf_pick_file(project_id, t):
    q = urllib.parse.urlencode({"gameVersion": t["mc"], "modLoaderType": CF_LOADER[t["loader"]], "pageSize": 30})
    files = _cf("/mods/%s/files?%s" % (int(project_id), q)).get("data") or []
    files.sort(key=lambda f: f.get("fileDate") or "", reverse=True)
    rel = [f for f in files if f.get("releaseType") == 1]
    return (rel or files or [None])[0]


def _place(d, url, filename, size, check, log, title, explicit):
    """Télécharge un jar vers d ; écarte un doublon (même modid déjà présent)."""
    filename = _safe_name(filename)
    if not filename.endswith(".jar"):
        filename += ".jar"
    dest = d / filename
    if dest.exists() or (d / (filename + ".disabled")).exists():
        log("%s : déjà présent (%s)" % (title, filename))
        return None
    if size and eng.free_bytes(d) < size * 1.2 + 64 * 1048576:
        raise ModsError("Espace disque insuffisant pour %s" % title)
    part = d / (".%s.part" % filename)
    try:
        _download(url, part)
        algo, digest = check
        if digest:
            h = hashlib.new(algo)
            with open(part, "rb") as fh:
                for chunk in iter(lambda: fh.read(1048576), b""):
                    h.update(chunk)
            if h.hexdigest() != digest:
                raise ModsError("Empreinte invalide pour %s, fichier écarté" % title)
        mid = _read_jar(part).get("modid")
        present = _jar_modids(d)
        if mid and mid in present:
            log("%s : déjà présent sous %s" % (title, present[mid]))
            return None
        os.replace(part, dest)
    finally:
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass
    log("%s installé (%s)%s" % (title, filename, "" if explicit else " · dépendance"))
    return filename


def install_into(d, t, source, project_id, log=print, seen=None, explicit=True):
    """Installe un mod et ses dépendances requises dans le dossier mods d.

    Renvoie la liste des fichiers ajoutés. Un mod déjà présent (même modid) est laissé tel quel.
    """
    if not t.get("ok"):
        raise ModsError("Loader ou version Minecraft inconnus.")
    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    seen = seen if seen is not None else set()
    key = "%s:%s" % (source, project_id)
    if key in seen:
        return []
    if len(seen) >= MAX_DEPS:
        raise ModsError("Trop de dépendances en chaîne, arrêt par sécurité.")
    seen.add(key)
    added, deps = [], []
    if source == "curseforge":
        f = _cf_pick_file(project_id, t)
        if not f:
            raise ModsError("Aucune version %s %s pour ce mod CurseForge." % (t["loader"], t["mc"]))
        title = f.get("displayName") or f.get("fileName") or str(project_id)
        if not f.get("downloadUrl"):
            raise ModsError("%s : l'auteur interdit le téléchargement automatique, à déposer à la main." % title)
        sha1 = next((h.get("value") for h in f.get("hashes") or [] if h.get("algo") == 1), "")
        name = _place(d, f["downloadUrl"], f.get("fileName") or "%s.jar" % project_id,
                      int(f.get("fileLength") or 0), ("sha1", sha1), log, title, explicit)
        deps = [("curseforge", x.get("modId")) for x in f.get("dependencies") or []
                if x.get("relationType") == CF_REQUIRED and x.get("modId")]
    else:
        ver = _latest(project_id, t["loader"], t["mc"])
        if not ver:
            raise ModsError("Aucune version %s %s pour ce mod Modrinth." % (t["loader"], t["mc"]))
        f = _pick_file(ver)
        if not f:
            raise ModsError("Cette version ne contient aucun .jar")
        title = str(ver.get("name") or ver.get("version_number") or project_id)
        name = _place(d, f["url"], f.get("filename") or "%s.jar" % project_id, int(f.get("size") or 0),
                      ("sha512", (f.get("hashes") or {}).get("sha512") or ""), log, title, explicit)
        deps = [("modrinth", x.get("project_id")) for x in ver.get("dependencies") or []
                if x.get("dependency_type") == "required" and x.get("project_id")]
    if name:
        added.append(name)
    for src, pid in deps:
        try:
            added += install_into(d, t, src, pid, log=log, seen=seen, explicit=False)
        except Exception as exc:  # noqa: BLE001 : une dépendance ratée ne bloque pas le reste
            log("Dépendance non installée : %s" % exc)
    return added


def install_any(wid, source, project_id):
    """Installation depuis l'onglet Mods d'un monde existant (avec dépendances)."""
    w = eng.world(wid)
    t = target(w)
    t["ok"] = t["ok"] and t["loader"] in CF_LOADER
    lines = []
    added = install_into(mods_dir(w), t, source, project_id, log=lines.append)
    return {"ok": True, "added": added, "log": lines,
            "file": added[0] if added else "", "message": "installé" if added else "déjà présent"}
