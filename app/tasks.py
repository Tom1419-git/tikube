"""Traduit une tâche de la file en appel du moteur. Tout est revérifié ici, à l'exécution."""
import clientpack
import guard
import lifecycle
import mcengine as eng
import modpacks as packs
import worldzip


def latest_archive(w):
    items = eng.list_backups(w)
    if not items:
        raise eng.JobError("Aucune sauvegarde de %s." % w.get("name", w["id"]))
    return items[0]


def run(t, job):
    p = t.get("params") or {}
    act, wid = t["action"], t["world"]
    job.warn = int(p.get("warn") or 0)

    if act == "fetch":
        return packs.fetch_remote(job, p["source"])
    if act == "create":
        return packs.install(job, p["token"], p["opts"])
    if act == "expire":
        return lifecycle.expire(job, p["kind"], p["key"])

    w = eng.world(wid)
    if act == "start":
        return eng.start_world(wid, job)
    if act == "stop":
        if p.get("only_if_empty") and eng.player_count(w) != 0:
            job.add("Un joueur est revenu : arrêt automatique abandonné")
            job.result.update(skip_chain=True, note="abandonné, un joueur est revenu")
            return None
        eng.stop_world(w, job)
        if p.get("only_if_empty") or p.get("sleep"):
            guard.sleep(wid)
            job.add("En veille : un joueur connu peut le réveiller en se connectant")
        return None
    if act == "backup":
        name = eng.do_backup(wid, job, full=bool(p.get("full")))
        if p.get("keep"):
            for old in eng.prune_backups(wid, int(p["keep"]), int(p.get("keep_full") or 1)):
                job.add("Purge : %s" % old)
        return name
    if act == "restore":
        archive = p.get("archive") or latest_archive(w)["name"]
        return eng.restore_world(wid, job, archive, bool(p.get("make_backup", True)),
                                 bool(p.get("start_after", True)))
    if act == "verify":
        return eng.verify_backup(wid, job, p["archive"])
    if act == "copy":
        return lifecycle.copy(wid, job, p["new_id"], p["new_name"])
    if act == "clientpack":
        return clientpack.build(wid, p["format"], job, eng.ADDRESS)
    if act == "worldzip":
        return worldzip.build(wid, job)
    if act == "archive":
        return packs.archive_and_free(wid, job)
    if act == "remove":
        return lifecycle.remove(wid, job, bool(p.get("delete_files")))
    if act == "upgrade":
        return lifecycle.upgrade(wid, job, p)
    raise eng.JobError("action inconnue : %s" % act)
