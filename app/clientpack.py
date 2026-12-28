"""Pack client d'un monde : ce que les joueurs installent pour rejoindre le serveur.

Deux formats, produits par un job et gardés dans state/export/ :
  - zip CurseForge (manifest.json + overrides) : « Importer » dans l'app CurseForge ;
  - .mrpack (modrinth.index.json + overrides) : app Modrinth, Prism Launcher, ATLauncher…

Chaque .jar du dossier mods du serveur est identifié par son empreinte (CurseForge :
murmur2 « fingerprint », Modrinth : SHA-512) : un mod reconnu est référencé, l'app le
télécharge elle-même ; un mod inconnu est embarqué tel quel dans overrides/mods.
Les mods désactivés par le panneau parce qu'ils sont purement client (Oculus, Embeddium…)
sont remis côté joueur. L'adresse du serveur est préajoutée (servers.dat).
"""
import hashlib
import json
import os
import re
import struct
import time
import zipfile
from pathlib import Path

import config
import mcengine as eng
import modpacks as packs
import mods as modman

EXPORT = eng.STATE / "export"
FP_CACHE = eng.STATE / "fingerprints.json"
MASK = 0xFFFFFFFF
CF_LOADER_ID = {"forge": "forge", "neoforge": "neoforge", "fabric": "fabric", "quilt": "quilt"}
MR_LOADER_KEY = {"forge": "forge", "neoforge": "neoforge", "fabric": "fabric-loader", "quilt": "quilt-loader"}
FORMATS = {"curseforge": ".zip", "mrpack": ".mrpack"}


def cf_fingerprint(path):
    """Empreinte CurseForge : murmur2 (graine 1) du fichier privé de ses espaces/retours."""
    data = Path(path).read_bytes().translate(None, b"\t\n\r ")
    m, n = 0x5BD1E995, len(data)
    h = (1 ^ n) & MASK
    end = n - n % 4
    for (k,) in struct.iter_unpack("<I", data[:end]):
        k = (k * m) & MASK
        k ^= k >> 24
        k = (k * m) & MASK
        h = ((h * m) & MASK) ^ k
    rest = n % 4
    if rest == 3:
        h ^= data[end + 2] << 16
    if rest >= 2:
        h ^= data[end + 1] << 8
    if rest >= 1:
        h ^= data[end]
        h = (h * m) & MASK
    h ^= h >> 13
    h = (h * m) & MASK
    h ^= h >> 15
    return h


def _hashes(path, cache):
    st = path.stat()
    key = "%s|%d|%d" % (path, st.st_size, int(st.st_mtime))
    hit = cache.get(key)
    if hit:
        return hit
    sha1, sha512 = hashlib.sha1(), hashlib.sha512()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1048576), b""):
            sha1.update(chunk)
            sha512.update(chunk)
    hit = {"sha1": sha1.hexdigest(), "sha512": sha512.hexdigest(), "fp": cf_fingerprint(path),
           "size": st.st_size}
    cache[key] = hit
    return hit


def servers_dat(name, address):
    """servers.dat (NBT non compressé) avec une seule entrée : le serveur du monde."""
    def s(text):
        b = text.encode("utf-8")
        return struct.pack(">H", len(b)) + b
    entry = (b"\x08" + s("ip") + s(address) + b"\x08" + s("name") + s(name)
             + b"\x01" + s("acceptTextures") + b"\x01" + b"\x00")
    return b"\x0a" + s("") + b"\x09" + s("servers") + b"\x0a" + struct.pack(">i", 1) + entry + b"\x00"


def pack_info(w):
    try:
        return json.loads((eng.wdir(w) / "panel-pack.json").read_text())
    except Exception:
        return {}


def loader_of(w):
    """(loader, version Minecraft, version du loader) du monde."""
    info = pack_info(w)
    t = modman.target(w)
    loader, mc = t["loader"], t["mc"]
    lv = str(info.get("loader_version") or "")
    if not lv:
        m = re.search(r"\(([\w.\-+]+)\)\s*$", str(w.get("loader") or ""))
        lv = m.group(1) if m else ""
    d = eng.wdir(w) / "libraries"
    if not lv and d.is_dir():
        for sub, pat in (("net/minecraftforge/forge", r"^%s-(.+)$" % re.escape(mc)),
                         ("net/neoforged/neoforge", r"^(.+)$"),
                         ("net/fabricmc/fabric-loader", r"^(.+)$")):
            folder = d / sub
            if folder.is_dir():
                for item in sorted(folder.iterdir(), reverse=True):
                    m = re.match(pat, item.name)
                    if m:
                        lv = m.group(1)
                        break
            if lv:
                break
    if not lv and loader in CF_LOADER_ID:
        lv = packs.resolve_loader_version(loader, mc)
    return loader, mc, lv


def client_jars(w):
    """Jars à donner au joueur : ceux actifs sur le serveur + ceux désactivés car purement client."""
    d = modman.mods_dir(w)
    info = pack_info(w)
    client_only = set(info.get("disabled") or []) | set(info.get("client_only") or [])
    sorted_out = "client_only" in info      # le changement de version a déjà trié : ce qui n'y est pas ne démarrerait pas
    out = []
    if d.is_dir():
        for p in sorted(d.iterdir()):
            if not p.is_file():
                continue
            if p.name.endswith(".jar"):
                out.append((p, p.name))
            elif p.name.endswith(".jar.disabled"):
                base = p.name[:-len(".disabled")]
                if base in client_only or not sorted_out and (modman._read_jar(p).get("modid") or "").lower() in packs.CLIENT_ONLY_IDS:
                    out.append((p, base))
    return out


def export_path(wid, fmt):
    return EXPORT / ("%s-client%s" % (wid, FORMATS[fmt]))


def build(wid, fmt, job, address):
    if fmt not in FORMATS:
        raise eng.JobError("Format inconnu : %s" % fmt)
    w = eng.world(wid)
    if not eng.wdir(w).exists():
        raise eng.JobError("Le monde n'est pas sur le disque : charge-le d'abord.")
    loader, mc, lv = loader_of(w)
    if loader not in CF_LOADER_ID:
        raise eng.JobError("Monde sans loader de mods : le jeu normal (Vanilla %s) suffit côté joueur." % mc)
    jars = client_jars(w)
    total = sum(p.stat().st_size for p, _ in jars)
    if eng.free_bytes(eng.STATE) < total + packs.MIN_FREE_AFTER:
        raise eng.JobError("Pas assez de place pour préparer le pack (%s au pire)." % eng.human(total))

    job.phase_set("Empreintes des mods", "%d fichiers" % len(jars))
    cache = eng.read_json(FP_CACHE, {})
    done, infos = 0, []
    for p, name in jars:
        infos.append((p, name, _hashes(p, cache)))
        done += p.stat().st_size
        job.progress(done, total, name)
    keep = {"%s|%d|%d" % (p, h["size"], int(p.stat().st_mtime)) for p, _, h in infos}
    eng.write_json(FP_CACHE, {k: v for k, v in cache.items() if k in keep or not k.startswith(str(eng.wdir(w)))})

    refs, embed = {}, []
    if fmt == "curseforge":
        job.phase_set("Identification CurseForge")
        if not packs.cf_key():
            raise eng.JobError("Le zip CurseForge demande la clé API CurseForge (onglet Nouveau monde). "
                               "Le format .mrpack marche sans clé.")
        fps = [h["fp"] for _, _, h in infos]
        found = {}
        for i in range(0, len(fps), 500):
            data = packs.cf("/fingerprints/432", {"fingerprints": fps[i:i + 500]}).get("data") or {}
            for x in data.get("exactMatches") or []:
                f = x.get("file") or {}
                found[int(f.get("fileFingerprint") or 0)] = (int(x.get("id")), int(f.get("id")))
        for p, name, h in infos:
            if h["fp"] in found:
                refs[name] = found[h["fp"]]
            else:
                embed.append((p, name))
    else:
        job.phase_set("Identification Modrinth")
        hashes = [h["sha512"] for _, _, h in infos]
        found = {}
        for i in range(0, len(hashes), 100):
            data = modman._api("/version_files", {"hashes": hashes[i:i + 100], "algorithm": "sha512"}) or {}
            for digest, ver in data.items():
                for f in ver.get("files") or []:
                    if (f.get("hashes") or {}).get("sha512") == digest:
                        found[digest] = f.get("url")
        for p, name, h in infos:
            if found.get(h["sha512"]):
                refs[name] = found[h["sha512"]]
            else:
                embed.append((p, name))

    job.phase_set("Écriture du pack")
    EXPORT.mkdir(parents=True, exist_ok=True)
    dest = export_path(wid, fmt)
    part = dest.with_name(dest.name + ".part")
    pack_name = "%s (serveur %s)" % (w.get("name", wid), address.split(":")[0])
    version = time.strftime("%Y.%m.%d-%H%M")
    with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as z:
        if fmt == "curseforge":
            z.writestr("manifest.json", json.dumps({
                "minecraft": {"version": mc, "modLoaders": [{"id": "%s-%s" % (CF_LOADER_ID[loader], lv),
                                                             "primary": True}]},
                "manifestType": "minecraftModpack", "manifestVersion": 1, "name": pack_name,
                "version": version, "author": config.NAME, "overrides": "overrides",
                "files": [{"projectID": pid, "fileID": fid, "required": True} for pid, fid in refs.values()],
            }, indent=2, ensure_ascii=False))
        else:
            z.writestr("modrinth.index.json", json.dumps({
                "formatVersion": 1, "game": "minecraft", "versionId": version, "name": pack_name,
                "summary": "Mods du serveur %s, préparés par %s" % (w.get("name", wid), config.NAME),
                "dependencies": {"minecraft": mc, MR_LOADER_KEY[loader]: lv},
                "files": [{"path": "mods/" + name, "hashes": {"sha1": h["sha1"], "sha512": h["sha512"]},
                           "env": {"client": "required", "server": "required"},
                           "downloads": [refs[name]], "fileSize": h["size"]}
                          for _, name, h in infos if name in refs],
            }, indent=2, ensure_ascii=False))
        for p, name in embed:
            z.write(p, "overrides/mods/" + name, compress_type=zipfile.ZIP_STORED)
        rules = eng.wdir(w) / "config/fabric_loader_dependencies.json"
        if rules.is_file():         # sans lui, Fabric refuserait chez le joueur les mods prévus pour une version voisine
            z.write(rules, "overrides/config/" + rules.name)
        z.writestr("overrides/servers.dat", servers_dat(w.get("name", wid), address))
    os.replace(part, dest)
    meta = {"world": wid, "format": fmt, "built": int(time.time()), "size": dest.stat().st_size,
            "mods": len(infos), "referenced": len(refs), "embedded": [n for _, n in embed],
            "loader": loader, "mc": mc, "loader_version": lv, "file": dest.name}
    eng.write_json(dest.with_name(dest.name + ".json"), meta)
    job.add("Pack client prêt : %d mods (%d téléchargés par l'app, %d embarqués), %s"
            % (len(infos), len(refs), len(embed), eng.human(meta["size"])))
    return meta


def exports(wid):
    out = []
    for fmt in FORMATS:
        meta = eng.read_json(export_path(wid, fmt).with_name(export_path(wid, fmt).name + ".json"), None)
        if meta and export_path(wid, fmt).exists():
            out.append(meta)
    return out
