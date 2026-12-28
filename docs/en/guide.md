# Tikube guide

[Back to the README](../../README.en.md) · [Ce guide en français](../fr/guide.md)

[Access](#access-from-another-device) · [Roles and single sign-on](#roles) · [Backups](#backups) · [CurseForge](#curseforge) · [Development](#development)

## Access from another device

**Over SSH, without changing anything.** The page is only open on the machine itself. From your computer, run this, then open <http://localhost:8080>:

```sh
ssh -L 8080:localhost:8080 you@machine-address
```

**For everything below**, copy the settings (`cp .env.example .env`), change what you need, then run `docker compose up -d` again.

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

Create a remote, for example `my-cloud`, then set `PANEL_BACKUP_REMOTE=my-cloud:minecraft` in `.env` and run `docker compose up -d` again. Existing archives stay where they are. Limit what rclone can access to that one folder: see [Security](../../README.en.md#security).

Settings and accounts are in `/data/state`. They are not part of the world archives.

## CurseForge

Modrinth works out of the box. **CurseForge is off by default**: it turns on with your own free key. No key is provided here.

1. Open [console.curseforge.com](https://console.curseforge.com/) and create an account.
2. In the menu, open **API Keys** and copy the key.
3. In the interface: **Réglages**, **CurseForge**, paste the key, **Enregistrer**. It is tested right away.

You can also set it in `.env` (`CURSEFORGE_API_KEY`). If it contains `$` signs, put it in single quotes: `CURSEFORGE_API_KEY='your-key'`.

The key stays on your server: it is never shown again in the page nor written to the logs. The [CurseForge terms](https://support.curseforge.com/support/solutions/articles/9000207405-curse-forge-3rd-party-api-terms-and-conditions) forbid sharing it. When an author does not allow other tools to distribute a mod, that choice is respected and you get the link.

## Development

Python 3.11 or later, no dependencies. Without Docker you also need `tar`, `zstd` and `rclone`.

```sh
python3 app/app.py                               # data in ./data
python3 -m unittest discover -s tests            # quick tests
python3 tests/e2e.py --accept-eula               # full test with a real Minecraft server
```
