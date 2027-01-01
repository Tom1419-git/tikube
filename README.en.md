<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/banniere-en-sombre.webp">
  <img alt="Tikube: your Minecraft worlds, at home, in one web page. A small red cube is awake, next to five sleeping cubes." src="docs/images/banniere-en-clair.webp">
</picture>

**[Lire en français](README.md)**

[Project page](https://mayoraz-net.ch/en/other-projects/tikube/) · [Live demo, made-up data](https://mayoraz-net.ch/demos/tikube/?lang=en)

[![Tests](https://github.com/Tom1419-git/tikube/actions/workflows/ci.yml/badge.svg)](https://github.com/Tom1419-git/tikube/actions/workflows/ci.yml)
[![MIT license](https://img.shields.io/badge/license-MIT-1f6650)](LICENSE)
[![Docker Compose](https://img.shields.io/badge/Docker-Compose-e8402f)](compose.yaml)

Tikube is a **self-hosted web panel for a Minecraft Java server**, run with Docker: it creates, runs and backs up your worlds on your own machine. You do everything from a web page, on a computer or a phone, and your friends can have their own account.

It is for you if you want a server for friends without memorizing commands or paying a game host. **The interface is in French only for now**; button names are translated below.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/tableau-sombre.webp">
  <img alt="The dashboard: the world Archipel is online with three players, above processor, memory and disk charts." src="docs/images/tableau-clair.webp">
</picture>

<sub>Worlds and players in the screenshots are made up.</sub>

**[Install with your AI](#with-your-ai)** · **[Install by hand](#by-hand)** · **[Full guide](docs/en/guide.md)**

## What it does

- **Creates a world in a few clicks.** Blank (Vanilla, Fabric, Forge, NeoForge, Quilt), or from a Modrinth or CurseForge modpack. The right Java version installs itself.
- **Sleeps when nobody plays.** The world stops when it is empty. A known player wakes it up by joining.
- **Backs up and restores.** Every day or every week, with checked archives and restore from the page.
- **Takes care of mods.** Search, updates, and a pack ready to send to your friends.
- **Shares the controls, not the keys.** Owner, administrator or member: everyone sees what concerns them.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/mondes-sombre.webp">
  <img alt="The worlds page: each world has its own small cube. The running one has open eyes, the others sleep." src="docs/images/mondes-clair.webp">
</picture>

Each world has its own small cube. Eyes open, it is running. Eyes closed, it is asleep.

## Install

You need a **64-bit Linux** machine (a mini PC or a rented server) with at least **6 GB of memory** and **15 GB of disk** free, plus [Docker with Compose](https://docs.docker.com/engine/install/) and `git`. A large modpack needs more like 12 to 16 GB of memory.

### With your AI

Copy this into an assistant that can run commands on your machine. With a plain chat, it will guide you and you run them yourself.

```text
Help me install Tikube, a web panel for Minecraft Java worlds, on my machine.
Repository: https://github.com/Tom1419-git/tikube

1. READ FIRST, without changing anything: README.en.md, docs/en/guide.md, compose.yaml and .env.example.
   Follow that documentation. If you cannot read it, say so and stop: do not make up commands.

2. ASK ME YOUR QUESTIONS ONE BY ONE, waiting for my answer each time:
   - the machine: system, free memory and disk, and whether you have access or I run the commands;
   - Docker and Compose: already installed? Are other services running on it?
   - the install folder, and ports 8080 (page) and 25565 (game): are they free?
   - access to the page: this machine only, my network, or the internet with a domain and an HTTPS proxy?
   - will friends play from outside?
   - sign-in: simple accounts, or an OpenID Connect SSO I already have?
   - backups: on this machine, or also elsewhere with rclone?
   Check what you can yourself, read-only.

3. SUMMARIZE YOUR PLAN: commands, files created, ports opened, how to undo it.
   Wait for my written approval before changing anything.

4. RULES
   - Do not touch my existing services. If a port is taken, suggest another one in .env.
   - Before changing a file that exists, make a copy and tell me where it is.
   - Do not open anything to the internet or change my firewall without asking me separately.
   - Never ask me for a password, a key or the setup code in this conversation,
     and do not print the contents of .env. Tell me where to enter them myself: in .env or in the page.
   - Do not accept the Minecraft EULA for me.
   - Never run "docker compose down -v": it deletes the worlds.

5. CHECK AT THE END: "docker compose ps" says healthy and the page answers.
   Explain how to read the setup code, create my account and my first world.
   The interface is in French: give me the button names in French with their meaning.
   Finish with: how to update, back up, stop and roll back.
```

### By hand

**1. Download and start.** The first time takes a few minutes.

```sh
git clone https://github.com/Tom1419-git/tikube.git
cd tikube
docker compose up -d --build
docker compose logs panel
```

At the end you should see the setup code (in French, "Code d'installation"):

```text
Première installation : ouvre http://localhost:8080
Code d'installation : XXXX-XXXX-XXXX
```

**2. Create your account.** Open <http://localhost:8080>, enter the code, choose a name and a password, then enter your Minecraft username. Read the [Minecraft EULA](https://aka.ms/MinecraftEULA) and accept it if you agree: without it, no world starts.

**3. Create your first world.** **Nouveau monde** (new world), **Monde vierge** (blank world), **Préparer** (prepare), **Créer** (create). When the page says "en ligne" (online), add the server `localhost` in Minecraft.

> [!TIP]
> Tikube is on another machine? The page is only open to that machine. Run `ssh -L 8080:localhost:8080 you@machine-address` from your computer, then open <http://localhost:8080>. In Minecraft, use the address of the machine.

## On your phone, your way

![Four phones: the dashboard and the worlds with the Tikube theme, then the Plains and Nether themes.](docs/images/telephones.webp)

Fifteen themes, thirteen of them with an animated scene. Everyone picks their own on their device.

![Nine of the fifteen themes: plains, cherry grove, jungle, ice, ocean, nether, cave, mushrooms and end.](docs/images/themes.webp)

## Day to day

| I want to | How |
|---|---|
| Change a setting | `cp .env.example .env`, edit the line, then `docker compose up -d` |
| Open the page to my network or the internet | [Access from another device](docs/en/guide.md#access-from-another-device) |
| Let my friends play | Open TCP port 25565 to the machine, then add them in **Joueurs** (players) |
| Send backups elsewhere | [Backups](docs/en/guide.md#backups), with rclone |
| Use CurseForge | [Your own free key](docs/en/guide.md#curseforge). Modrinth works out of the box |
| Sign in with my SSO | [Roles and single sign-on](docs/en/guide.md#roles) |

**Copy the backups to your disk.** By default they are on the same machine as the worlds: keep a copy elsewhere too.

```sh
docker compose cp panel:/data/backups ./my-backups
```

**Update, stop.**

```sh
git rev-parse --short HEAD                 # write this number down: it is your current version
git pull && docker compose up -d --build   # update
docker compose stop                        # stop (the world is saved first)
docker compose down                        # remove the container, keep the data
```

**Roll back.** Use the number you wrote down before the update. Worlds and accounts stay in place.

```sh
git checkout NUMBER && docker compose up -d --build
```

To get updates again later: `git checkout main`.

> [!WARNING]
> `docker compose down -v` **also deletes every world and local backup**, for good.

## Trouble?

| What you see | What to do |
|---|---|
| The page does not open | `docker compose ps`, then `docker compose logs panel` |
| "port is already allocated" | Change `PANEL_WEB_PORT` or `PANEL_GAME_PUBLIC_PORT` in `.env` |
| Forgotten password | `docker compose exec panel python /app/app.py account password your-name` |
| "Trop d'essais" (too many attempts) | Wait ten minutes, or restart the container |
| "You are not whitelisted" in the game | Add the player in **Joueurs** (players) |
| The world crashes at startup | Read **Console**. Often: not enough memory, or an incompatible mod |

## How does it compare?

- **[Minepanel](https://github.com/ketbome/minepanel)** does more: several servers at once, Java and Bedrock, several languages. It drives Docker to create its servers. Tikube does less, one world at a time, but fits in a single container with no access to Docker.
- **Crafty Controller** and **Pterodactyl** are established panels, the better choice if several servers must run at the same time.

<sub>Based on their public documentation, checked in January 2027.</sub>

## Security

- The container has no administrator rights and runs on a read-only system. It has **no access to Docker** or to your machine's files.
- The page is only open on the machine itself, unless you change the setting. The first setup needs the code shown in the logs.
- Passwords and sessions are stored hashed. The CurseForge key, rclone access, SSO secret and RCON password are never sent back to the browser nor written to the logs. Players' IP addresses are hidden in the page.

> [!IMPORTANT]
> **A mod is a program.** It runs in the same container as Tikube and can read all of `/data`: other worlds, rclone access, the CurseForge key, password hashes. It can also reach your network and delete backups. Only install well-known mods, limit rclone access to the backup folder, and only give the administrator role to people you trust.

To report a vulnerability: [SECURITY.md](SECURITY.md).

## What has been tested

- **Used every day.** Tikube is the shareable version of a panel used by a real group of friends, on a rented server: modpacks with more than 200 mods, worlds of 10 to 15 GB, archives up to 35 GB sent to Google Drive, players joining from the game, single sign-on, CurseForge mods with a personal key.
- **Rewritten for Tikube.** Single sign-on and the choice of backup storage. They were tested separately, with a real Keycloak and a real SFTP server.
- **Tested automatically,** with real Minecraft servers: creation, console, backup, restore, sleep and shutdown with Vanilla, Fabric, Forge, NeoForge and Quilt, a version change, a 64-bit ARM machine, and a public modpack with 250 mods.
- **Not tested yet:** the prompt above with each assistant, and other sign-in or storage providers.

Some public modpacks are incomplete or mislabeled for servers. If the world does not start, Tikube shows the cause, often with the name of the mod. In that case, prefer the author's "Server Pack".

**Limits:** one world runs at a time, Minecraft Java only, French interface only.

## License and notices

[MIT](LICENSE). Third-party fonts and tools are listed in [THIRD_PARTY.md](THIRD_PARTY.md).

**Tikube is an independent project. It is not official, not approved by Mojang or Microsoft, and not associated with them.** Minecraft is a trademark of Mojang Synergies AB. This repository contains no game file: the scenes are drawn by Tikube's own code, and each install downloads the server from Mojang.

NOT AN OFFICIAL MINECRAFT PRODUCT. NOT APPROVED BY OR ASSOCIATED WITH MOJANG OR MICROSOFT.
