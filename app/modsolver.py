"""Choisit la version de chaque mod : la plus récente qui s'accorde avec les autres mods et avec Minecraft.

Les exigences viennent des jars eux-mêmes (fabric.mod.json, mods.toml), jars embarqués compris, pas du site :
c'est ce que le loader vérifie au démarrage. Une exigence illisible est supposée remplie, l'essai à blanc
du serveur (lifecycle.dry_run) tranche.
"""
import hashlib
import http.client
import io
import json
import re
import shutil
import struct
import threading
import time
import tomllib
import urllib.parse
import zipfile
from concurrent.futures import ThreadPoolExecutor

import mcengine as eng
import modlink
import modpacks as packs
import mods as modman

MAX_CANDIDATES = 12      # versions essayées par mod, de la plus récente à la plus ancienne
MAX_STEPS = 300
LOADERS = {"quilt": ("quilt", "fabric")}     # Quilt charge aussi les mods Fabric
ASSUMED = {"mixinextras", "fabric-language-java", "lowcodefml", "javafml"}      # fournis par le loader


# --------------------------------------------------------------------------- #
# versions
# --------------------------------------------------------------------------- #
class Unreadable(ValueError):
    pass


def parse(v):
    """'1.2.3-beta.1+mc26' -> ([1, 2, 3], ['beta', '1'] ou None)"""
    v = str(v).strip().split("+", 1)[0]
    v = v[1:] if re.match(r"v\d", v) else v
    core, dash, pre = v.partition("-")
    if not re.fullmatch(r"\d+(\.\d+)*", core):
        raise Unreadable(v)
    return [int(x) for x in core.split(".")], ([x for x in pre.split(".") if x] if dash else None)


def compare(a, b):
    (ca, pa), (cb, pb) = a, b
    n = max(len(ca), len(cb))
    ca, cb = ca + [0] * (n - len(ca)), cb + [0] * (n - len(cb))
    if ca != cb:
        return 1 if ca > cb else -1
    if pa is None or pb is None:
        return (pa is None) - (pb is None)      # une version finale passe après ses préversions
    for x, y in zip(pa, pb):
        if x != y:
            if x.isdigit() and y.isdigit():
                return 1 if int(x) > int(y) else -1
            if x.isdigit() != y.isdigit():
                return -1 if x.isdigit() else 1
            return 1 if x > y else -1
    return (len(pa) > len(pb)) - (len(pa) < len(pb))


def _term(v, term):
    m = re.fullmatch(r"(>=|<=|>|<|=|~|\^)?\s*(.+)", term)
    op, want = m[1] or "=", m[2]
    if want in ("*", "x", "X"):
        return True
    wild = re.fullmatch(r"(\d+(?:\.\d+)*)\.[xX*](?:\.[xX*])*", want)
    if wild:
        base = [int(x) for x in wild[1].split(".")]
        if op in ("=", "~", "^"):
            return (v[0] + [0] * len(base))[:len(base)] == base
        want = wild[1]
    w = parse(want)
    c = compare(v, w)
    if op in ("~", "^"):
        head = 2 if op == "~" else 1
        return c >= 0 and (v[0] + [0, 0])[:head] == (w[0] + [0, 0])[:head]
    return {">=": c >= 0, "<=": c <= 0, ">": c > 0, "<": c < 0, "=": c == 0}[op]


def match_fabric(version, pred):
    """Prédicat Fabric : une chaîne (termes liés par ET) ou une liste (OU)."""
    preds = pred if isinstance(pred, list) else [pred]
    for p in preds:
        p = re.sub(r"(>=|<=|>|<|=|~|\^)\s+", r"\1", str(p).strip())
        if p in ("", "*"):
            return True
        try:
            if all(_term(parse(version), t) for t in p.split()):
                return True
        except Unreadable:
            return True
    return not preds


def match_maven(version, spec):
    """Intervalle Forge : [1,2) ou [1,2),[3,) ; une version nue est une préférence, jamais un refus."""
    spec = str(spec or "").replace(" ", "")
    parts = re.findall(r"([\[(])([^\[\]()]*)([\])])", spec)
    if not parts:
        return True
    try:
        v = parse(version)
        for left, body, right in parts:
            low, comma, high = body.partition(",")
            if not comma:
                if compare(v, parse(low)) == 0:
                    return True
                continue
            ok = not low or compare(v, parse(low)) >= (0 if left == "[" else 1)
            if ok and (not high or compare(v, parse(high)) <= (0 if right == "]" else -1)):
                return True
        return False
    except Unreadable:
        return True


# --------------------------------------------------------------------------- #
# lecture d'un jar
# --------------------------------------------------------------------------- #
def read_jar(fh, loader="fabric", depth=0, mc=None):
    """{'ids': {id: [versions]}, 'main': [ids propres], 'needs': {id: test}, 'breaks': {id: test}, 'client': bool}

    Un même jar peut servir à plusieurs loaders : on lit la fiche de celui du monde.
    Un jar embarqué qui refuse la version `mc` ne compte pas : le loader ne le chargera pas.
    """
    out = {"ids": {}, "main": [], "needs": {}, "breaks": {}, "client": False, "refused": {}}
    with zipfile.ZipFile(fh) as z:
        names = set(z.namelist())
        nested = []
        tomls = ["META-INF/neoforge.mods.toml", "META-INF/mods.toml"]
        toml = next((n for n in (tomls if loader == "neoforge" else tomls[::-1]) if n in names), None)
        if "fabric.mod.json" in names and (loader in ("fabric", "quilt") or not toml):
            meta = json.loads(z.read("fabric.mod.json").decode("utf-8", "replace"), strict=False)
            version = str(meta.get("version") or "")
            for i in [meta.get("id")] + list(meta.get("provides") or []):
                out["ids"].setdefault(str(i), []).append(version)
            out["needs"] = {k: ("fabric", v) for k, v in (meta.get("depends") or {}).items()}
            out["breaks"] = {k: ("fabric", v) for k, v in (meta.get("breaks") or {}).items()}
            out["client"] = meta.get("environment") == "client"
            nested = [j.get("file") for j in meta.get("jars") or []]
        else:
            if toml:
                meta = tomllib.loads(z.read(toml).decode("utf-8", "replace"))
                manifest = z.read("META-INF/MANIFEST.MF").decode("utf-8", "replace") if "META-INF/MANIFEST.MF" in names else ""
                m = re.search(r"^Implementation-Version: *(\S+)", manifest, re.M)
                for x in meta.get("mods") or []:
                    version = str(x.get("version") or "")
                    out["ids"].setdefault(str(x.get("modId")), []).append(m[1] if "${" in version and m else version)
                for deps in (meta.get("dependencies") or {}).values():
                    for x in deps if isinstance(deps, list) else []:
                        if str(x.get("side", "BOTH")).upper() == "CLIENT":
                            continue
                        kind = str(x.get("type") or ("required" if x.get("mandatory") else "optional")).lower()
                        test = ("maven", x.get("versionRange") or "")
                        if kind == "required":
                            out["needs"][str(x.get("modId"))] = test
                        elif kind == "incompatible":
                            out["breaks"][str(x.get("modId"))] = test
            if "META-INF/jarjar/metadata.json" in names:
                nested = [j.get("path") for j in json.loads(z.read("META-INF/jarjar/metadata.json")).get("jars") or []]
        out["main"] = list(out["ids"])
        for name in nested if depth < 4 else []:
            try:
                sub = read_jar(io.BytesIO(z.read(name)), loader, depth + 1, mc)
                out["refused"].update(sub["refused"])
                if mc and "minecraft" in sub["needs"] and not ok(mc, sub["needs"]["minecraft"]):
                    out["refused"].update({i: sub["needs"]["minecraft"] for i in sub["main"]})
                    continue
                for k, v in sub["ids"].items():
                    out["ids"].setdefault(k, []).extend(v)
            except Exception:  # noqa: BLE001 : jar embarqué illisible, l'essai à blanc tranchera
                continue
    return out


def ok(version, test):
    return (match_fabric if test[0] == "fabric" else match_maven)(version, test[1])


# --------------------------------------------------------------------------- #
# Modrinth et CurseForge. Un projet CurseForge s'écrit "cf:<numéro>".
# --------------------------------------------------------------------------- #
CF_TYPES = {1: "release", 2: "beta", 3: "alpha"}
_cf_known = {}           # empreinte -> projet, en mémoire seulement : les conditions de CurseForge interdisent d'en garder une copie
_cf_lock = threading.Lock()


def patient(fn, *args, **kw):
    """Une demande à Modrinth ou CurseForge, refaite si le site ne répond pas : un raté ne doit pas tout arrêter."""
    for pause in (2, 5, 12, 25, None):
        try:
            return fn(*args, **kw)
        except eng.JobCancelled:
            raise
        except (OSError, http.client.HTTPException, ValueError, modman.ModsError, eng.JobError) as exc:
            if pause is None:
                raise eng.JobError("Modrinth ou CurseForge ne répond pas, réessaie dans quelques minutes (%s)." % exc)
            time.sleep(pause)


def fingerprint(data):
    """Empreinte CurseForge : murmur2 sans les blancs."""
    b = data.translate(None, b"\t\n\r ")
    mul, mask, h = 0x5bd1e995, 0xffffffff, 1 ^ len(b)
    end = len(b) // 4 * 4
    for (k,) in struct.iter_unpack("<I", b[:end]):
        k = k * mul & mask
        h = (h * mul & mask) ^ ((k ^ k >> 24) * mul & mask)
    tail = b[end:]
    if tail:
        h = (h ^ int.from_bytes(tail, "little")) * mul & mask
    h = (h ^ h >> 13) * mul & mask
    return h ^ h >> 15


def identify(folder, items):
    """{fichier: [projets]} : le même mod sur Modrinth et sur CurseForge, reconnu à son empreinte."""
    out = {m["file"]: [] for m in items}
    found = patient(modman._identify, [m["sha512"] for m in items]) if items else {}
    for m in items:
        pid = (found.get(m["sha512"]) or {}).get("project_id")
        if pid:
            out[m["file"]].append(pid)
    if items and packs.cf_key():
        with _cf_lock:
            db = _cf_known
            new = [m for m in items if m["sha512"] not in db]
            if new:
                prints = {m["sha512"]: fingerprint((folder / m["file"]).read_bytes()) for m in new}
                got = patient(packs.cf, "/fingerprints/432", body={"fingerprints": sorted(set(prints.values()))}).get("data") or {}
                known = {x["file"]["fileFingerprint"]: x["id"] for x in got.get("exactMatches") or []}
                db.update({s: known[f] for s, f in prints.items() if f in known})
        for m in items:
            if db.get(m["sha512"]):
                out[m["file"]].append("cf:%d" % db[m["sha512"]])
    return out


def _is_cf(project):
    return str(project).startswith("cf:")


def supported(projects, loader):
    """{projet: versions de Minecraft où il existe avec ce loader}"""
    out = {}
    cf = [int(p[3:]) for p in projects if _is_cf(p)]
    kinds = [modman.CF_LOADER.get(x) for x in LOADERS.get(loader, (loader,))]
    for i in range(0, len(cf), 50):
        for m in patient(packs.cf, "/mods", body={"modIds": cf[i:i + 50]}).get("data") or []:
            files = [] if m.get("allowModDistribution") is False else m.get("latestFilesIndexes") or []
            out["cf:%d" % m["id"]] = {f.get("gameVersion") for f in files
                                      if f.get("modLoader") in kinds or (not f.get("modLoader") and loader == "forge")}
    mr = [p for p in projects if not _is_cf(p)]
    with ThreadPoolExecutor(max_workers=modman.WORKERS) as pool:
        for p, vs in zip(mr, pool.map(lambda p: project_versions(p, loader), mr)):
            out[p] = {g for v in vs for g in v.get("game_versions") or []}
    return out


def _cf_versions(project, loader, mc):
    """Fichiers CurseForge, mis à la forme d'une version Modrinth."""
    out = []
    for kind in LOADERS.get(loader, (loader,)):
        q = urllib.parse.urlencode({"gameVersion": mc, "modLoaderType": modman.CF_LOADER[kind], "pageSize": 30})
        for f in patient(packs.cf, "/mods/%d/files?%s" % (int(project[3:]), q)).get("data") or []:
            if not f.get("downloadUrl") or mc not in (f.get("gameVersions") or []) or not str(f.get("fileName")).endswith(".jar"):
                continue
            sha1 = next((h.get("value") for h in f.get("hashes") or [] if h.get("algo") == 1), "")
            out.append({
                "id": "cf-%d" % f["id"], "project_id": project, "version_number": f.get("displayName") or f["fileName"],
                "version_type": CF_TYPES.get(f.get("releaseType"), "alpha"), "date_published": f.get("fileDate") or "",
                "files": [{"filename": f["fileName"], "url": f["downloadUrl"], "primary": True, "hashes": {"sha1": sha1}}],
                "dependencies": [{"dependency_type": "required", "project_id": "cf:%d" % d["modId"]}
                                 for d in f.get("dependencies") or [] if d.get("relationType") == modman.CF_REQUIRED]})
    return out


def project_versions(project, loader, mc=None):
    if _is_cf(project):
        return _cf_versions(project, loader, mc)
    q = {"loaders": json.dumps(list(LOADERS.get(loader, (loader,)))), "include_changelog": "false"}
    if mc:
        q["game_versions"] = json.dumps([mc])
    return patient(modman._api, "/project/%s/version?%s" % (urllib.parse.quote(str(project)), urllib.parse.urlencode(q))) or []


def candidates(projects, loader, mc):
    """Versions de toutes les sources, finales d'abord, puis bêtas, de la plus récente à la plus ancienne."""
    vs, seen = [], set()
    for p in [projects] if isinstance(projects, str) else projects:
        for v in project_versions(p, loader, mc):
            f = modman._pick_file(v)
            if not f:
                continue
            sha = (f.get("hashes") or {}).get("sha1") or v["id"]
            if sha not in seen:         # le même fichier est souvent sur les deux sites
                seen.add(sha)
                vs.append(v)
    vs.sort(key=lambda v: str(v.get("date_published") or "")[:19], reverse=True)
    vs.sort(key=lambda v: v.get("version_type") != "release")
    return vs[:MAX_CANDIDATES]


def family(mc):
    """Versions voisines : 26.1.1 et 26.1.2 pour 26.1, de la plus proche à la plus lointaine (3 au plus)."""
    def ver(v):
        return ([int(x) for x in v.split(".")] + [0])[:3]
    man = patient(packs.http_json, modlink.MANIFEST)
    near = [v["id"] for v in man["versions"] if v.get("type") == "release" and v["id"] != mc
            and re.fullmatch(r"\d+\.\d+(\.\d+)?", v["id"]) and ver(v["id"])[:2] == ver(mc)[:2]]
    return sorted(near, key=lambda v: abs(ver(v)[2] - ver(mc)[2]))[:3]


def linkable(loader, mc):
    """Fabric sait passer outre une étiquette de version, et le code du jeu n'est lisible que depuis 26.1."""
    return loader == "fabric" and tuple(int(x) for x in mc.split(".")[:2]) >= modlink.READABLE


# --------------------------------------------------------------------------- #
# résolution
# --------------------------------------------------------------------------- #
class Solver:
    def __init__(self, loader, mc, builtin, cache, job):
        self.loader, self.mc, self.cache, self.job = loader, mc, cache, job
        self.builtin = {k: [str(v)] for k, v in builtin.items()}
        self.mods = {}          # projet -> {name, versions, at, wanted}
        self.dropped = {}       # projet -> raison
        self.metas = {}
        self.absent = set()     # dépendances introuvables
        self.banned = set()     # versions qui plantent à l'essai
        self.tries = {}         # projet -> nombre de versions plantées
        self.widened = set()    # mods dont les versions voisines ont été cherchées
        self.client_side = set()        # à mettre chez les joueurs seulement
        self.optional = set()   # affichage déjà éteint sur le serveur : pris seulement si tout s'accorde chez les joueurs
        self.client_notes = []
        self._family = None
        cache.mkdir(parents=True, exist_ok=True)

    def jar(self, v):
        """Jar d'une version, téléchargé une fois et vérifié."""
        f = modman._pick_file(v)
        path = self.cache / (v["id"] + ".jar")
        if not path.exists():
            patient(self._fetch, f, path)
        return path

    @staticmethod
    def _fetch(f, path):
        part = path.with_suffix(".part")
        modman._download(f["url"], part)
        sums = f.get("hashes") or {}
        algo = next((a for a in ("sha512", "sha1") if sums.get(a)), None)
        if algo and hashlib.new(algo, part.read_bytes()).hexdigest() != sums[algo]:
            part.unlink()
            raise modman.ModsError("Empreinte invalide pour %s" % f.get("filename"))
        part.replace(path)

    def meta(self, v):
        if v["id"] not in self.metas:
            if self.job.cancelled:
                raise eng.JobCancelled()
            try:
                got = read_jar(self.jar(v), self.loader, mc=self.mc)
                if v.get("made_for"):
                    got["needs"].pop("minecraft", None)
                self.metas[v["id"]] = got
            except (zipfile.BadZipFile, ValueError, KeyError):
                self.metas[v["id"]] = {"ids": {}, "main": [], "needs": {}, "breaks": {}, "client": False, "refused": {}}
        return self.metas[v["id"]]

    def near(self, sources):
        """Versions rangées pour une version voisine : leur fichier accepte la nôtre, ou leur code le permet."""
        if self._family is None:
            self._family = family(self.mc)
        out = []
        for other in self._family:
            for v in [x for x in candidates(sources, self.loader, other) if x["id"] not in self.banned][:3]:
                if any(v["id"] == x["id"] for x in out):
                    continue
                try:
                    test = read_jar(self.jar(v), self.loader)["needs"].get("minecraft")
                    if test and not ok(self.mc, test):
                        if not linkable(self.loader, self.mc) or not linkable(self.loader, other):
                            continue
                        lost, _ = modlink.missing(self.jar(v), other, self.mc, self.cache, self.job)
                        if lost:
                            self.job.add("%s : son code demande %s, absent en %s" % (v.get("version_number"), lost[0], self.mc))
                            continue
                        v = dict(v, made_for=other)
                except (zipfile.BadZipFile, ValueError, KeyError, IndexError, struct.error):
                    continue
                out.append(v)
        out.sort(key=lambda v: str(v.get("date_published") or "")[:19], reverse=True)
        out.sort(key=lambda v: v.get("version_type") != "release")
        return out[:4]

    def widen(self, project):
        """Ajoute les versions voisines à un mod déjà retenu. Vrai s'il y en a de nouvelles."""
        if project in self.widened or project not in self.mods:
            return False
        self.widened.add(project)
        m = self.mods[project]
        have = {v["id"] for v in m["versions"]}
        new = [v for v in self.near(m["sources"]) if v["id"] not in have]
        m["versions"] += new
        return bool(new)

    def retry(self, project, why):
        """La version retenue plante : essaie la suivante, puis les voisines, avant d'écarter le mod."""
        m = self.mods[project]
        bad = m["versions"].pop(m["at"])
        self.banned.add(bad["id"])
        self.tries[project] = self.tries.get(project, 0) + 1
        if self.tries[project] <= 3 and (m["versions"] or self.widen(project)):
            m["at"] = min(m["at"], len(m["versions"]) - 1)
            self.job.add("%s : la version %s plante, essai de %s" % (
                m["name"], bad.get("version_number"), m["versions"][m["at"]].get("version_number")))
            return
        m["versions"].insert(0, bad)
        m["at"] = 0
        self.drop(project, why)

    def forced(self):
        """{id du mod: version de Minecraft annoncée} pour les mods pris malgré leur étiquette, jars embarqués compris."""
        out = {}
        for m in self.mods.values():
            v = m["versions"][m["at"]]
            if v.get("made_for"):       # tout le jar a été contrôlé, embarqués compris
                got = self.meta(v)
                out.update({i: v["made_for"] for i in [got["main"][0]] + list(got["refused"])})
        return out

    def owner_of_class(self, name):
        path = name.replace(".", "/") + ".class"
        for p, m in self.mods.items():
            with zipfile.ZipFile(self.jar(m["versions"][m["at"]])) as z:
                if path in z.namelist():
                    return p
        return None

    def has(self, project):
        return any(project in m["sources"] for m in self.mods.values())

    def add(self, project, name, wanted=True, sources=None):
        """Ajoute un mod. `project` est son nom ici, `sources` ses projets sur chaque site. Faux s'il n'a pas de version."""
        if project in self.mods or self.has(project):
            return True
        if project in self.dropped:
            return False
        sources = list(sources or [project])
        vs = candidates(sources, self.loader, self.mc)
        if not vs:
            self.widened.add(project)
            vs = self.near(sources)
        if not vs:
            self.dropped[project] = "pas de version pour %s" % self.mc
            return False
        if not wanted:
            # déjà là sous l'autre site : Fabric API de CurseForge et de Modrinth, par exemple
            main = set(self.meta(vs[0])["main"])
            twin = next((m for m in self.mods.values() if main & set(self.meta(m["versions"][m["at"]])["main"])), None)
            if twin:
                twin["sources"] += sources
                return True
        self.mods[project] = {"name": name, "versions": vs, "at": 0, "wanted": wanted, "sources": sources}
        if not wanted:
            self._announced(project)
        return True

    def _announced(self, project):
        """Dépendances annoncées par le site pour la version retenue."""
        m = self.mods.get(project)
        for d in (m["versions"][m["at"]].get("dependencies") or []) if m else []:
            pid = d.get("project_id")
            if d.get("dependency_type") == "required" and pid and not self.has(pid) and pid not in self.dropped:
                self.add(pid, str(pid), wanted=False)

    def current(self, at=None):
        return {p: self.meta(m["versions"][(at or {}).get(p, m["at"])]) for p, m in self.mods.items()}

    def problems(self, at=None, client=False):
        """[(projet, id en cause, projet qui le fournit ou None, texte)], sur le serveur ou chez les joueurs"""
        metas = {p: m for p, m in self.current(at).items() if client or not (m["client"] or p in self.client_side)}
        have = {k: list(v) for k, v in self.builtin.items()}
        owner, roots = {}, {}
        for p, m in metas.items():
            for i, vs in m["ids"].items():
                have.setdefault(i, []).extend(vs)
                if i in m["main"]:
                    roots.setdefault(i, []).append(vs[0])
                    owner[i] = p
                else:
                    owner.setdefault(i, p)
        if self.loader in ("fabric", "quilt"):      # le jar posé dans mods/ passe avant ceux que d'autres embarquent
            have.update(roots)
        out = []
        for p, m in metas.items():
            for i, test in m["needs"].items():
                if i in ASSUMED:
                    continue
                if i not in have:
                    out.append((p, i, None, "il lui manque %s" % i))
                elif not any(ok(v, test) for v in have[i]):
                    out.append((p, i, owner.get(i), "il demande une autre version de %s" % i))
            for i, test in m["breaks"].items():
                if i in have and i not in m["ids"] and any(ok(v, test) for v in have[i]):
                    out.append((p, i, owner.get(i), "il refuse %s %s" % (i, have[i][0])))
        return out

    def _better(self, bad, mods, client=False):
        """(mod, version) qui règle le plus de choses, ou None. Côté joueurs, sans rien casser côté serveur."""
        best = None
        for p in [x for x in dict.fromkeys(mods) if x in self.mods]:
            for n in range(len(self.mods[p]["versions"])):
                if n != self.mods[p]["at"]:
                    left = len(self.problems({p: n}, client))
                    if left < len(bad) and (best is None or (left, n) < best[:2]) and not (client and self.problems({p: n})):
                        best = (left, n, p)
        return best and (best[2], best[1])

    def _take(self, choice):
        m = self.mods[choice[0]]
        m["at"] = choice[1]
        self.job.add("%s : version %s, pour s'accorder avec les autres mods"
                     % (m["name"], m["versions"][choice[1]].get("version_number")))

    def drop(self, project, why):
        m = self.mods.pop(project)
        self.client_side.discard(project)
        self.dropped[project] = why
        self.job.add("%s : écarté, %s" % (m["name"], why))

    def fetch_missing(self, who, modid):
        """Cherche le mod qui fournit `modid`. Vrai seulement si un mod a vraiment été ajouté."""
        if (who, modid) in self.absent:
            return False
        self.absent.add((who, modid))
        m = self.mods[who]
        listed = [d["project_id"] for d in m["versions"][m["at"]].get("dependencies") or []
                  if d.get("dependency_type") == "required" and d.get("project_id")]
        for pid in listed + list(dict.fromkeys([modid, modid.replace("_", "-"), modid.replace("_", "")])):
            if self.has(pid) or pid in self.dropped:
                continue
            try:
                vs = candidates(pid, self.loader, self.mc)
            except (modman.ModsError, eng.JobError):
                continue
            if vs and modid in self.meta(vs[0])["ids"]:
                before = len(self.mods)
                self.add(vs[0]["project_id"], modid, wanted=False)
                if len(self.mods) > before:
                    return True
        return False

    def solve(self):
        for p in list(self.mods):
            self._announced(p)
        for step in range(MAX_STEPS):
            bad = self.problems()
            if not bad:
                self._drop_useless()
                self._tune_client()
                return
            who, modid, other, why = bad[0]
            if why.startswith("il lui manque") and self.fetch_missing(who, modid):
                continue
            # essaie les autres versions des deux mods en cause ; garde celle qui règle le plus de choses
            best = self._better(bad, (other, who))
            if best and step < MAX_STEPS // 2:
                self._take(best)
                continue
            if any([self.widen(p) for p in dict.fromkeys((other, who)) if p]) and step < MAX_STEPS // 2:
                continue
            if other is None and any(modid in m["ids"] for m in self.current().values() if m["client"]):
                self.client_side.add(who)       # il s'appuie sur un mod d'affichage : sa place est chez les joueurs
                self.job.add("%s : côté joueurs seulement, il s'appuie sur %s" % (self.mods[who]["name"], modid))
                continue
            self.drop(who, why)         # chaque tour retire un mod : la boucle finit toujours
        raise eng.JobError("Trop de mods à accorder d'un coup : décoches-en quelques-uns et recommence.")

    def _tune_client(self):
        """Chez les joueurs, les mods d'affichage comptent aussi : accorde leurs versions. Ne retire que les facultatifs."""
        for _ in range(20):
            bad = self.problems(client=True)
            best = bad and next((b for b in (self._better(bad, (x[2], x[0]), True) for x in bad) if b), None)
            if best:
                self._take(best)
                continue
            if any([self.widen(p) for x in bad for p in (x[2], x[0]) if p]):
                continue
            extra = next((x for x in bad if x[0] in self.optional), None)
            if not extra:
                break
            self.drop(extra[0], extra[3])
        self.client_notes = ["%s : %s" % (self.mods[x[0]]["name"], x[3]) for x in bad]

    def _drop_useless(self):
        """Une bibliothèque ajoutée pour un mod finalement écarté n'a plus de raison d'être."""
        while True:
            metas = self.current()
            used = {i for m in metas.values() for i in m["needs"]}
            asked = {d.get("project_id") for m in self.mods.values() for d in m["versions"][m["at"]].get("dependencies") or []
                     if d.get("dependency_type") == "required"}
            idle = [p for p, m in self.mods.items()
                    if not m["wanted"] and not asked & set(m["sources"]) and not used & set(metas[p]["ids"])]
            if not idle:
                return
            for p in idle:
                del self.mods[p]
                self.client_side.discard(p)

    def install(self, folder):
        """Copie les jars retenus. Renvoie {nom de fichier: projet}."""
        folder.mkdir(parents=True, exist_ok=True)
        out = {}
        for p, m in self.mods.items():
            v = m["versions"][m["at"]]
            name = modman._safe_name(modman._pick_file(v).get("filename") or v["id"] + ".jar")
            name += "" if name.endswith(".jar") else ".jar"
            shutil.copy2(self.jar(v), folder / name)
            if p in self.client_side:
                (folder / name).rename(folder / (name + ".disabled"))
            out[name] = p
        return out

    def owner_of(self, modid):
        return next((p for p, m in self.current().items() if modid in m["ids"]), None)


def prefetch(solver, mods):
    """mods : {projet: sources}. Récupère en parallèle les listes de versions puis les jars les plus récents."""
    with ThreadPoolExecutor(max_workers=modman.WORKERS) as pool:
        found = dict(zip(mods, pool.map(lambda s: candidates(s, solver.loader, solver.mc), mods.values())))
        list(pool.map(solver.jar, [v[0] for v in found.values() if v]))
    return found
