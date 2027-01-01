<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/banniere-fr-sombre.webp">
  <img alt="Tikube : tes mondes Minecraft, chez toi, dans une page web. Un petit cube rouge éveillé, à côté de cinq cubes endormis." src="docs/images/banniere-fr-clair.webp">
</picture>

**[Read this in English](README.en.md)**

[Page du projet](https://mayoraz-net.ch/autres-projets/tikube/) · [Démo en ligne, données inventées](https://mayoraz-net.ch/demos/tikube/)

[![Tests](https://github.com/Tom1419-git/tikube/actions/workflows/ci.yml/badge.svg)](https://github.com/Tom1419-git/tikube/actions/workflows/ci.yml)
[![Licence MIT](https://img.shields.io/badge/licence-MIT-1f6650)](LICENSE)
[![Docker Compose](https://img.shields.io/badge/Docker-Compose-e8402f)](compose.yaml)

Tikube est un **panneau web en français pour héberger un serveur Minecraft Java chez soi**, avec Docker : il crée, lance et sauvegarde tes mondes sur ta propre machine. Tu fais tout depuis une page web, sur ordinateur ou téléphone, et tes amis peuvent avoir leur propre compte.

C'est pour toi si tu veux un serveur entre amis sans retenir de commandes ni payer un hébergeur de jeux.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/tableau-sombre.webp">
  <img alt="Le tableau de bord : le monde Archipel est en ligne avec trois joueurs, au-dessus des courbes de processeur, de mémoire et de disque." src="docs/images/tableau-clair.webp">
</picture>

<sub>Mondes et joueurs inventés pour les captures.</sub>

**[Installer avec ton IA](#avec-ton-ia)** · **[Installer à la main](#à-la-main)** · **[Le guide complet](docs/fr/guide.md)**

## Ce que ça fait

- **Crée un monde en quelques clics.** Vierge (Vanilla, Fabric, Forge, NeoForge, Quilt), ou depuis un modpack Modrinth ou CurseForge. La bonne version de Java s'installe toute seule.
- **Dort quand personne ne joue.** Le monde s'arrête quand il est vide. Un joueur connu le réveille en se connectant.
- **Sauvegarde et remet en place.** Chaque jour ou chaque semaine, avec vérification des archives et restauration depuis la page.
- **S'occupe des mods.** Recherche, mises à jour, et le pack prêt à envoyer à tes amis.
- **Partage les commandes, pas les clés.** Propriétaire, administrateur ou membre : chacun voit ce qui le concerne.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/mondes-sombre.webp">
  <img alt="La page Mondes : chaque monde a son petit cube. Celui qui tourne a les yeux ouverts, les autres dorment." src="docs/images/mondes-clair.webp">
</picture>

Chaque monde a son petit cube. Yeux ouverts, il tourne. Yeux fermés, il dort.

## Installer

Il te faut une machine **Linux 64 bits** (un mini PC ou un serveur loué), avec au moins **6 Go de mémoire** et **15 Go de disque** libres, plus [Docker avec Compose](https://docs.docker.com/engine/install/) et `git`. Un gros modpack demande plutôt 12 à 16 Go de mémoire.

### Avec ton IA

Copie ce texte dans un assistant capable de lancer des commandes sur ta machine. Avec un simple chat, il te guidera et tu les lanceras toi-même.

```text
Aide-moi à installer Tikube, un panneau web pour mondes Minecraft Java, sur ma machine.
Dépôt : https://github.com/Tom1419-git/tikube

1. LIS D'ABORD, sans rien modifier : README.md, docs/fr/guide.md, compose.yaml et .env.example.
   Suis cette documentation. Si tu ne peux pas la lire, dis-le et arrête-toi : n'invente pas de commande.

2. POSE-MOI TES QUESTIONS UNE PAR UNE, en attendant ma réponse à chaque fois :
   - la machine : système, mémoire et disque libres, et si tu y as accès ou si je lance les commandes ;
   - Docker et Compose : déjà installés ? D'autres services tournent-ils dessus ?
   - le dossier d'installation, et les ports 8080 (page) et 25565 (jeu) : sont-ils libres ?
   - l'accès à la page : cette machine seulement, mon réseau, ou Internet avec un domaine et un proxy HTTPS ?
   - des amis joueront-ils depuis l'extérieur ?
   - la connexion : comptes simples, ou SSO OpenID Connect que j'ai déjà ?
   - les sauvegardes : sur cette machine, ou aussi ailleurs avec rclone ?
   Vérifie toi-même, en lecture seule, ce que tu peux.

3. RÉSUME TON PLAN : commandes, fichiers créés, ports ouverts, retour en arrière.
   Attends mon accord écrit avant toute modification.

4. RÈGLES
   - Ne touche pas à mes services existants. Si un port est pris, propose-en un autre dans .env.
   - Avant de changer un fichier qui existe, fais-en une copie et dis-moi où elle est.
   - N'ouvre rien sur Internet et ne change pas mon pare-feu sans me le demander à part.
   - Ne me demande jamais un mot de passe, une clé ou le code d'installation dans cette conversation,
     et n'affiche pas le contenu de .env. Dis-moi où les saisir moi-même : dans .env ou dans la page.
   - N'accepte pas la licence de Minecraft à ma place.
   - Ne lance jamais « docker compose down -v » : cette commande efface les mondes.

5. VÉRIFIE À LA FIN : « docker compose ps » indique healthy et la page répond.
   Explique-moi comment lire le code d'installation, créer mon compte et mon premier monde.
   Termine par : comment mettre à jour, sauvegarder, arrêter et revenir en arrière.
```

### À la main

**1. Télécharge et démarre.** La première fois, compte quelques minutes.

```sh
git clone https://github.com/Tom1419-git/tikube.git
cd tikube
docker compose up -d --build
docker compose logs panel
```

Tu dois voir, à la fin :

```text
Première installation : ouvre http://localhost:8080
Code d'installation : XXXX-XXXX-XXXX
```

**2. Crée ton compte.** Ouvre <http://localhost:8080>, recopie le code, choisis un nom et un mot de passe, puis indique ton pseudo Minecraft. Lis la [licence de Minecraft](https://aka.ms/MinecraftEULA) et accepte-la si tu es d'accord : sans elle, aucun monde ne démarre.

**3. Crée ton premier monde.** **Nouveau monde**, **Monde vierge**, **Préparer**, **Créer**. Quand la page affiche « en ligne », ajoute le serveur `localhost` dans Minecraft.

> [!TIP]
> Tikube est sur une autre machine ? La page n'y est ouverte que pour elle-même. Lance `ssh -L 8080:localhost:8080 toi@adresse-de-la-machine` depuis ton ordinateur, puis ouvre <http://localhost:8080>. Dans Minecraft, utilise l'adresse de la machine.

## Sur ton téléphone, à ton goût

![Quatre téléphones : le tableau de bord et les mondes avec le thème Tikube, puis les thèmes Plaines et Nether.](docs/images/telephones.webp)

Quinze thèmes, dont treize avec un décor animé. Chacun choisit le sien sur son appareil.

![Neuf des quinze thèmes : Plaines, Cerisaie, Jungle, Banquise, Océan, Nether, Caverne, Champignons et End.](docs/images/themes.webp)

## Tous les jours

| Je veux | Comment |
|---|---|
| Changer un réglage | `cp .env.example .env`, modifie la ligne, puis `docker compose up -d` |
| Ouvrir la page à mon réseau ou sur Internet | [Accès depuis un autre appareil](docs/fr/guide.md#accès-depuis-un-autre-appareil) |
| Faire jouer mes amis | Ouvre le port TCP 25565 vers la machine, puis ajoute-les dans **Joueurs** |
| Envoyer les sauvegardes ailleurs | [Sauvegardes](docs/fr/guide.md#sauvegardes), avec rclone |
| Utiliser CurseForge | [Ta propre clé, gratuite](docs/fr/guide.md#curseforge). Modrinth marche sans rien |
| Me connecter avec mon SSO | [Rôles et connexion unique](docs/fr/guide.md#les-rôles) |

**Copier les sauvegardes sur ton disque.** Par défaut elles sont sur la même machine que les mondes : garde aussi une copie ailleurs.

```sh
docker compose cp panel:/data/backups ./mes-sauvegardes
```

**Mettre à jour, arrêter.**

```sh
git rev-parse --short HEAD                 # note ce numéro : c'est ta version actuelle
git pull && docker compose up -d --build   # mettre à jour
docker compose stop                        # arrêter (le monde est enregistré avant)
docker compose down                        # retirer le conteneur, garder les données
```

**Revenir en arrière.** Remets le numéro noté avant la mise à jour. Les mondes et les comptes restent en place.

```sh
git checkout NUMERO && docker compose up -d --build
```

Pour reprendre ensuite les mises à jour : `git checkout main`.

> [!WARNING]
> `docker compose down -v` efface **aussi tous les mondes et les sauvegardes locales**, sans retour possible.

## Un problème ?

| Ce que tu vois | Quoi faire |
|---|---|
| La page ne s'ouvre pas | `docker compose ps`, puis `docker compose logs panel` |
| « port is already allocated » | Change `PANEL_WEB_PORT` ou `PANEL_GAME_PUBLIC_PORT` dans `.env` |
| Mot de passe oublié | `docker compose exec panel python /app/app.py account password ton-nom` |
| « Trop d'essais » | Attends dix minutes, ou relance le conteneur |
| « You are not whitelisted » dans le jeu | Ajoute le joueur dans **Joueurs** |
| Le monde plante au démarrage | Lis **Console**. Souvent : pas assez de mémoire, ou un mod incompatible |

## Et par rapport à d'autres ?

- **[Minepanel](https://github.com/ketbome/minepanel)** est plus complet : plusieurs serveurs à la fois, Java et Bedrock, plusieurs langues. Il pilote Docker pour créer ses serveurs. Tikube fait moins, un seul monde à la fois, mais tient dans un conteneur qui n'a pas accès à Docker.
- **Crafty Controller** et **Pterodactyl** sont des panneaux établis, à préférer si plusieurs serveurs doivent tourner en même temps.

<sub>D'après leur documentation publique, relue en janvier 2027.</sub>

## Sécurité

- Le conteneur tourne sans droits d'administrateur, sur un système en lecture seule. Il n'a **pas accès à Docker** ni aux fichiers de ta machine.
- La page n'est ouverte que sur la machine elle-même, sauf si tu changes le réglage. La première installation demande le code affiché dans les journaux.
- Mots de passe et sessions sont stockés sous forme d'empreintes. Clé CurseForge, accès rclone, secret SSO et mot de passe RCON ne sont ni renvoyés au navigateur, ni écrits dans les journaux. Les adresses IP des joueurs sont masquées dans la page.

> [!IMPORTANT]
> **Un mod est un programme.** Il tourne dans le même conteneur que Tikube et peut lire tout `/data` : les autres mondes, l'accès rclone, la clé CurseForge, les empreintes des mots de passe. Il peut aussi joindre ton réseau et effacer des sauvegardes. N'installe que des mods connus, limite l'accès rclone au dossier des sauvegardes, et ne donne le rôle administrateur qu'à des gens de confiance.

Pour signaler une faille : [SECURITY.md](SECURITY.md).

## Ce qui est essayé

- **Utilisé au quotidien.** Tikube est la version à partager d'un panneau qui sert à un vrai groupe d'amis, sur un serveur loué : modpacks de plus de 200 mods, mondes de 10 à 15 Go, archives jusqu'à 35 Go envoyées vers Google Drive, joueurs connectés depuis le jeu, connexion unique, mods CurseForge avec une clé personnelle.
- **Réécrit pour Tikube.** La connexion unique et le choix du stockage des sauvegardes. Ils ont été essayés à part, avec un vrai Keycloak et un vrai serveur SFTP.
- **Essayé automatiquement,** avec de vrais serveurs Minecraft : création, console, sauvegarde, restauration, veille et arrêt avec Vanilla, Fabric, Forge, NeoForge et Quilt, un changement de version, une machine ARM 64 bits, et un modpack public de 250 mods.
- **Pas encore essayé :** le prompt ci-dessus avec chaque assistant, et les autres fournisseurs de connexion ou de stockage.

Certains modpacks publics sont incomplets ou mal étiquetés pour un serveur. Si le monde ne démarre pas, Tikube affiche la cause, souvent avec le nom du mod. Préfère alors le « Server Pack » de l'auteur.

**Les limites :** un seul monde tourne à la fois, Minecraft Java seulement, interface en français seulement.

## Licence et mentions

[MIT](LICENSE). Les polices et outils tiers sont listés dans [THIRD_PARTY.md](THIRD_PARTY.md).

**Tikube est un projet indépendant. Il n'est ni officiel, ni approuvé par Mojang ou Microsoft, ni lié à eux.** Minecraft est une marque de Mojang Synergies AB. Ce dépôt ne contient aucun fichier du jeu : les décors sont dessinés par le code de Tikube, et chaque installation télécharge le serveur chez Mojang.

NOT AN OFFICIAL MINECRAFT PRODUCT. NOT APPROVED BY OR ASSOCIATED WITH MOJANG OR MICROSOFT.
