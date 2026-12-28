# Le guide de Tikube

[Retour au README](../../README.md) · [This guide in English](../en/guide.md)

[Accès](#accès-depuis-un-autre-appareil) · [Rôles et connexion unique](#les-rôles) · [Sauvegardes](#sauvegardes) · [CurseForge](#curseforge) · [Développer](#développer)

## Accès depuis un autre appareil

**Par SSH, sans rien changer.** La page n'est ouverte que sur la machine elle-même. Depuis ton ordinateur, lance ceci, puis ouvre <http://localhost:8080> :

```sh
ssh -L 8080:localhost:8080 toi@adresse-de-la-machine
```

**Pour tout le reste**, copie les réglages (`cp .env.example .env`), change ce qu'il faut, puis relance `docker compose up -d`.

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

Crée une destination, par exemple `mon-nuage`, puis mets `PANEL_BACKUP_REMOTE=mon-nuage:minecraft` dans `.env` et relance `docker compose up -d`. Les archives déjà faites restent où elles sont. Donne à rclone un accès limité à ce seul dossier : voir [Sécurité](../../README.md#sécurité).

Les réglages et les comptes sont dans `/data/state`. Ils ne sont pas dans les archives des mondes.

## CurseForge

Modrinth marche sans rien faire. **CurseForge est désactivé au départ** : il s'active avec ta propre clé, gratuite. Aucune clé n'est fournie ici.

1. Ouvre [console.curseforge.com](https://console.curseforge.com/) et crée un compte.
2. Dans le menu, ouvre **API Keys** et copie la clé.
3. Dans l'interface : **Réglages**, **CurseForge**, colle la clé, **Enregistrer**. Elle est testée tout de suite.

Tu peux aussi la mettre dans `.env` (`CURSEFORGE_API_KEY`). Si elle contient des `$`, entoure-la d'apostrophes : `CURSEFORGE_API_KEY='ta-clé'`.

La clé reste sur ton serveur : elle n'est ni réaffichée dans la page, ni écrite dans les journaux. Les [conditions de CurseForge](https://support.curseforge.com/support/solutions/articles/9000207405-curse-forge-3rd-party-api-terms-and-conditions) interdisent de la partager. Quand un auteur refuse la distribution de son mod par d'autres outils, son choix est respecté et tu reçois le lien.

## Développer

Python 3.11 ou plus, sans aucune dépendance. Sans Docker, il faut aussi `tar`, `zstd` et `rclone`.

```sh
python3 app/app.py                               # données dans ./data
python3 -m unittest discover -s tests            # tests rapides
python3 tests/e2e.py --accept-eula               # essai complet avec un vrai serveur Minecraft
```
