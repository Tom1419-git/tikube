"""Passe un monde dans une version plus ancienne, avec Chunker (libre, MIT, https://github.com/HiveGamesOSS/Chunker).

Minecraft ne sait pas redescendre un monde. Chunker réécrit le terrain, les coffres et les cadres. Il ne garde ni les
créatures ni les blocs qui n'existent pas dans la version visée. Il ne lit que le joueur solo (level.dat) : les joueurs
du serveur lui sont donc passés un par un, inventaire puis coffre de l'Ender.
"""
import gzip
import hashlib
import os
import re
import shutil
import struct
import subprocess
import time
import urllib.request

import config
import mcengine as eng

VERSION = "1.22.1"
URL = "https://github.com/HiveGamesOSS/Chunker/releases/download/%s/chunker-cli-%s.jar" % (VERSION, VERSION)
SHA256 = "298d90e76042787fca2ff67aafe56fbfedac70a9bc1d2b5ba6381c6127feb0cc"
OLDEST = (1, 18)        # avant, le monde perdrait tout ce qui est sous 0 et au-dessus de 256
RAM_GB = max(1, min(5, config.MAX_RAM))
KEEP_TAGS = ("Health", "foodLevel", "foodSaturationLevel", "foodExhaustionLevel", "XpLevel", "XpP", "XpTotal", "XpSeed",
             "Score", "SelectedItemSlot", "UUID")
DIMS = ("minecraft:overworld", "minecraft:the_nether", "minecraft:the_end")
NUM = {1: ">b", 2: ">h", 3: ">i", 4: ">q", 5: ">f", 6: ">d"}
ARR = {7: 1, 11: 4, 12: 8}


# --------------------------------------------------------------------------- #
# NBT : chaque valeur est (type, contenu), pour réécrire exactement ce qui a été lu
# --------------------------------------------------------------------------- #
def nbt_read(path):
    raw = path.read_bytes()
    b = gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw
    pos = [0]

    def num(fmt):
        v = struct.unpack_from(fmt, b, pos[0])[0]
        pos[0] += struct.calcsize(fmt)
        return v

    def take(n):
        pos[0] += n
        return b[pos[0] - n:pos[0]]

    def value(t):
        if t in NUM:
            return num(NUM[t])
        if t in ARR:
            n = num(">i")
            return n, take(n * ARR[t])
        if t == 8:
            return take(num(">H"))
        if t == 9:
            k = num(">b")
            return k, [value(k) for _ in range(num(">i"))]
        out = {}
        while True:
            k = num(">b")
            if not k:
                return out
            name = take(num(">H")).decode("utf-8", "surrogateescape")
            out[name] = (k, value(k))
    if num(">b") != 10:
        raise eng.JobError("Fichier de joueur illisible : %s" % path.name)
    take(num(">H"))
    return value(10)


def nbt_write(path, data):
    out = bytearray(b"\x0a\x00\x00")

    def value(t, v):
        if t in NUM:
            out.extend(struct.pack(NUM[t], v))
        elif t in ARR:
            out.extend(struct.pack(">i", v[0]) + v[1])
        elif t == 8:
            out.extend(struct.pack(">H", len(v)) + v)
        elif t == 9:
            out.extend(struct.pack(">bi", v[0], len(v[1])))
            for x in v[1]:
                value(v[0], x)
        else:
            for name, (k, x) in v.items():
                n = name.encode("utf-8", "surrogateescape")
                out.extend(struct.pack(">bH", k, len(n)) + n)
                value(k, x)
            out.append(0)
    value(10, data)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(bytes(out)))


# --------------------------------------------------------------------------- #
# Chunker
# --------------------------------------------------------------------------- #
def tool(job):
    f = eng.STATE / "tools" / ("chunker-cli-%s.jar" % VERSION)
    if not f.exists():
        f.parent.mkdir(parents=True, exist_ok=True)
        job.phase_set("Téléchargement de Chunker")
        part = f.with_suffix(".part")
        with urllib.request.urlopen(URL, timeout=60) as r, open(part, "wb") as out:
            shutil.copyfileobj(r, out)
        part.replace(f)
    if hashlib.sha256(f.read_bytes()).hexdigest() != SHA256:
        f.unlink()
        raise eng.JobError("Chunker : empreinte inattendue, fichier refusé.")
    return str(f)


def _offline():
    """Préfixe qui coupe le réseau, là où le système permet de le faire sans être root (rarement dans un conteneur)."""
    try:
        done = subprocess.run(["unshare", "-r", "-n", "true"], capture_output=True, timeout=10)
        return ["unshare", "-r", "-n"] if done.returncode == 0 else []
    except (OSError, subprocess.TimeoutExpired):
        return []


def _run(job, args, log, on_percent=None, ram=RAM_GB):
    """Sans réseau quand c'est possible, et en basse priorité."""
    cmd = _offline() + ["nice", "-n", "10", eng.ensure_java("21", job) + "/bin/java", "-Xmx%dG" % ram, "-jar", tool(job)] + args
    with open(log, "wb") as out:
        proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=str(log.parent),
                                env=eng.java_env({}, eng.java_home("21")))
    job.procs = [proc]
    try:
        while proc.poll() is None:
            if job.cancelled:
                raise eng.JobCancelled()
            if on_percent:
                with open(log, "rb") as fh:
                    fh.seek(max(0, os.path.getsize(log) - 4000))
                    seen = re.findall(rb"(\d+)\.\d+%", fh.read())
                if seen:
                    on_percent(int(seen[-1]))
            time.sleep(0.5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        job.procs = []
    return proc.returncode, log.read_text(errors="replace")


def fmt(job, mc, work):
    """26.4.1 -> JAVA_26_4 quand Chunker ne distingue pas les correctifs."""
    known = set(re.findall(r"JAVA_[\d_]+\d", _run(job, ["-f", "?", "-i", str(work), "-o", "x"], work / "liste.log", ram=1)[1]))
    parts = mc.split(".")
    for n in (len(parts), len(parts) - 1):
        name = "JAVA_" + "_".join(parts[:n])
        if n >= 2 and name in known:
            return name
    raise eng.JobError("Chunker ne sait pas encore écrire un monde en %s." % mc)


def _convert(job, src, dst, form, log, on_percent=None, ram=RAM_GB):
    code, text = _run(job, ["-i", str(src), "-f", form, "-o", str(dst)], log, on_percent, ram)
    if code or "Conversion complete" not in text or not (dst / "level.dat").is_file():
        raise eng.JobError("La conversion a échoué, le monde d'origine n'a pas changé.\n" + "\n".join(text.strip().splitlines()[-12:]))
    return text


def _items(job, level, player, form, work):
    """Objets d'un joueur convertis : {'Inventory', 'equipment'}."""
    src, dst = work / "un", work / "un-sortie"
    for d in (src, dst):
        shutil.rmtree(d, ignore_errors=True)
    data = dict(level["Data"][1])
    data.pop("singleplayer_uuid", None)
    data["Player"] = (10, player)
    nbt_write(src / "level.dat", dict(level, Data=(10, data)))
    (src / "region").mkdir()
    _convert(job, src, dst, form, work / "un.log", ram=1)
    got = nbt_read(dst / "level.dat")["Data"][1].get("Player")
    alone = sorted((dst / "players/data").glob("*.dat"))        # rangement à partir de 26.1
    if not got and alone:
        got = (10, nbt_read(alone[0]))
    if not got:
        raise eng.JobError("Inventaire d'un joueur perdu pendant la conversion.")
    return got[1]


def _count(tag):
    return len(tag[1][1]) if tag else 0


def _player(job, level, old, form, mc, work):
    new = _items(job, level, old, form, work)
    if _count(old.get("EnderItems")):
        chest = {k: v for k, v in old.items() if k != "equipment"}
        chest["Inventory"] = old["EnderItems"]
        new["EnderItems"] = _items(job, level, chest, form, work).get("Inventory", (9, (10, [])))
    for k in KEEP_TAGS:
        if k in old:
            new[k] = old[k]
    dim = old.get("Dimension", (8, b""))
    name = dim[1].decode("utf-8", "replace") if dim[0] == 8 else ""
    if name in DIMS:
        new["Dimension"] = (8, name.encode())
    else:                       # dimension d'un mod : retour au point de départ
        new.pop("Dimension", None)
        new.pop("Pos", None)
    bed = (old.get("respawn") or (10, {}))[1]
    if "pos" in bed and tuple(eng_ver(mc)) >= (1, 21, 9):
        new["respawn"] = old["respawn"]
    elif "pos" in bed and tuple(eng_ver(mc)) < (1, 21, 5):
        x, y, z = struct.unpack(">3i", bed["pos"][1][1])
        new.update(SpawnX=(3, x), SpawnY=(3, y), SpawnZ=(3, z), SpawnForced=(1, 0))
        new["SpawnDimension"] = bed.get("dimension", (8, DIMS[0].encode()))
    else:
        new.update({k: old[k] for k in ("SpawnX", "SpawnY", "SpawnZ", "SpawnForced", "SpawnDimension") if k in old})
    return new


def eng_ver(mc):
    return [int(x) for x in re.findall(r"\d+", mc)]


def downgrade(world, mc, job):
    """Convertit sur place une COPIE de monde. L'original n'est jamais donné à cette fonction."""
    work, out = world.parent / ".conversion", world.parent / ".converti"
    for d in (work, out):
        shutil.rmtree(d, ignore_errors=True)
    work.mkdir()
    try:
        form = fmt(job, mc, work)
        job.phase_set("Conversion du monde", "vers %s" % mc)
        job.progress(0, 100)
        text = _convert(job, world, out, form, work / "monde.log", lambda n: job.progress(n, 100))
        have = {p.name for p in world.rglob("*.mca") if p.parent.name == "region" and p.stat().st_size > 8192}
        got = {p.name for p in out.rglob("*.mca") if p.parent.name == "region"}
        if have and not got:
            raise eng.JobError("La conversion n'a produit aucun terrain, le monde d'origine n'a pas changé.")
        lost = sorted(set(re.findall(r"Missing block mapping for ChunkerBlockIdentifier\{type=(\w+)", text)))
        custom = sorted(set(re.findall(r"Missing block mapping for [^\n]*?([a-z0-9_]+:[a-z0-9_/]+)", text)))
        if lost or custom:
            job.add("Blocs absents en %s, retirés : %s" % (mc, ", ".join([x.lower() for x in lost] + custom)[:1500]))
        job.phase_set("Conversion des joueurs")
        level = nbt_read(world / "level.dat")
        files = sorted(p for d in ("playerdata", "players/data") for p in (world / d).glob("*.dat"))
        dest = out / ("players/data" if (out / "dimensions").is_dir() else "playerdata")
        names = {x.get("uuid"): x.get("name") for x in eng.read_json(world.parent / "usercache.json", []) if isinstance(x, dict)}
        players = []
        for n, f in enumerate(files):
            job.progress(n, len(files))
            old = nbt_read(f)
            new = _player(job, level, old, form, mc, work)
            nbt_write(dest / f.name, new)
            a = _count(old.get("Inventory")) + len((old.get("equipment") or (10, {}))[1]) + _count(old.get("EnderItems"))
            b = _count(new.get("Inventory")) + len((new.get("equipment") or (10, {}))[1]) + _count(new.get("EnderItems"))
            who = names.get(f.stem) or f.stem[:8] + "…"
            players.append([who, b, a])
            job.add("Joueur %s : %d piles d'objets sur %d reprises" % (who, b, a))
        shutil.rmtree(world)
        out.rename(world)
        job.add("Monde converti en %s. Les créatures (animaux, villageois) ne sont pas reprises." % mc)
        return {"blocks": [x.lower() for x in lost] + custom, "players": players}
    finally:
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(out, ignore_errors=True)
