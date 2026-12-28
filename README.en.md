# Tikube

**[Lire en français](README.md)**

A web page to create, run, back up and share your Minecraft Java worlds, at home, with Docker.

The interface itself is in French only for now.

> **Independent project. NOT AN OFFICIAL MINECRAFT PRODUCT. NOT APPROVED BY OR ASSOCIATED WITH MOJANG OR MICROSOFT.**

## What it does

- Creates a blank world (Vanilla, Fabric, Forge, NeoForge, Quilt) or installs a Modrinth or CurseForge modpack.
- Downloads the right Java and server versions by itself.
- Runs one world at a time. It stops when nobody is left, and a known player can wake it up by connecting.
- Backs up every week or every day, checks the archives, restores in one click.
- Manages mods and their updates, allowed players and the console, and builds the pack to send to your friends.
- Gives each person an account: owner, administrator or member.

## Before you start

You need:

- a 64-bit Linux machine (a mini PC or a rented server) with at least 6 GB of free memory and 15 GB of free disk;
- [Docker with Compose](https://docs.docker.com/engine/install/) and `git`.

A heavy modpack needs more like 12 to 16 GB of memory.

## Install

```sh
git clone https://github.com/Tom1419-git/tikube.git
cd tikube
docker compose up -d --build
docker compose logs panel
```

The last command shows a **setup code** ("Code d'installation"). Open <http://localhost:8080> and:

1. enter the code, then choose a name and a password;
2. enter your Minecraft username: you will be allowed on every new world;
3. read the [Minecraft EULA](https://aka.ms/MinecraftEULA) and accept it if you agree. Nobody does it for you, and no world starts without it.

Then: **Nouveau monde** (new world), **Monde vierge** (blank world), **Préparer**, **Créer**. In Minecraft, add the server `localhost`, or the address of the machine.

### Tikube runs on another machine

The page is only open on the machine itself. From your computer, go through SSH, then open <http://localhost:8080>:

```sh
ssh -L 8080:localhost:8080 you@machine-address
```

## Access from another device

Copy the settings (`cp .env.example .env`), change what you need, then run `docker compose up -d` again.

**On your home network**: `PANEL_WEB_BIND=0.0.0.0`. The page then uses plain HTTP: passwords travel unencrypted on that network. Docker opens this port even if `ufw` blocks it.

**From the internet**: keep `127.0.0.1` and put an HTTPS proxy in front. Example with [Caddy](https://caddyserver.com/) on the same machine:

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

`PANEL_TRUSTED_PROXIES` is used to see the real address of visitors. Only set it if the page can only be reached through the proxy.

**So your friends can play**: open TCP port 25565 to this machine on your router or firewall. Players who are not allowed are refused by the whitelist.

## Roles

| | Member | Administrator | Owner |
|---|---|---|---|
| View, start, stop, back up, switch worlds | yes | yes | yes |
| Console | a few commands | all | all |
| Worlds, mods, players, restore, settings | no | yes | yes |
| Accounts, Minecraft EULA | no | no | yes |

**Forgotten password:**

```sh
docker compose exec panel python /app/app.py account password your-name
```

`account list`, `add`, `role` and `remove` also exist.

**Single sign-on (optional)**: Authentik, Keycloak, Authelia, Pocket ID or any OpenID Connect provider. Fill in the `PANEL_OIDC_` part of `.env`, with at least one group, and register the redirect address `https://your-address/oidc/callback`.

## Backups

By default archives go to `/data/backups`, **on the same disk** as the worlds. They protect you from a mistake, not from a disk failure. To copy them out:

```sh
docker compose cp panel:/data/backups ./my-backups
```

To send them elsewhere (Google Drive, S3, SFTP, NAS...), Tikube uses [rclone](https://rclone.org/docs/):

```sh
docker compose exec panel rclone config
```

Create a remote, for example `my-cloud`, then set `PANEL_BACKUP_REMOTE=my-cloud:minecraft` in `.env` and run `docker compose up -d` again. Existing archives stay where they are. Limit what rclone can access to that one folder: see "Security".

Settings and accounts are in `/data/state`. They are not part of the world archives.

## CurseForge

Modrinth works out of the box. **CurseForge is off by default**: it turns on with your own free key. No key is provided here.

1. Open [console.curseforge.com](https://console.curseforge.com/) and create an account.
2. In the menu, open **API Keys** and copy the key.
3. In the interface: **Réglages**, **CurseForge**, paste the key, **Enregistrer**. It is tested right away.

You can also set it in `.env` (`CURSEFORGE_API_KEY`). If it contains `$` signs, put it in single quotes: `CURSEFORGE_API_KEY='your-key'`.

The key stays on your server: it is never shown again in the page nor written to the logs. The [CurseForge terms](https://support.curseforge.com/support/solutions/articles/9000207405-curse-forge-3rd-party-api-terms-and-conditions) forbid sharing it. When an author does not allow other tools to distribute a mod, that choice is respected and you get the link.

## Update, stop, uninstall

```sh
git pull && docker compose up -d --build   # update
docker compose stop                        # stop (the world is saved first)
docker compose down                        # remove the container, keep the data
```

`docker compose down -v` **also deletes every world and local backup**, for good.

## Security

What is done:

- the container is not root, has no special rights and runs on a read-only system. It has **no access to Docker** or to your machine's files;
- the first setup needs the code from the logs; passwords and sessions are stored hashed; failed logins are slowed down;
- the CurseForge key, rclone credentials, SSO secret and RCON password are never sent back to the browser nor written to the logs; players' IP addresses are hidden in the page;
- the game, Java and mods are downloaded from their publishers and checked when a hash exists.

What remains, and you should know:

- **A mod is a program.** It runs in the same container as Tikube and can read all of `/data`: other worlds, rclone access, the CurseForge key, password hashes. It can also reach your network. Only install well-known mods, and only give the administrator role to people you trust.
- So limit rclone accounts to the backup folder. A malicious mod could delete those backups: for precious worlds, keep a copy elsewhere.
- A flaw in Docker or the Linux kernel is always possible. Keep the machine up to date.

To report a vulnerability: [SECURITY.md](SECURITY.md).

## Limits

- One world runs at a time.
- French interface only.
- Minecraft Java only. Converting a world to an older version uses [Chunker](https://github.com/HiveGamesOSS/Chunker), downloaded when needed.

## Trouble?

| What you see | What to do |
|---|---|
| The page does not open | `docker compose ps`, then `docker compose logs panel` |
| "port is already allocated" | Change `PANEL_WEB_PORT` or `PANEL_GAME_PUBLIC_PORT` in `.env` |
| "Trop d'essais" (too many attempts) | Wait ten minutes, or restart the container |
| "You are not whitelisted" in the game | Add the player in **Joueurs** |
| The world crashes at startup | Read **Console**. Often: not enough memory, or an incompatible mod |

## Development

Python 3.11 or later, no dependencies. Without Docker you also need `tar`, `zstd` and `rclone`.

```sh
python3 app/app.py                               # data in ./data
python3 -m unittest discover -s tests            # quick tests
python3 tests/e2e.py --accept-eula               # full test with a real Minecraft server
```

## License

[MIT](LICENSE) for this repository. It contains no Minecraft file: each install downloads them from Mojang. Details in [THIRD_PARTY.md](THIRD_PARTY.md).
