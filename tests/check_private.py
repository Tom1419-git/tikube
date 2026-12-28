#!/usr/bin/env python3
"""Contrôle avant publication : rien de personnel dans les fichiers ni dans l'historique.

Règles générales seulement. Une liste des vrais noms à chercher les publierait. Un résultat n'affiche que le fichier et la
règle, jamais la valeur trouvée, car le journal de la CI est public.
"""
import ipaddress
import re
import subprocess
import sys

DOC = [ipaddress.ip_network(x) for x in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "127.0.0.0/8", "0.0.0.0/32", "172.16.0.0/12")]
EMAIL = re.compile(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)*\.[a-z]{2,})", re.I)
IP = re.compile(r"(?<![\w.-])\d{1,3}(?:\.\d{1,3}){3}(?![\w-]|\.\w)")
HOME = re.compile(r"/(?:home|Users)/(?!runner\b|toi\b|you\b)[A-Za-z][\w.-]+")
META = (b"Exif", b"GPS", b"photoshop", b"xmpmeta", b"tEXt", b"iTXt", b"zTXt", b"eXIf")


def git(*args):
    return subprocess.run(("git",) + args, capture_output=True, check=True).stdout


def check(name, raw):
    if name.endswith((".png", ".jpg", ".jpeg", ".webp", ".ico")):
        return ["métadonnées dans l'image"] if any(m in raw for m in META) else []
    if b"\0" in raw[:4096]:
        return []
    text, bad = raw.decode("utf-8", "replace"), []
    if any(not (d.endswith("example.org") or d.endswith("noreply.github.com")) for d in EMAIL.findall(text)):
        bad.append("adresse e-mail")
    for x in set(IP.findall(text)) - {"3.1.3.7"}:       # numéro d'un paragraphe de la norme OpenID, cité dans oidc.py
        try:
            if not any(ipaddress.ip_address(x) in net for net in DOC):
                bad.append("adresse IP")
        except ValueError:
            pass
    if HOME.search(text):
        bad.append("chemin personnel")
    return sorted(set(bad))


def main():
    problems, seen = [], set()
    for line in git("log", "--all", "--format=%h%x09%ae%x09%ce").decode().splitlines():
        commit, *mails = line.split("\t")
        if any(not m.endswith("noreply.github.com") for m in mails):
            problems.append("commit %s : adresse d'auteur personnelle" % commit)
    if EMAIL.search(re.sub(r"\S+@users\.noreply\.github\.com", "", git("log", "--all", "--format=%B").decode())):
        problems.append("message de commit : adresse e-mail")
    for line in git("rev-list", "--all", "--objects").decode().splitlines():     # tout l'historique, pas seulement le présent
        sha, _, name = line.partition(" ")
        if name and sha not in seen:
            seen.add(sha)
            if git("cat-file", "-t", sha).strip() == b"blob":
                problems += ["%s (%s) : %s" % (name, sha[:7], p) for p in check(name, git("cat-file", "blob", sha))]
    print("\n".join(problems) or "Rien de personnel trouvé dans %d objets." % len(seen))
    return bool(problems)


if __name__ == "__main__":
    sys.exit(main())
