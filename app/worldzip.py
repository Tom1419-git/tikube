"""Zip d'un monde, à télécharger depuis l'interface (migration de version, partie solo…).

Un job prépare state/export/<monde>-monde.zip : le dossier du monde seul, sans les caches de vue
lointaine, qui se recréent. Ni server.properties ni journaux : le mot de passe RCON n'y est jamais.
Un seul zip par monde, effacé au bout de KEEP_HOURS.
"""
import os
import threading
import time
import zipfile
from pathlib import Path

import config
import mcengine as eng

EXPORT = eng.STATE / "export"
KEEP_HOURS = 48
MIN_FREE_AFTER = config.MIN_FREE
SKIP_DIRS = {"voxyserver", "voxy"}
STORED = {".mca", ".mcc", ".png", ".jar", ".zip", ".sst", ".gz"}    # déjà compressés


def zip_path(wid):
    return EXPORT / ("%s-monde.zip" % wid)


def meta_path(wid):
    return EXPORT / ("%s-monde.zip.json" % wid)


def info(wid):
    meta = eng.read_json(meta_path(wid), None)
    return meta if meta and zip_path(wid).exists() else None


def drop(wid):
    for f in (meta_path(wid), zip_path(wid)):
        f.unlink(missing_ok=True)


def purge(now=None):
    now = now or time.time()
    for f in EXPORT.glob("*-monde.zip"):
        if now - f.stat().st_mtime > KEEP_HOURS * 3600:
            drop(f.name[:-len("-monde.zip")])


def level_name(d):
    try:
        for line in (d / "server.properties").read_text("utf-8", "replace").splitlines():
            if line.startswith("level-name="):
                name = line.split("=", 1)[1].strip()
                if name and "/" not in name and "\\" not in name and name not in (".", ".."):
                    return name
    except OSError:
        pass
    return "world"


def world_files(w):
    d = eng.wdir(w)
    level = level_name(d)
    skip = {d / e for e in w.get("exclude") or []}
    out = []
    for top in (level, level + "_nether", level + "_the_end"):
        for root, dirs, names in os.walk(d / top):
            dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS and Path(root, x) not in skip)
            for name in sorted(names):
                p = Path(root, name)
                if name == "session.lock" or name.startswith("DistantHorizons.sqlite") or p in skip:
                    continue
                if p.is_file() and not p.is_symlink():
                    out.append((p, str(p.relative_to(d))))
    return level, out


def notice(w, level):
    mods = sorted(p.name for p in (eng.wdir(w) / "mods").glob("*.jar"))
    return "\r\n".join([
        "%s, copie du %s" % (w.get("name", w["id"]), time.strftime("%d/%m/%Y à %H:%M")),
        "Minecraft %s, %s" % (w.get("mc_version", "?"), w.get("loader", "?")), "",
        "Partie solo : mettre le dossier « %s » dans .minecraft/saves." % level,
        "Serveur : mettre le dossier « %s » à côté du .jar du serveur." % level,
        "Garder ce zip avant de changer de version : un monde ouvert dans une version plus récente",
        "ne peut pas revenir en arrière.", "",
        "Mods du serveur au moment de la copie (%d) :" % len(mods)] + mods) + "\r\n"


def build(wid, job):
    w = eng.world(wid)
    d = eng.wdir(w)
    if not d.exists():
        raise eng.JobError("Ce monde n'est pas chargé sur le serveur : charge d'abord une sauvegarde.")
    eng.refuse_incomplete(w)
    EXPORT.mkdir(parents=True, exist_ok=True)
    dest = zip_path(wid)
    part = dest.with_name(dest.name + ".part")
    running = bool(eng.find_java(d))
    resumed = []

    def release():
        if running and not resumed:
            resumed.append(True)
            eng.resume_saving(w, job)

    try:
        if running:
            try:
                eng.rcon_command(w, "save-off", timeout=15)
                eng.rcon_command(w, "save-all flush", timeout=180)
                job.add("Monde enregistré, écriture suspendue pendant la copie")
                time.sleep(3)
            except eng.RconError as exc:
                raise eng.JobError("Le serveur ne répond pas : copie abandonnée, elle risquait d'être abîmée (%s)" % exc)
        level, files = world_files(w)
        if not any(rel == level + "/level.dat" for _, rel in files):
            raise eng.JobError("Monde introuvable dans %s" % d)
        total = sum(p.stat().st_size for p, _ in files)
        old = dest.stat().st_size if dest.exists() else 0
        if eng.free_bytes(str(EXPORT)) + old - total < MIN_FREE_AFTER:
            raise eng.JobError("Pas assez de place sur le disque pour préparer ce zip (%s)" % eng.human(total))
        drop(wid)
        job.phase_set("Préparation du zip")
        job.add("%d fichiers, %s (sans les caches de vue lointaine)" % (len(files), eng.human(total)))
        done = 0
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            z.writestr("LISEZ-MOI.txt", notice(w, level).encode("utf-8-sig"))
            for p, rel in files:
                zi = zipfile.ZipInfo.from_file(p, rel, strict_timestamps=False)
                zi.compress_type = zipfile.ZIP_STORED if p.suffix in STORED else zipfile.ZIP_DEFLATED
                with open(p, "rb") as src, z.open(zi, "w") as dst:
                    while True:
                        chunk = src.read(1048576)
                        if not chunk:
                            break
                        dst.write(chunk)
                        done += len(chunk)
                        job.progress(min(done, total), total)
        release()
        job.phase_set("Vérification")
        checked = 0
        with zipfile.ZipFile(part) as z:
            if len(z.infolist()) != len(files) + 1:
                raise eng.JobError("Zip incomplet")
            for zi in z.infolist():
                with z.open(zi) as fh:      # relit tout : la somme de contrôle est comparée à la fin
                    while True:
                        chunk = fh.read(1048576)
                        if not chunk:
                            break
                        checked += len(chunk)
                        job.progress(min(checked, total), total)
        os.replace(part, dest)
        meta = {"world": wid, "built": int(time.time()), "size": dest.stat().st_size, "files": len(files),
                "mc": w.get("mc_version", ""), "expires": int(time.time()) + KEEP_HOURS * 3600}
        eng.write_json(meta_path(wid), meta)
        job.result["note"] = "zip prêt, %s" % eng.human(meta["size"])
        job.add("Zip vérifié : %s" % eng.human(meta["size"]))
        return meta
    finally:
        part.unlink(missing_ok=True)
        release()


def start():
    def loop():
        while True:
            try:
                purge()
            except Exception as exc:  # noqa: BLE001
                print("zip des mondes : %s" % exc, flush=True)
            time.sleep(3600)
    for f in EXPORT.glob("*-monde.zip.part"):
        f.unlink(missing_ok=True)
    threading.Thread(target=loop, name="worldzip", daemon=True).start()
