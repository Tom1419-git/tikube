"""Import d'une save (zip d'un monde solo ou serveur) pour un monde créé depuis un modpack ou de zéro.

L'envoi se fait par morceaux : une coupure ne fait pas tout recommencer. La save est lue avant la création (version,
joueurs, taille). À la création : même version, elle est copiée telle quelle ; plus ancienne, Minecraft la met à jour
au premier démarrage ; plus récente, elle est convertie (worlddown). Le zip envoyé n'est jamais modifié.
"""
import re
import secrets
import shutil
import struct
import tempfile
import threading
import time
import zipfile
import zlib
from pathlib import Path

import mcengine as eng
import modpacks as packs
import worlddown
import worldzip

DIR = eng.STATE / "import-saves"
MAX_SIZE = 20 * packs.GiB
MAX_WORLD = 60 * packs.GiB
CHUNK = 16 * packs.MiB
TTL = 48 * 3600
UUID_RE = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
RELEASE = re.compile(r"\d+\.\d+(\.\d+)?")
SKIP = re.compile(r"(^|/)(%s)/|(^|/)(session\.lock|DistantHorizons\.sqlite[^/]*)$" % "|".join(sorted(worldzip.SKIP_DIRS)))
_lock = threading.RLock()


class SaveError(eng.JobError):
    pass


def ver(v):
    return tuple(([int(x) for x in v.split(".")] + [0, 0])[:3])


def _paths(token):
    if not re.fullmatch(r"[0-9a-f]{16}", str(token or "")):
        raise SaveError("Save introuvable : envoie-la de nouveau.")
    return DIR / (token + ".zip"), DIR / (token + ".json")


def get(token):
    archive, meta = _paths(token)
    a = eng.read_json(meta, None)
    if not a or not a.get("ready") or not archive.exists():
        raise SaveError("Save introuvable ou expirée : envoie-la de nouveau.")
    return a


def listing():
    cleanup()
    items = [eng.read_json(p, {}) for p in DIR.glob("*.json")] if DIR.is_dir() else []
    return sorted((public(a) for a in items if a.get("ready")), key=lambda a: -a["created"])


def public(a):
    return {k: v for k, v in a.items() if k not in ("key", "root")}


def cleanup():
    if DIR.is_dir():
        for p in DIR.iterdir():
            try:
                if time.time() - p.stat().st_mtime > TTL:
                    p.unlink()
            except OSError:
                pass


def drop(token):
    archive, meta = _paths(token)
    with _lock:
        for p in (archive, meta, archive.with_suffix(".part")):
            p.unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
# envoi par morceaux
# --------------------------------------------------------------------------- #
def begin(name, size, stamp, user):
    """Commence un envoi, ou reprend celui du même fichier là où il s'était arrêté."""
    cleanup()
    name = str(name or "").replace("\\", "/").split("/")[-1][:120]
    size = int(size or 0)
    if not name.lower().endswith(".zip"):
        raise SaveError("Il faut un fichier .zip : le dossier de la save, zippé.")
    if not 0 < size <= MAX_SIZE:
        raise SaveError("Fichier vide ou trop gros (max %s)." % eng.human(MAX_SIZE))
    key = "%s|%s|%d|%s" % (user, name, size, stamp)
    DIR.mkdir(parents=True, exist_ok=True)
    with _lock:
        for p in DIR.glob("*.json"):
            a = eng.read_json(p, {})
            if a.get("key") == key:
                part = _paths(a["token"])[0].with_suffix(".part")
                if a.get("ready"):
                    return dict(public(a), offset=size, chunk=CHUNK)
                if part.exists():
                    return {"token": a["token"], "offset": part.stat().st_size, "chunk": CHUNK}
        free = packs.free_space()
        if free < size + packs.MIN_FREE_AFTER:
            raise SaveError("Pas assez de place pour recevoir la save : %s libres, il en faut %s (réserve comprise)."
                            % (eng.human(free), eng.human(size + packs.MIN_FREE_AFTER)))
        token = secrets.token_hex(8)
        archive, meta = _paths(token)
        archive.with_suffix(".part").touch()
        eng.write_json(meta, {"token": token, "key": key, "file": name, "archive_size": size, "created": int(time.time()), "ready": False})
        return {"token": token, "offset": 0, "chunk": CHUNK}


def chunk(token, offset, stream, length):
    """Ajoute un morceau. Un morceau reçu à moitié est coupé net : l'envoi reprend exactement là."""
    archive, meta = _paths(token)
    part = archive.with_suffix(".part")
    data = b""
    while len(data) < min(length, CHUNK + 1):
        got = stream.read(min(1 << 20, length - len(data)))
        if not got:
            raise SaveError("Envoi interrompu")
        data += got
    with _lock:
        a = eng.read_json(meta, None)
        if not a or not part.exists():
            raise SaveError("Envoi expiré : recommence.")
        have = part.stat().st_size
        if offset != have or not data or len(data) > CHUNK or have + len(data) > a["archive_size"]:
            return {"token": token, "offset": have, "chunk": CHUNK}
        if packs.free_space() < len(data) + packs.MIN_FREE_AFTER:
            raise SaveError("Il n'y a plus assez de place sur le disque pour recevoir cette save.")
        with open(part, "ab") as fh:
            fh.write(data)
        have += len(data)
        if have < a["archive_size"]:
            return {"token": token, "offset": have, "chunk": CHUNK}
        try:
            a.update(analyse(part), ready=True)
        except Exception as exc:
            drop(token)
            raise exc if isinstance(exc, eng.JobError) else SaveError("Zip illisible : %s" % exc)
        part.replace(archive)
        eng.write_json(meta, a)
        return dict(public(a), offset=have, chunk=CHUNK)


# --------------------------------------------------------------------------- #
# lecture
# --------------------------------------------------------------------------- #
def _uuid(tag):
    """Tag NBT (4 entiers) -> texte"""
    if not tag or tag[0] != 11 or tag[1][0] != 4:
        return ""
    h = tag[1][1].hex()
    return "-".join((h[:8], h[8:12], h[12:16], h[16:20], h[20:]))


def _level(z, name):
    if z.getinfo(name).file_size > 64 * packs.MiB:
        raise SaveError("Le fichier level.dat est anormalement gros.")
    with tempfile.TemporaryDirectory(dir=DIR) as t:
        f = Path(t, "level.dat")
        f.write_bytes(z.read(name))
        try:
            return worlddown.nbt_read(f)["Data"][1]
        except (KeyError, IndexError, TypeError, struct.error, OSError, EOFError, zlib.error, eng.JobError) as exc:
            raise SaveError("Le fichier level.dat de cette save est abîmé.") from exc


def analyse(path):
    if not zipfile.is_zipfile(path):
        raise SaveError("Ce fichier n'est pas un zip valide.")
    with zipfile.ZipFile(path) as z:
        infos = [i for i in z.infolist() if not i.is_dir()]
        if any(i.flag_bits & 1 for i in infos):
            raise SaveError("Ce zip est protégé par un mot de passe.")
        roots = {i.filename[:-len("level.dat")]: 0 for i in infos if i.filename.split("/")[-1] == "level.dat"}
        if not roots:
            raise SaveError("Pas de monde dans ce zip : il doit contenir le dossier de la save, avec le fichier level.dat.")
        for i in infos:
            for r in roots:
                if i.filename.startswith(r):
                    roots[r] += i.file_size
        root = max(roots, key=roots.get)
        size = sum(i.file_size for i, _ in members(z, root))
        if size > MAX_WORLD:
            raise SaveError("Monde trop gros une fois décompressé (%s)." % eng.human(size))
        data = _level(z, root + "level.dat")
        rel = [r for _, r in members(z, root)]
    name = (data.get("LevelName") or (8, b""))[1].decode("utf-8", "replace")
    mc = ((data.get("Version") or (10, {}))[1].get("Name") or (8, b""))[1].decode("utf-8", "replace")
    if not mc and "DataVersion" not in data:
        mc = "1.8.9"        # avant 1.9 la save ne dit pas sa version
    solo = _uuid(data.get("singleplayer_uuid")) or _uuid((data.get("Player") or (10, {}))[1].get("UUID"))
    people = packs.regulars()
    known = {x["uuid"]: x["name"] for x in people}
    name = re.sub(r"§.", "", name).strip()
    if name.lower() in ("", "world") and root.strip("/"):       # nom par défaut d'un serveur : celui du dossier parle mieux
        name = root.strip("/").split("/")[-1]
    return {"name": name[:60] or "Save", "mc": mc, "release": bool(RELEASE.fullmatch(mc)), "size": size, "root": root,
            "players": sum(1 for r in rel if re.fullmatch(r"(playerdata|players/data)/[0-9a-f-]{36}\.dat", r)),
            "solo": bool(solo or "Player" in data), "solo_uuid": solo, "solo_name": known.get(solo, ""),
            "owners": [{"uuid": x["uuid"], "name": x["name"]} for x in people],
            "others": sorted(r.strip("/").split("/")[-1] for r in roots if r != root and r.strip("/"))[:10]}


def members(z, root):
    """[(entrée du zip, chemin dans le monde)]. Un serveur Bukkit range le Nether et l'End à côté : ils sont remis dedans."""
    places = [(root, "")]
    if root:
        places += [(root[:-1] + "_nether/DIM-1/", "DIM-1/"), (root[:-1] + "_the_end/DIM1/", "DIM1/")]
    out = []
    for i in z.infolist():
        if i.is_dir():
            continue
        for src, dst in places:
            if i.filename.startswith(src):
                rel = packs.safe_rel(dst + i.filename[len(src):])
                if rel and not SKIP.search(rel):
                    out.append((i, rel))
                break
    return out


def plan(token, mc):
    """Ce qui se passera avec cette save en `mc` : {'way': same|up|down, 'need': octets}. Refuse ce qui est impossible."""
    a = get(token)
    if not a["release"]:
        raise SaveError("Cette save vient d'une version d'essai de Minecraft (%s) : ouvre-la d'abord dans une version normale." % (a["mc"] or "inconnue"))
    if not RELEASE.fullmatch(str(mc or "")):
        raise SaveError("Version de Minecraft invalide.")
    way = "same" if ver(a["mc"]) == ver(mc) else "up" if ver(a["mc"]) < ver(mc) else "down"
    if way == "down" and ver(mc) < ver("%d.%d" % worlddown.OLDEST):
        raise SaveError("Cette save est en %s : impossible de la redescendre sous 1.18." % a["mc"])
    return {"way": way, "need": a["size"] * (2 if way == "down" else 1)}


# --------------------------------------------------------------------------- #
# mise en place
# --------------------------------------------------------------------------- #
def _give_solo(world, a, owner, job):
    """Le joueur solo est à part : sans ça, il arriverait sur le serveur les poches vides."""
    level = worlddown.nbt_read(world / "level.dat")
    data = level["Data"][1]
    folder = world / ("players/data" if ver(a["mc"]) >= (26, 1, 0) else "playerdata")
    solo = _uuid(data.get("singleplayer_uuid")) or _uuid((data.get("Player") or (10, {}))[1].get("UUID"))
    if "Player" in data:
        player = dict(data["Player"][1])
    elif solo and (folder / (solo + ".dat")).is_file():
        player = worlddown.nbt_read(folder / (solo + ".dat"))
    else:
        return
    target = owner or solo
    if not UUID_RE.fullmatch(target or "") or (target == solo and (folder / (target + ".dat")).is_file()):
        return
    player["UUID"] = (11, (4, bytes.fromhex(target.replace("-", ""))))
    for k in ("UUIDMost", "UUIDLeast"):
        player.pop(k, None)
    if (folder / (target + ".dat")).is_file():
        shutil.copy2(folder / (target + ".dat"), folder / (target + ".dat_avant-import"))
    worlddown.nbt_write(folder / (target + ".dat"), player)
    names = {x["uuid"]: x["name"] for x in packs.regulars()}
    job.add("Inventaire de la partie solo donné à %s" % (names.get(target) or target[:8] + "…"))


def place(token, d, mc, owner, job):
    """Pose la save dans d/world, dans la version `mc`. Renvoie le bilan."""
    a, todo = get(token), plan(token, mc)
    if owner and owner not in {x["uuid"] for x in packs.regulars()}:
        raise SaveError("Joueur inconnu.")
    world = d / "world"
    if world.exists():
        shutil.rmtree(world)
        job.add("Le monde fourni par le pack est remplacé par ta save")
    job.phase_set("Copie de la save", a["name"])
    job.progress(0, a["size"])
    done = 0
    with zipfile.ZipFile(_paths(token)[0]) as z:
        for info, rel in members(z, a["root"]):
            dest = world / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(dest, "wb") as out:      # la somme de contrôle est vérifiée en lisant
                while True:
                    block = src.read(1 << 20)
                    if not block:
                        break
                    if job.cancelled:
                        raise eng.JobCancelled()
                    out.write(block)
                    done += len(block)
                    job.progress(min(done, a["size"]), a["size"])
    if done != a["size"]:
        raise SaveError("Copie incomplète de la save.")
    job.add("Save « %s » (%s) copiée : %s" % (a["name"], a["mc"], eng.human(done)))
    if a["solo"]:
        _give_solo(world, a, owner, job)
    out = {"name": a["name"], "mc": a["mc"], "way": todo["way"]}
    if todo["way"] == "down":
        out.update(worlddown.downgrade(world, mc, job))
    elif todo["way"] == "up":
        job.add("Save plus ancienne : Minecraft la met à jour en %s au premier démarrage, il sera plus long." % mc)
    return out
