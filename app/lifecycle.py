"""Vie d'un monde : changement de version, et copies gardées un temps limité.

- upgrade() : le monde est copié dans un nouveau monde, l'ancien n'est jamais ouvert dans la nouvelle version.
- state/retention.json tient ce qui sera effacé après KEEP_DAYS :
    local   : anciens mondes encore sur le serveur (après un changement de version)
    archives: archives faites PAR ces actions, jamais une sauvegarde classique
    removed : mondes retirés du catalogue, que l'on peut remettre tant que leur copie existe
- Une sauvegarde classique n'est jamais notée ici : seule la purge automatique la concerne,
  et cette purge ignore les copies à durée limitée.
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time

import guard
import mcengine as eng
import modpacks as packs
import mods as modman
import modsolver
import taskqueue as tq
import worlddown
import worldzip

DB = eng.STATE / "retention.json"
KEEP_DAYS = 30
WARN_DAYS = 3
DAY = 86400
_lock = threading.RLock()
# Tout ce que le loader réinstalle, et ce qui se recrée tout seul
NOT_COPIED = ("mods", "libraries", "versions", ".fabric", ".quilt", "logs", "crash-reports", "cache",
              "run.sh", "run.bat", "user_jvm_args.txt", "mcadmin-start.sh", "mcadmin-pack.json")
MC_RE = re.compile(r"\d+\.\d+(\.\d+)?")


# --------------------------------------------------------------------------- #
# registre
# --------------------------------------------------------------------------- #
def _db():
    raw = eng.read_json(DB, {})
    return {k: dict(raw.get(k) or {}) for k in ("local", "archives", "removed")}


def _update(fn):
    with _lock:
        data = _db()
        out = fn(data)
        eng.write_json(DB, data)
        return out


def info():
    data = _db()
    return {
        "days": KEEP_DAYS,
        "imported": [w["id"] for w in eng.worlds() if w.get("imported")],
        "local": {k: {"due": v["due"], "successor": v.get("successor", "")} for k, v in data["local"].items()},
        "removed": [{"id": k, "name": v["entry"].get("name", k), "loader": v["entry"].get("loader", ""),
                     "due": v["due"]} for k, v in data["removed"].items()],
    }


def expiry(name):
    return (_db()["archives"].get(name) or {}).get("due")


def promote(name):
    """Une sauvegarde classique est tombée sur cette archive, identique : elle devient classique."""
    if name in _db()["archives"]:
        _update(lambda d: d["archives"].pop(name, None))


def keep(wid):
    """« Garder » : annule l'effacement de l'ancien monde et de sa copie."""
    def fn(d):
        item = d["local"].pop(wid, None)
        if not item:
            raise eng.JobError("Aucun effacement prévu pour ce monde.")
        d["archives"].pop(item.get("archive"), None)
    _update(fn)


def safety_copy(wid, job, why):
    """Copie vérifiée dans les sauvegardes, gardée KEEP_DAYS. Une archive classique identique suffit."""
    before = _db()["archives"]
    name = eng.do_backup(wid, job, strict=True)
    if job.cancelled:
        raise eng.JobCancelled()
    if not eng.known_backup(wid, name):
        raise eng.JobError("Copie de sécurité non confirmée : rien n'est modifié.")
    reused = bool(job.result.get("unchanged"))
    job.result.clear()
    if reused and name not in before:
        job.add("Copie de sécurité : %s, déjà faite (sauvegarde classique)" % name)
        return name
    due = int(time.time()) + KEEP_DAYS * DAY
    _update(lambda d: d["archives"].__setitem__(name, {"world": wid, "due": due, "why": why}))
    job.add("Copie de sécurité : %s, gardée %d jours" % (name, KEEP_DAYS))
    return name


# --------------------------------------------------------------------------- #
# retirer, remettre, copier
# --------------------------------------------------------------------------- #
def remove(wid, job, delete_files):
    w = eng.world(wid)
    if eng.find_java(eng.wdir(w)):
        raise eng.JobError("Arrête d'abord le monde.")
    archive = ""
    if delete_files and eng.wdir(w).exists() and not eng.is_incomplete(wid):
        archive = safety_copy(wid, job, "supprimé")
    packs.remove_world(wid, job, delete_files)
    guard.unsleep(wid)
    due = int(time.time()) + KEEP_DAYS * DAY

    def fn(d):
        old = d["local"].pop(wid, None) or {}
        d["removed"][wid] = {"entry": w, "due": due, "archive": archive or old.get("archive", "")}
    _update(fn)


def put_back(wid):
    """Remet au catalogue un monde retiré ; son contenu se recharge avec « Charger une sauvegarde »."""
    def fn(d):
        item = d["removed"].get(wid)
        if not item:
            raise eng.JobError("Ce monde n'est plus dans la liste des mondes retirés.")
        if any(x.get("id") == wid for x in eng.worlds()):
            raise eng.JobError("Un monde porte déjà cet identifiant.")
        eng.save_worlds(eng.worlds() + [item["entry"]])
        del d["removed"][wid]
    _update(fn)


def copy(wid, job, new_id, new_name):
    safety_copy(wid, job, "dupliqué")
    src = eng.world(wid)
    eng.copy_world(wid, job, new_id, new_name)
    items = eng.worlds()
    for x in items:         # sans ces champs, l'onglet Mods ne sait pas quelle version viser
        if x["id"] == new_id:
            x.update({k: src[k] for k in ("mod_loader", "mc_version", "ram_gb", "pack") if k in src})
    eng.save_worlds(items)


# --------------------------------------------------------------------------- #
# changement de version
# --------------------------------------------------------------------------- #
def ver(v):
    p = [int(x) for x in str(v).split(".")]
    return tuple(p + [0] * (3 - len(p)))


def current(w):
    t = modman.target(w)
    mc = str(w.get("mc_version") or t.get("mc") or "")
    return (t.get("loader") or "vanilla"), mc


_versions = {"at": 0, "list": []}


def versions(w):
    """Versions stables de Minecraft, de la plus récente à la plus ancienne possible (1.18 en redescendant)."""
    if time.time() - _versions["at"] > 3600:
        man = packs.http_json("https://piston-meta.mojang.com/mc/game/version_manifest_v2.json")
        _versions["list"] = [v["id"] for v in man.get("versions") or []
                             if v.get("type") == "release" and MC_RE.fullmatch(v.get("id", ""))]
        _versions["at"] = time.time()
    mc = current(w)[1]
    return [v for v in _versions["list"] if not mc or ver(v) >= min(ver(mc), worlddown.OLDEST + (0,))]


def goes_down(now_mc, mc):
    return bool(now_mc) and ver(mc) < ver(now_mc)


def space(w, down=False):
    """Place à prévoir. En redescendant, la copie et le monde converti existent un moment tous les deux."""
    return packs.space_plan(world_size(w) * (2 if down else 1) + packs.LOADER_OVERHEAD)


def check_target(w, loader, mc):
    now_loader, now_mc = current(w)
    loader, mc = str(loader or "").strip().lower(), str(mc or "").strip()
    if loader not in packs.LOADER_LABEL:
        raise eng.JobError("Loader inconnu.")
    if not MC_RE.fullmatch(mc):
        raise eng.JobError("Version de Minecraft invalide.")
    if goes_down(now_mc, mc) and ver(mc) < worlddown.OLDEST:
        raise eng.JobError("Impossible de redescendre sous 1.18 : tout ce qui est sous la couche 0 serait perdu.")
    if (loader, mc) == (now_loader, now_mc):
        raise eng.JobError("Le monde est déjà en %s %s." % (packs.LOADER_LABEL[loader], mc))
    return loader, mc


def new_id(w, mc):
    """Identifiant libre. La version est devant : les sauvegardes des deux mondes ne se mélangent pas."""
    base = re.sub(r"^mc[0-9-]+-", "", w["id"])
    for n in range(1, 50):
        head = "mc%s%s-" % (mc.replace(".", "-"), "" if n == 1 else "-%d" % n)
        cand = (head + base)[:31].rstrip("-_")
        try:
            return packs.validate_new_id(cand)
        except eng.JobError:
            continue
    raise eng.JobError("Aucun identifiant libre pour le nouveau monde.")


_support = {}


def mod_support(w, loader):
    """Pour chaque mod du monde, les versions de Minecraft où il existe avec ce loader (Modrinth et CurseForge)."""
    wanted = versions(w)
    items = modman.list_mods(w)
    key = (loader, tuple(m["sha512"] for m in items), tuple(wanted))
    hit = _support.get(w["id"])
    if not hit or hit[0] != key or time.time() - hit[1] > 900:
        ids = modsolver.identify(modman.mods_dir(w), items) if loader != "vanilla" else {}
        mcs = modsolver.supported(sorted({p for ps in ids.values() for p in ps}), loader)
        data = {}
        for m in items:
            ps = ids.get(m["file"]) or []
            have = set().union(*(mcs.get(p, ()) for p in ps))
            # rangé pour 26.1.2, demandé en 26.1 : son code est contrôlé pendant le passage
            near = [v for v in wanted if v not in have and modsolver.linkable(loader, v) and any(
                ver(x)[:2] == ver(v)[:2] for x in have if x and MC_RE.fullmatch(x))]
            data[m["file"]] = {"project": ps[0] if ps else "", "known": bool(ps), "near": near,
                               "mcs": [v for v in wanted if v in have or v in near]}
        hit = (key, time.time(), data)
        _support[w["id"]] = hit
    return [dict(hit[2][m["file"]], file=m["file"], name=m["name"], enabled=m["enabled"]) for m in items]


def _excludes(d, w):
    level = worldzip.level_name(d)
    out = ["./" + x for x in NOT_COPIED] + ["./*.jar"]
    out += ["./%s/%s" % (level, x) for x in sorted(worldzip.SKIP_DIRS)]
    out += ["./%s/data/DistantHorizons.sqlite*" % level, "./%s/session.lock" % level]
    return out + ["./" + str(e).strip("/") for e in w.get("exclude") or []]


def world_size(w):
    d = eng.wdir(w)
    return sum(p.stat().st_size for p, _ in worldzip.world_files(w)[1]) + eng.du_bytes(d / "config")


def _copy_files(w, dest, job):
    d = eng.wdir(w)
    total = world_size(w)
    job.phase_set("Copie du monde")
    job.progress(0, total)
    err_a, err_b = eng.ErrSink(), eng.ErrSink()
    p_tar = subprocess.Popen(["tar", "-C", str(d), "--anchored", "--wildcards", "--no-wildcards-match-slash"]
                             + ["--exclude=" + e for e in _excludes(d, w)] + ["-cf", "-", "."],
                             stdout=subprocess.PIPE, stderr=err_a.fh)
    p_ext = subprocess.Popen(["tar", "-C", str(dest), "-xf", "-", "--no-same-owner"],
                             stdin=subprocess.PIPE, stderr=err_b.fh)
    job.procs = [p_tar, p_ext]
    n = {"n": 0}

    def on_chunk(chunk):
        n["n"] += len(chunk)
        job.progress(min(n["n"], total), total)
    t = threading.Thread(target=eng.relay, args=(p_tar.stdout, p_ext.stdin, on_chunk), daemon=True)
    t.start()
    rc_a = p_tar.wait()
    t.join(timeout=60)
    rc_b = p_ext.wait()
    job.procs = []
    if job.cancelled:
        raise eng.JobCancelled()
    if rc_a or rc_b:
        raise eng.JobError("Copie : %s" % ((err_a.read() + err_b.read())[-300:] or "code %s/%s" % (rc_a, rc_b)))
    # chaque fichier du monde doit être là, à la bonne taille
    for p, rel in worldzip.world_files(w)[1]:
        q = dest / rel
        if not q.is_file() or q.stat().st_size != p.stat().st_size:
            raise eng.JobError("Copie incomplète : %s" % rel)


def dry_run(d, launch, job):
    """Démarre le serveur sans accepter l'EULA : le loader contrôle tous les mods, puis tout s'arrête avant le monde.

    Renvoie (vrai si tout s'accorde, sortie).
    """
    (d / "eula.txt").write_text("eula=false\n")
    command = packs.write_launch(d, launch, min(3, packs.MAX_RAM))
    env = eng.java_env({}, launch["home"])
    env.update(JAVA_HOME=launch["home"], PATH=launch["home"] + "/bin:" + env.get("PATH", os.environ.get("PATH", "")))
    log = d / ".essai.log"
    proc = None
    try:
        with open(log, "wb") as out:
            proc = subprocess.Popen(["bash", "-c", "exec " + command], cwd=str(d), env=env, stdout=out,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
            job.procs = [proc]
            end = time.time() + 240
            while proc.poll() is None and time.time() < end:
                if job.cancelled:
                    raise eng.JobCancelled()
                time.sleep(0.5)
        text = log.read_text(errors="replace")
        return bool(re.search(r"agree to the EULA", text, re.I)), text
    finally:
        if proc and proc.poll() is None:
            proc.kill()
            proc.wait()
        job.procs = []
        log.unlink(missing_ok=True)


def real_run(d, launch, job):
    """Démarre vraiment le serveur, sur un petit monde jetable et un port à part : certains mods ne plantent que là.

    Renvoie (vrai s'il est resté debout, sortie).
    """
    props, kept = d / "server.properties", None
    if props.is_file():
        kept = props.read_bytes()
    ours = {"level-name": ".essai-monde", "level-type": "minecraft\\:flat", "enable-rcon": "false", "enable-query": "false",
            "server-ip": "127.0.0.1", "server-port": "25597", "white-list": "true", "view-distance": "4"}
    lines = [x for x in (kept or b"").decode("utf-8", "replace").splitlines() if x.split("=")[0].strip() not in ours]
    props.write_text("\n".join(lines + ["%s=%s" % x for x in ours.items()]) + "\n")
    (d / "eula.txt").write_text("eula=true\n")
    reports = set((d / "crash-reports").glob("*")) if (d / "crash-reports").is_dir() else set()
    command = packs.write_launch(d, launch, min(4, packs.MAX_RAM))
    env = eng.java_env({}, launch["home"])
    env.update(JAVA_HOME=launch["home"], PATH=launch["home"] + "/bin:" + env.get("PATH", os.environ.get("PATH", "")))
    log, proc = d / ".essai.log", None
    read = lambda: log.read_text(errors="replace")
    try:
        with open(log, "wb") as out:
            proc = subprocess.Popen(["bash", "-c", "exec " + command], cwd=str(d), env=env, stdout=out,
                                    stderr=subprocess.STDOUT, stdin=subprocess.PIPE)
        job.procs = [proc]
        end, up = time.time() + 300, 0
        while proc.poll() is None and time.time() < end and not (up and time.time() - up > 8):
            if job.cancelled:
                raise eng.JobCancelled()
            if not up and "Done (" in read():
                up = time.time()
            time.sleep(0.5)
        fine = bool(up) and proc.poll() is None and "Encountered an unexpected exception" not in read()
        if fine:
            try:
                proc.communicate(b"stop\n", timeout=60)
            except (subprocess.TimeoutExpired, OSError):
                pass
        return fine, read()
    finally:
        if proc and proc.poll() is None:
            proc.kill()
            proc.wait()
        job.procs = []
        log.unlink(missing_ok=True)
        shutil.rmtree(d / ".essai-monde", ignore_errors=True)
        (d / "eula.txt").write_text("eula=false\n")
        if kept is None:
            props.unlink(missing_ok=True)
        else:
            props.write_bytes(kept)
        for f in set((d / "crash-reports").glob("*")) - reports if (d / "crash-reports").is_dir() else ():
            f.unlink()


def _culprits(text):
    """Identifiants des mods que le loader met en cause, du plus précis au plus vague."""
    for pattern in (r"provided by '([\w-]+)'", r"- Mod '[^']*' \(([\w-]+)\)", r"Mod ID: '([\w-]+)'.{0,40}Requested by: '([\w-]+)'",
                    r"from mod ([\w-]+)"):
        ids = [x if isinstance(x, str) else x[1] for x in re.findall(pattern, text)]
        if ids:
            return list(dict.fromkeys(ids))
    return []


OVERRIDES = "config/fabric_loader_dependencies.json"        # lu par Fabric au démarrage, serveur et joueurs
SKIP_MC = {"-depends": {"minecraft": ""}}


def _write_overrides(d, ids):
    """Dit à Fabric d'ignorer l'étiquette de version de Minecraft de ces mods."""
    f = d / OVERRIDES
    old = eng.read_json(f, {}) if f.is_file() else {}
    keep = {k: v for k, v in (old.get("overrides") or {}).items() if v != SKIP_MC}
    keep.update({i: SKIP_MC for i in ids})
    if keep:
        f.parent.mkdir(exist_ok=True)
        f.write_text(json.dumps({"version": 1, "overrides": keep}, indent=2))
    elif f.is_file():
        f.unlink()


def _broken_library(solver, text):
    """Mod dont une classe ou une fonction manque à un autre : c'est lui qu'il faut changer de version."""
    for m in re.finditer(r"NoSuch(?:Method|Field)Error: (?:'[^']*?([\w$]+(?:\.[\w$]+)+)\.[\w$<>]+(?:\([^']*)?'|)", text):
        if m[1]:
            p = solver.owner_of_class(m[1])
            if p:
                return p
    if "Encountered an unexpected exception" in text or "Exception in server tick loop" in text:
        for cls in re.findall(r"at knot//([\w.]+)", text.split("unexpected exception")[-1]):     # le premier mod de la pile
            cls = cls.rsplit(".", 1)[0]
            if not cls.startswith(("net.minecraft.", "net.fabricmc.", "com.mojang.")):
                p = solver.owner_of_class(cls)
                if p:
                    return p
    return None


def _install_mods(w, dest, launch, loader, mc, lv, skip, job):
    """Garde les mods cochés dans la version la plus récente qui les accorde tous. Renvoie (nombre, {nom: raison} des écartés, détails)."""
    src, mods = modman.mods_dir(w), dest / "mods"
    items = modman.list_mods(w)
    left = [m for m in items if m["file"] in skip]
    if left:
        job.add("Supprimés à ta demande : %s" % ", ".join(m["name"] for m in left))
    items = [m for m in items if m["file"] not in skip]
    cache = dest / ".mods-cache"
    builtin = {"minecraft": mc, "java": launch["java"], loader: lv, "fabricloader": lv, "fabric-loader": lv, "quilt_loader": lv}
    solver = modsolver.Solver(loader, mc, builtin, cache, job)
    report, by_pid, shown = {}, {}, set()
    job.phase_set("Choix des versions des mods")
    sources = modsolver.identify(src, items)
    for m in items:
        by_pid[m["file"]] = (sources[m["file"]] or [""])[0]
    try:
        modsolver.prefetch(solver, {by_pid[m["file"]]: sources[m["file"]] for m in items
                                    if m["enabled"] and by_pid[m["file"]]})
        for m in items:
            pid = by_pid[m["file"]]
            # éteint sur le serveur parce qu'il ne sert qu'à l'affichage : les joueurs en ont besoin quand même
            if pid and not m["enabled"] and str(m.get("modid") or "").lower() in packs.CLIENT_ONLY_IDS:
                if solver.add(pid, m["name"], sources=sources[m["file"]]):
                    solver.client_side.add(pid)
                    solver.optional.add(pid)
                    shown.add(m["file"])
            if m["enabled"] and pid:
                solver.add(pid, m["name"], sources=sources[m["file"]])
        solver.solve()
        for turn in range(20):
            shutil.rmtree(mods, ignore_errors=True)
            solver.install(mods)
            _write_overrides(dest, solver.forced())
            client = packs.disable_client_only(dest, job)
            job.phase_set("Essai à blanc du serveur", "contrôle de tous les mods ensemble")
            fine, text = dry_run(dest, launch, job)
            if fine:
                job.phase_set("Essai à blanc du serveur", "vrai démarrage sur un monde jetable")
                fine, text = real_run(dest, launch, job)
            if fine:
                job.add("Essai à blanc réussi : %d mods chargés ensemble" % len(list(mods.glob("*.jar"))))
                break
            broken = _broken_library(solver, text)
            bad = [broken] if broken else [p for p in map(solver.owner_of, _culprits(text)) if p]
            if not bad or turn == 19:
                raise eng.JobError("Les mods ne démarrent pas ensemble, le monde d'origine n'a pas changé.\n"
                                   + "\n".join(text.strip().splitlines()[-25:]))
            solver.retry(bad[0], "il empêche le serveur de démarrer")
            solver.solve()
        for m in items:
            pid = by_pid[m["file"]]
            if (m["enabled"] or m["file"] in shown) and pid in solver.mods:
                continue
            base = m["file"].removesuffix(".disabled")
            if not m["enabled"] and pid:
                newest = modsolver.candidates(sources[m["file"]], loader, mc)
                if newest:
                    name = modman._safe_name(modman._pick_file(newest[0])["filename"])
                    if not (mods / name).exists():
                        shutil.copy2(solver.jar(newest[0]), mods / (name + ".disabled"))
                    continue
            mods.mkdir(exist_ok=True)
            shutil.copy2(src / m["file"], mods / (base + ".disabled"))
            if m["enabled"]:
                report[m["name"]] = solver.dropped.get(pid) or (
                    "pas de version pour %s" % mc if pid else "inconnu de Modrinth et de CurseForge")
                job.add("%s : laissé désactivé, %s" % (m["name"], report[m["name"]]))
        taken = {p: m["versions"][m["at"]] for p, m in solver.mods.items()}
        forced = {solver.mods[p]["name"]: v["made_for"] for p, v in taken.items() if v.get("made_for")}
        side = [modman._safe_name(modman._pick_file(taken[p])["filename"]) for p in solver.client_side]
        for n, v in forced.items():
            job.add("%s : prévu pour %s, son code marche aussi en %s" % (n, v, mc))
        for x in solver.client_notes:
            job.add("Côté joueurs, à vérifier : " + x)
        return len(solver.mods), report, {"client_only": sorted(set(client + side)), "forced": forced,
                                          "client_notes": solver.client_notes}
    finally:
        shutil.rmtree(cache, ignore_errors=True)


def _clean_rules(d, loader, job):
    """Retire les règles de jeu des mods absents : une seule inconnue rend tout le fichier des règles illisible."""
    f = d / worldzip.level_name(d) / "data/minecraft/game_rules.dat"
    if not f.is_file():
        return
    ids = {"minecraft"}
    for jar in (d / "mods").glob("*.jar"):
        try:
            ids |= set(modsolver.read_jar(jar, loader)["ids"])
        except Exception:  # noqa: BLE001 : jar illisible, ses règles seraient retirées pour rien
            return
    tree = worlddown.nbt_read(f)
    rules = (tree.get("data") or (10, {}))[1]
    gone = [k for k in rules if ":" in k and k.split(":")[0] not in ids]
    if gone:
        for k in gone:
            del rules[k]
        worlddown.nbt_write(f, tree)
        job.add("Règles de jeu de mods absents retirées : %s" % ", ".join(gone))


def upgrade(wid, job, p):
    eng.require_eula()
    w = eng.world(wid)
    d = eng.wdir(w)
    if not d.exists():
        raise eng.JobError("Ce monde n'est pas chargé sur le serveur : charge d'abord une sauvegarde.")
    eng.refuse_incomplete(w)
    loader, mc = check_target(w, p.get("loader"), p.get("mc"))
    name = str(p.get("name") or "").strip()[:60] or "%s %s" % (w.get("name", wid), mc)
    nid = new_id(w, mc)
    job.phase_set("Contrôles")
    lv = modsolver.patient(packs.resolve_loader_version, loader, mc)       # échoue tout de suite si le loader n'existe pas encore
    java = str(packs.java_for(mc))
    down = goes_down(current(w)[1], mc)
    plan = space(w, down)
    if not plan["ok"]:
        raise eng.JobError("Espace insuffisant : %s libres, il en faut %s (réserve comprise). Archive un monde pour "
                           "libérer de la place." % (eng.human(plan["free"]), eng.human(plan["need"])))
    asleep = (guard.info()["asleep"] or {}).get("world") == wid
    eng.stop_world(w, job)
    archive = safety_copy(wid, job, "changement de version")

    packs.SERVERS_ROOT.mkdir(parents=True, exist_ok=True)
    tmp, final = packs.SERVERS_ROOT / (".installing-" + nid), packs.SERVERS_ROOT / nid
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    try:
        _copy_files(w, tmp, job)
        conv = {}
        if down and (tmp / "config").is_dir():       # réglages de mods trop récents : gardés de côté, jamais relus
            (tmp / "config").rename(tmp / "config-version-recente")
        launch = modsolver.patient(packs.install_loader, job, tmp, loader, mc, lv, java)
        launch.update(java=java, home=eng.ensure_java(java, job))
        done, off, extra = 0, {}, {}
        if loader != "vanilla":
            done, off, extra = _install_mods(w, tmp, launch, loader, mc, lv, set(p.get("skip") or []), job)
        if down:        # le plus long en dernier : un souci de mods se voit avant
            conv = worlddown.downgrade(tmp / worldzip.level_name(tmp), mc, job)
        _clean_rules(tmp, loader, job)
        try:
            ram = max(packs.MIN_RAM, min(packs.MAX_RAM, int(w.get("ram_gb") or packs.DEFAULT_RAM)))
        except (TypeError, ValueError):
            ram = packs.DEFAULT_RAM
        command = packs.write_launch(tmp, launch, ram)
        (tmp / "eula.txt").write_text("eula=true\n")
        (tmp / "mcadmin-pack.json").write_text(json.dumps({
            "name": name, "kind": "upgrade", "source": wid, "mc": mc, "loader": loader, "loader_version": lv,
            "installed_at": int(time.time()), "ram_gb": ram, "disabled": off,
            "from": "%s %s" % (packs.LOADER_LABEL.get(current(w)[0], ""), current(w)[1]), "mods_ok": done, "down": down, **extra, **conv}, indent=2, ensure_ascii=False))
        os.replace(tmp, final)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    entry = {"id": nid, "name": name, "loader": "%s %s%s" % (packs.LOADER_LABEL[loader], mc, " (%s)" % lv if lv else ""),
             "mod_loader": "" if loader == "vanilla" else loader, "mc_version": mc, "dir": str(final), "java": java, "launch": command, "port": eng.PUBLIC_PORT,
             "rcon_port": eng.RCON_PORT, "prefix": nid, "strip": 1, "exclude": w.get("exclude") or [], "ram_gb": ram}
    eng.save_worlds(eng.worlds() + [entry])
    eng.patch_properties(entry)
    now = int(time.time())
    _update(lambda db: db["local"].__setitem__(wid, {
        "since": now, "due": now + KEEP_DAYS * DAY, "successor": nid, "archive": archive}))
    guard.unsleep(wid)      # un joueur qui se connecte ne doit pas rouvrir l'ancien monde
    if asleep and not p.get("start_after"):
        guard.sleep(nid)
    job.add("« %s » créé en %s. L'ancien monde reste intact, effacé dans %d jours." % (name, entry["loader"], KEEP_DAYS))
    note = "%d mods accordés" % done
    if off:
        note += ", %d désactivés : %s" % (len(off), ", ".join(off))
    if down:
        n = len(conv["blocks"])
        note += ", sans les créatures" + (", %d types de blocs retirés" % n if n else "")
    job.result["note"] = note
    if p.get("start_after"):
        eng.start_world(nid, job)
    return nid


# --------------------------------------------------------------------------- #
# échéances
# --------------------------------------------------------------------------- #
def report(w):
    """Bilan du changement de version qui a créé ce monde, ou None."""
    r = eng.read_json(eng.wdir(w) / "mcadmin-pack.json", {})
    if r.get("save"):           # monde créé avec une save importée
        s = r["save"]
        return {"from": "save « %s » en %s" % (s.get("name"), s.get("mc")), "mc": r.get("mc"), "loader": r.get("loader"),
                "installed_at": r.get("installed_at"), "mods_ok": None, "disabled": {}, "client_only": r.get("disabled") or [],
                "down": s.get("way") == "down", "blocks": s.get("blocks"), "players": s.get("players")}
    if r.get("kind") != "upgrade":
        return None
    keys = ("from", "mc", "loader", "installed_at", "mods_ok", "disabled", "down", "blocks", "players", "forced", "client_only", "client_notes")
    out = {k: r.get(k) for k in keys}
    if out["down"] is None and r.get("source"):         # monde créé avant que le bilan existe
        try:
            out["down"] = goes_down(current(eng.world(r["source"]))[1], r.get("mc") or "")
        except (eng.JobError, ValueError):
            pass
    return out


def _level_time(w):
    d = eng.wdir(w)
    try:
        return (d / worldzip.level_name(d) / "level.dat").stat().st_mtime
    except OSError:
        return 0


def blocked(wid, item):
    """Raison de ne pas effacer l'ancien monde, ou ''."""
    w = eng.world(wid)
    if eng.find_java(eng.wdir(w)):
        return "il est en ligne"
    if _level_time(w) > item["since"]:
        return "il a été relancé depuis le changement de version"
    try:
        new = eng.world(item.get("successor"))
    except eng.JobError:
        return "le nouveau monde n'existe plus"
    if _level_time(new) <= item["since"] and not eng.list_backups(new):
        return "le nouveau monde n'a jamais été lancé"
    return ""


def expire(job, kind, key):
    """Efface un élément arrivé à échéance. Tout est relu ici : « Garder » a pu être cliqué entre-temps."""
    item = _db()[kind].get(key)
    if not item or item["due"] > time.time():
        job.add("Plus rien à effacer")
        return
    if kind == "archives":
        if not re.fullmatch(r"[\w.-]+\.tar\.zst", key):
            raise eng.JobError("Nom d'archive refusé : %s" % key)
        if eng.remote_size("%s/%s" % (eng.REMOTE, key)):
            eng.rclone(["deletefile", "%s/%s" % (eng.REMOTE, key)], timeout=300)
        _update(lambda d: d["archives"].pop(key, None))
        job.add("Copie de sécurité effacée : %s" % key)
        return
    if kind == "removed":
        _update(lambda d: d["removed"].pop(key, None))
        return
    try:
        w = eng.world(key)
    except eng.JobError:
        _update(lambda d: d["local"].pop(key, None))
        return
    why = blocked(key, item)
    if why:
        def postpone(d):
            if key in d["local"]:
                due = int(time.time()) + 7 * DAY
                d["local"][key].update(due=due, warned=False)
                if item.get("archive") in d["archives"]:
                    d["archives"][item["archive"]]["due"] = due
        _update(postpone)
        job.result["note"] = "gardé 7 jours de plus : %s" % why
        tq.notify("useful", "Minecraft : l'ancien monde %s n'est pas effacé, %s. Nouvel essai dans 7 jours." % (w["name"], why))
        return
    packs.remove_world(key, job, eng.wdir(w).exists())
    _update(lambda d: d["local"].pop(key, None))
    tq.notify("useful", "Minecraft : l'ancien monde %s a été effacé, %d jours après le changement de version."
              % (w["name"], KEEP_DAYS))


def tick(now=None):
    now = now or time.time()
    data = _db()
    waiting = {(t["params"].get("kind"), t["params"].get("key")) for t in tq._queue if t["action"] == "expire"}
    # le local d'abord : s'il est repoussé, sa copie l'est aussi avant d'être examinée
    for kind in ("local", "archives", "removed"):
        for key, item in data[kind].items():
            if kind == "archives" and any(x.get("archive") == key and x["due"] <= now for x in data["local"].values()):
                continue
            if item["due"] <= now and (kind, key) not in waiting:
                tq.add([tq.make("expire", "", "Effacement après %d jours : %s" % (KEEP_DAYS, key),
                                {"kind": kind, "key": key}, "automatique")])
    for wid, item in data["local"].items():
        if not item.get("warned") and 0 < item["due"] - now < WARN_DAYS * DAY:
            _update(lambda d, k=wid: d["local"].get(k, {}).update(warned=True))
            tq.notify("useful", "Minecraft : l'ancien monde %s sera effacé le %s. Pour le conserver : bouton « Garder ». %s"
                      % (wid, time.strftime("%d/%m", time.localtime(item["due"])), tq.SITE))


eng.HOOKS.update(reused=promote, timed=lambda: set(_db()["archives"]))


def start():
    def loop():
        while True:
            time.sleep(600)
            try:
                tick()
            except Exception as exc:  # noqa: BLE001
                print("échéances : %s" % exc, flush=True)
    threading.Thread(target=loop, name="lifecycle", daemon=True).start()
