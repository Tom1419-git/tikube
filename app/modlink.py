"""Un mod écrit pour 26.1.2 peut-il tourner en 26.1 ? On regarde son code, pas son étiquette.

Depuis 26.1 le code de Minecraft n'est plus brouillé : chaque classe, méthode et champ que le mod utilise peut être
cherché dans les deux versions du jeu. S'il manque quelque chose dans la version visée, le mod est refusé.
"""
import hashlib
import io
import re
import struct
import zipfile

import mcengine as eng
import modpacks as packs

READABLE = (26, 1)          # première version au code lisible
MANIFEST = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
MIXIN = "Lorg/spongepowered/asm/mixin/Mixin;"
GAME = re.compile(r"(net/minecraft|com/mojang)/[\w/$]+")
_index = {}


def read_class(b):
    """{name, super, members, refs, classes, texts, shape}"""
    n = struct.unpack_from(">H", b, 8)[0]
    pool, i, at = [None] * n, 1, 10
    while i < n:
        t = b[at]
        if t == 1:
            size = struct.unpack_from(">H", b, at + 1)[0]
            pool[i] = (1, b[at + 3:at + 3 + size].decode("utf-8", "replace"))
            at += 3 + size
        elif t in (3, 4):
            pool[i] = (t, b[at + 1:at + 5])
            at += 5
        elif t in (5, 6):
            pool[i] = (t, b[at + 1:at + 9])
            at += 9
            i += 1
        elif t in (7, 8, 16, 19, 20):
            pool[i] = (t, struct.unpack_from(">H", b, at + 1)[0])
            at += 3
        elif t == 15:
            pool[i] = (t, struct.unpack_from(">BH", b, at + 1))
            at += 4
        else:
            pool[i] = (t, struct.unpack_from(">HH", b, at + 1))
            at += 5
        i += 1

    def text(k):
        return pool[k][1]

    def cls(k):
        return text(pool[k][1]) if k else ""
    _, this, sup, ni = struct.unpack_from(">HHHH", b, at)
    at += 8
    parents = [cls(sup)] + [cls(k) for k in struct.unpack_from(">%dH" % ni, b, at)]
    at += 2 * ni
    members = set()
    for _ in range(2):
        count = struct.unpack_from(">H", b, at)[0]
        at += 2
        for _ in range(count):
            _, name, desc, na = struct.unpack_from(">HHHH", b, at)
            at += 8
            members.add(text(name) + " " + text(desc))
            for _ in range(na):
                at += 6 + struct.unpack_from(">I", b, at + 2)[0]
    refs = set()
    for x in pool:
        if x and x[0] in (9, 10, 11):
            name, desc = pool[x[1][1]][1]
            refs.add((cls(x[1][0]), text(name) + " " + text(desc)))
    classes = {text(x[1]) for x in pool if x and x[0] == 7}
    texts = {x[1] for x in pool if x and x[0] == 1}
    values = {repr(x) for x in pool if x and x[0] in (3, 4, 5, 6)}
    shape = hashlib.sha1(repr((sorted(parents), sorted(members), sorted(refs), sorted(texts), sorted(values))).encode()).digest()
    return {"name": cls(this), "parents": [p for p in parents if p], "members": members, "refs": refs,
            "classes": classes, "texts": texts, "shape": shape}


def read_all(fh, depth=0):
    """Classes d'un jar, jars embarqués compris."""
    out = {}
    with zipfile.ZipFile(fh) as z:
        for n in z.namelist():
            if n.endswith(".class") and not n.startswith("META-INF/"):
                c = read_class(z.read(n))
                out[c["name"]] = c
            elif n.endswith(".jar") and depth < 3:
                out.update(read_all(io.BytesIO(z.read(n)), depth + 1))
    return out


def game(mc, folder, job):
    """{classe: (parents, membres, forme)} du jeu, côté joueur et côté serveur réunis."""
    if mc not in _index:
        man = packs.http_json(MANIFEST)
        url = next(v["url"] for v in man["versions"] if v["id"] == mc)
        out = {}
        for side in ("client", "server"):
            if job.cancelled:
                raise eng.JobCancelled()
            d = packs.http_json(url)["downloads"][side]
            f = folder / ("jeu-%s-%s.jar" % (mc, side))
            packs.download(d["url"], f)
            if hashlib.sha1(f.read_bytes()).hexdigest() != d["sha1"]:
                raise eng.JobError("Fichier du jeu abîmé pendant le téléchargement.")
            with zipfile.ZipFile(f) as z:
                inner = next((n for n in z.namelist() if n.startswith("META-INF/versions/") and n.endswith(".jar")), None)
                src = io.BytesIO(z.read(inner)) if inner else f
            with zipfile.ZipFile(src) as z:
                for n in z.namelist():
                    if n.endswith(".class") and GAME.match(n):
                        c = read_class(z.read(n))
                        if c["name"] in out and side == "server":
                            continue
                        out[c["name"]] = (c["parents"], c["members"], c["shape"])
            f.unlink()
        _index.clear() if len(_index) > 2 else None
        _index[mc] = out
    return _index[mc]


def _find(owner, member, world, own):
    """Le membre existe-t-il dans la classe ou un de ses parents ?"""
    todo, seen = [owner], set()
    while todo:
        c = todo.pop()
        if c in seen:
            continue
        seen.add(c)
        parents, members = (world[c][0], world[c][1]) if c in world else (own[c]["parents"], own[c]["members"]) if c in own else ((), ())
        if member in members:
            return True
        todo += parents
    return False


def missing(jar, made_for, mc, folder, job):
    """(ce que le mod utilise en `made_for` et qui n'existe pas en `mc`, classes du jeu modifiées par le mod et différentes)."""
    a, b = game(made_for, folder, job), game(mc, folder, job)
    own = read_all(jar)
    lost, touched = set(), set()
    for c in own.values():
        for k in c["classes"]:
            if k in a and k not in b:
                lost.add(k)
        for owner, member in c["refs"]:
            if _find(owner, member, a, own) and not _find(owner, member, b, own):
                lost.add("%s.%s" % (owner, member))
        if MIXIN in c["texts"]:
            for t in c["texts"]:
                for k in re.findall(GAME.pattern.replace("(net", "(?:net"), t):
                    if k in a and k not in b:
                        lost.add(k)
                m = re.fullmatch(r"L([\w/$]+);([\w$<>]+)[:]?(\(.*|[\[BCDFIJSZL].*)", t)
                if m and m[1] in a and _find(m[1], m[2] + " " + m[3], a, own) and not _find(m[1], m[2] + " " + m[3], b, own):
                    lost.add("%s.%s %s" % (m[1], m[2], m[3]))
                if re.fullmatch(r"L[\w/$]+;", t) and t[1:-1] in a and a[t[1:-1]][2] != b.get(t[1:-1], (0, 0, 0))[2]:
                    touched.add(t[1:-1])
        for k in c["parents"]:
            if k in a and k in b and a[k][1] != b[k][1]:
                touched.add(k)
    return sorted(lost), sorted(touched)
