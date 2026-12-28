# Tikube

**[Read this in English](README.en.md)**

Une page web pour créer, lancer, sauvegarder et partager tes mondes Minecraft Java, chez toi, avec Docker.

> **Projet indépendant. NOT AN OFFICIAL MINECRAFT PRODUCT. NOT APPROVED BY OR ASSOCIATED WITH MOJANG OR MICROSOFT.**

## Ce que ça fait

- Crée un monde vierge (Vanilla, Fabric, Forge, NeoForge, Quilt) ou installe un modpack Modrinth ou CurseForge.
- Télécharge tout seul la bonne version de Java et du serveur.
- Lance un monde à la fois. Il s'arrête quand il n'y a plus personne, et un joueur connu peut le réveiller en se connectant.
- Sauvegarde chaque semaine ou chaque jour, vérifie les archives, restaure en un clic.
- Gère les mods, leurs mises à jour, les joueurs autorisés, la console, et prépare le pack à envoyer aux amis.
- Donne à chacun son compte : propriétaire, administrateur ou membre.

## Avant de commencer

Il te faut :

- une machine Linux 64 bits (un mini PC ou un serveur loué), avec 6 Go de mémoire et 15 Go de disque libres au moins ;
- [Docker avec Compose](https://docs.docker.com/engine/install/) et `git`.

Un modpack lourd demande plutôt 12 à 16 Go de mémoire.

## Installer

```sh
git clone https://github.com/Tom1419-git/tikube.git
cd tikube
docker compose up -d --build
docker compose logs panel
```

La dernière commande affiche un **code d'installation**. Ouvre <http://localhost:8080> et :

1. recopie le code, choisis un nom et un mot de passe ;
2. indique ton pseudo Minecraft : tu seras autorisé sur chaque nouveau monde ;
3. lis la [licence de Minecraft (CLUF)](https://aka.ms/MinecraftEULA) et accepte-la si tu es d'accord. Personne ne le fait à ta place, et aucun monde ne démarre sans cet accord.

Ensuite : **Nouveau monde**, **Monde vierge**, **Préparer**, **Créer**. Dans Minecraft, ajoute le serveur `localhost`, ou l'adresse de la machine.

Le **Tutoriel** intégré à la page explique le reste.

### Tikube est sur une autre machine

La page n'est ouverte que sur la machine elle-même. Depuis ton ordinateur, passe par SSH, puis ouvre <http://localhost:8080> :

```sh
ssh -L 8080:localhost:8080 toi@adresse-de-la-machine
```

## Accès depuis un autre appareil

Copie les réglages (`cp .env.example .env`), change ce qu'il faut, puis relance `docker compose up -d`.

**Dans ton réseau, à la maison** : `PANEL_WEB_BIND=0.0.0.0`. La page est alors en HTTP : les mots de passe circulent en clair sur ce réseau. Docker ouvre ce port même si `ufw` le bloque.

**Depuis internet** : garde `127.0.0.1` et mets un proxy HTTPS devant. Exemple avec [Caddy](https://caddyserver.com/), installé sur la même machine :

```
mc.example.org {
    reverse_proxy 127.0.0.1:8080
}
```

```sh
# .env
PANEL_PUBLIC_URL=https://mc.example.org
PANEL_TRUSTED_PROXIES=172.16.0.0/12
PANEL_GAME_ADDRESS=mc.example.org
```

`PANEL_TRUSTED_PROXIES` sert à voir la vraie adresse des visiteurs. Ne la remplis que si la page n'est joignable que par le proxy.

**Pour que tes amis jouent** : ouvre le port TCP 25565 vers cette machine sur ta box ou ton pare-feu. Les joueurs non autorisés sont refusés par la liste blanche.

## Les rôles

| | Membre | Administrateur | Propriétaire |
|---|---|---|---|
| Voir, lancer, arrêter, sauvegarder, changer de monde | oui | oui | oui |
| Console | quelques commandes | toutes | toutes |
| Mondes, mods, joueurs, restauration, réglages | non | oui | oui |
| Comptes, licence de Minecraft | non | non | oui |

**Mot de passe oublié :**

```sh
docker compose exec panel python /app/app.py account password ton-nom
```

`account list`, `add`, `role` et `remove` existent aussi.

**Connexion unique (facultatif)** : Authentik, Keycloak, Authelia, Pocket ID ou un autre fournisseur OpenID Connect. Remplis la partie `PANEL_OIDC_` de `.env`, avec au moins un groupe, et déclare l'adresse de retour `https://ton-adresse/oidc/callback`.

## Sauvegardes

Par défaut, les archives vont dans `/data/backups`, **sur le même disque** que les mondes. Elles protègent d'une erreur, pas d'une panne du disque. Pour les récupérer :

```sh
docker compose cp panel:/data/backups ./mes-sauvegardes
```

Pour les envoyer ailleurs (Google Drive, S3, SFTP, NAS...), Tikube utilise [rclone](https://rclone.org/docs/) :

```sh
docker compose exec panel rclone config
```

Crée une destination, par exemple `mon-nuage`, puis mets `PANEL_BACKUP_REMOTE=mon-nuage:minecraft` dans `.env` et relance `docker compose up -d`. Les archives déjà faites restent où elles sont. Donne à rclone un accès limité à ce seul dossier : voir « Sécurité ».

Les réglages et les comptes sont dans `/data/state`. Ils ne sont pas dans les archives des mondes.

## CurseForge

Modrinth marche sans rien faire. **CurseForge est désactivé au départ** : il s'active avec ta propre clé, gratuite. Aucune clé n'est fournie ici.

1. Ouvre [console.curseforge.com](https://console.curseforge.com/) et crée un compte.
2. Dans le menu, ouvre **API Keys** et copie la clé.
3. Dans l'interface : **Réglages**, **CurseForge**, colle la clé, **Enregistrer**. Elle est testée tout de suite.

Tu peux aussi la mettre dans `.env` (`CURSEFORGE_API_KEY`). Si elle contient des `$`, entoure-la d'apostrophes : `CURSEFORGE_API_KEY='ta-clé'`.

La clé reste sur ton serveur : elle n'est ni réaffichée dans la page, ni écrite dans les journaux. Les [conditions de CurseForge](https://support.curseforge.com/support/solutions/articles/9000207405-curse-forge-3rd-party-api-terms-and-conditions) interdisent de la partager. Quand un auteur refuse la distribution de son mod par d'autres outils, son choix est respecté et tu reçois le lien.

## Mettre à jour, arrêter, désinstaller

```sh
git pull && docker compose up -d --build   # mettre à jour
docker compose stop                        # arrêter (le monde est enregistré avant)
docker compose down                        # retirer le conteneur, garder les données
```

`docker compose down -v` efface **aussi tous les mondes et les sauvegardes locales**, sans retour possible.

## Sécurité

Ce qui est fait :

- le conteneur tourne sans être administrateur, sans aucun droit spécial, sur un système en lecture seule. Il n'a **pas accès à Docker** ni aux fichiers de ta machine ;
- la première installation demande le code des journaux ; les mots de passe et les sessions sont stockés sous forme d'empreintes ; les essais ratés sont freinés ;
- la clé CurseForge, les identifiants rclone, le secret SSO et le mot de passe RCON ne sont jamais renvoyés au navigateur ni écrits dans les journaux ; les adresses IP des joueurs sont masquées dans la page ;
- le jeu, Java et les mods sont téléchargés chez leurs éditeurs et vérifiés quand une empreinte existe.

Ce qui reste, et qu'il faut savoir :

- **Un mod est un programme.** Il tourne dans le même conteneur que Tikube et peut lire tout `/data` : les autres mondes, l'accès rclone, la clé CurseForge, les empreintes des mots de passe. Il peut aussi joindre ton réseau. N'installe que des mods connus, et ne donne le rôle administrateur qu'à des gens de confiance.
- Les comptes rclone doivent donc être limités au dossier des sauvegardes. Un mod malveillant pourrait effacer ces sauvegardes : pour des mondes précieux, garde une copie ailleurs.
- Une faille de Docker ou du noyau Linux reste possible. Tiens la machine à jour.

Pour signaler une faille : [SECURITY.md](SECURITY.md).

## Limites

- Un seul monde tourne à la fois.
- Interface en français seulement.
- Minecraft Java seulement. La conversion d'un monde vers une version plus ancienne utilise [Chunker](https://github.com/HiveGamesOSS/Chunker), téléchargé au besoin.

## Un problème ?

| Ce que tu vois | Quoi faire |
|---|---|
| La page ne s'ouvre pas | `docker compose ps`, puis `docker compose logs panel` |
| « port is already allocated » | Change `PANEL_WEB_PORT` ou `PANEL_GAME_PUBLIC_PORT` dans `.env` |
| « Trop d'essais » | Attends dix minutes, ou relance le conteneur |
| « You are not whitelisted » dans le jeu | Ajoute le joueur dans **Joueurs** |
| Le monde plante au démarrage | Lis **Console**. Souvent : pas assez de mémoire, ou un mod incompatible |

## Développer

Python 3.11 ou plus, sans aucune dépendance. Sans Docker, il faut aussi `tar`, `zstd` et `rclone`.

```sh
python3 app/app.py                               # données dans ./data
python3 -m unittest discover -s tests            # tests rapides
python3 tests/e2e.py --accept-eula               # essai complet avec un vrai serveur Minecraft
```

## Licence

[MIT](LICENSE) pour ce dépôt. Il ne contient aucun fichier de Minecraft : chaque installation les télécharge chez Mojang. Le reste est détaillé dans [THIRD_PARTY.md](THIRD_PARTY.md).
