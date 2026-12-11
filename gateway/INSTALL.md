# Installing ubique-gateway on the hub host

The gateway puts the hub on the internet: whoever passes it gets a shell as you on every online
machine. Installing it is a system change: read the security section of the top-level `README.md` first.
Everything below runs on the hub host (the machine that runs `ubique-hub`), from the root of the checkout.
The examples use `ubique.example.com`; replace it with your own host name everywhere, in the config
template and the Caddy block too.

It is a Pomerium v0.34.1 instance with its own config, secrets and state, behind a Caddy site block.
`pomerium.yaml` is the template; its comments say what each setting is for.

Needed already: `ubique-hub.service` running on 127.0.0.1:3490 (`hub/deploy/INSTALL.md`); Caddy; the
Pomerium v0.34.1 binary (below); and from you:

- a DNS record for `ubique.example.com` pointing at the host's public IP address. If your DNS provider can
  proxy traffic (Cloudflare's orange cloud), turn that off for this record: the proxy cuts responses
  after 100 s, and Caddy needs the direct record for the certificate. `dig +short ubique.example.com
  @1.1.1.1` must print exactly the host's address.
- a GitHub OAuth App of its own with the callback `https://ubique.example.com/oauth2/callback`, its
  client ID and its client secret.
- the email address of the one GitHub account allowed to sign in (`__ALLOWED_EMAIL__` in the template).

The Pomerium binary: install the v0.34.1 release for your architecture, from the Pomerium project's
releases, root-owned, at the path the unit runs (nothing else in this guide fetches software):

```sh
sudo install -D -m 0755 -o root -g root /path/to/downloaded/pomerium /opt/ubique-gateway/pomerium-v0.34.1/pomerium
```

## 1. Secrets (root:root, 0600, in /etc/ubique-gateway 0700)

```sh
sudo install -d -m 0700 /etc/ubique-gateway
sudo sh -c 'umask 077; set -C; cd /etc/ubique-gateway &&
  head -c 32 /dev/urandom | base64 -w0 > shared_secret &&
  head -c 32 /dev/urandom | base64 -w0 > cookie_secret &&
  openssl ecparam -genkey -name prime256v1 -noout | base64 -w0 > signing_key'
sudo bash -c 'umask 077; IFS= read -rs s; printf %s "$s" > /etc/ubique-gateway/idp_client_secret'
```

The last line waits for the GitHub client secret: paste it and press Enter. Pomerium reads the file
raw, so it must not end in a newline. None of these values belongs in the repo, a log or a chat.
With `set -C` the second command stops at a secret that already exists instead of replacing it: new
secrets would end every session and Claude's sign-in. On an installed gateway, use Upgrading instead.

## 2. The config

```sh
E=you@example.com                                   # the one GitHub account's email that may sign in
sudo env E="$E" bash -c 'umask 077; e=$E
  t=$(cat gateway/pomerium.yaml)
  s=$(cat /etc/ubique-hub/hub_secret)
  t=${t//__IDP_CLIENT_ID__/CLIENT_ID_HERE}; t=${t//__ALLOWED_EMAIL__/$e}; t=${t//__HUB_SECRET__/$s}
  printf "%s\n" "$t" > /etc/ubique-gateway/config.yaml'
sudoedit /etc/ubique-gateway/config.yaml                          # the client ID for CLIENT_ID_HERE
sudo grep -c -e "__[A-Z_]*__" -e CLIENT_ID_HERE /etc/ubique-gateway/config.yaml   # 0: nothing left to fill
```

The route allows exactly one email address, the one you set in `E`; the hub secret is the hub's own and is
not printed or put in a command line. The config holds a copy of the
hub secret: if `/etc/ubique-hub/hub_secret` ever changes, render the config again as in Upgrading and
restart `ubique-gateway`.

## 3. The unit

```sh
sudo install -m 0644 gateway/ubique-gateway.service /etc/systemd/system/ubique-gateway.service
sudo systemd-analyze verify /etc/systemd/system/ubique-gateway.service
sudo systemctl daemon-reload && sudo systemctl enable --now ubique-gateway
systemctl status ubique-gateway --no-pager; journalctl -u ubique-gateway -n 30 --no-pager
ss -Hltn --cgroup | awk '/ubique-gateway.service/ {print $4}' | sort -u    # 3480, 3481, 3482, 28081 and random ports
ss -Hltn --cgroup | awk '/ubique-gateway.service/ && $4 !~ /^127[.]0[.]0[.]1:/' | wc -l   # 0: all on 127.0.0.1
```

Besides its four fixed ports, Pomerium listens on about eight ports it picks at random when it starts,
also on 127.0.0.1.

Before Caddy knows the site, the gateway can be checked on loopback:

```sh
curl -s -o /dev/null -D - -H 'Host: ubique.example.com' -H 'X-Forwarded-Proto: https' \
     -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' \
     http://127.0.0.1:3480/mcp | grep -i -E "^HTTP|www-authenticate"
```

It answers 401 with `WWW-Authenticate: Bearer resource_metadata="https://ubique.example.com/.well-known/..."`.
A POST without a JSON-RPC body answers 400 instead.

## 4. Caddy

Only when the site is not in the Caddyfile yet (a second copy makes Caddy refuse the whole file with
`ambiguous site definition`; to change the block, see Upgrading):

```sh
grep -c '^ubique.example.com {' /etc/caddy/Caddyfile                    # 0, else stop here
B=~/backups/ubique-gateway-$(date -u +%Y%m%dT%H%M%SZ); mkdir -p "$B"; cp -p /etc/caddy/Caddyfile "$B/"
sudo sh -c 'printf "\n" >> /etc/caddy/Caddyfile; cat gateway/Caddyfile.ubique >> /etc/caddy/Caddyfile'
sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
sudo systemctl reload caddy
```

If validation fails, copy the backup back before reloading. Caddy then gets the certificate by itself.

## 5. Check

```sh
curl -s -o /dev/null -w '%{http_code}\n' https://ubique.example.com/                 # 404
J='{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
curl -s -o /dev/null -D - -H 'Content-Type: application/json' -d "$J" https://ubique.example.com/mcp |
     grep -i -E "^HTTP|www-authenticate"                                                # 401
curl -s https://ubique.example.com/.well-known/oauth-protected-resource/mcp          # "resource": ".../mcp"
```

Then, in claude.ai, add a custom connector with the URL `https://ubique.example.com/mcp`, sign in
with GitHub, and try `list_devices` and a command from a new chat. If the first login hits a Caddy
404 on a path not in the matcher, add that path (validate, reload).

## Upgrading

The secrets in `/etc/ubique-gateway` stay as they are in every case below: new ones would end every
session and Claude's sign-in. Run from the checkout root, and after any restart run the checks of step 5
and the two `ss` lines of step 3.

**The config template changed** (`gateway/pomerium.yaml`), or the hub secret did. Render the config
again, taking the client ID and the allowed email from the installed config and the hub secret from
the hub, keep the old file beside it, then restart:

```sh
sudo bash -c 'set -euo pipefail; umask 077; c=/etc/ubique-gateway/config.yaml
  id=$(awk "/^idp_client_id:/{print \$2; exit}" "$c")
  e=$(awk "/email:/{getline; sub(/.*is:[ ]*/, \"\"); print; exit}" "$c")
  s=$(cat /etc/ubique-hub/hub_secret); t=$(cat gateway/pomerium.yaml)
  [ -n "$id" ] && [ "$id" != CLIENT_ID_HERE ] && [ -n "$e" ] && [ -n "$s" ] ||
    { echo "the client ID, the email or the hub secret is missing; nothing changed" >&2; exit 1; }
  t=${t//__IDP_CLIENT_ID__/$id}; t=${t//__ALLOWED_EMAIL__/$e}; t=${t//__HUB_SECRET__/$s}
  cp -p "$c" "$c.prev"; printf "%s\n" "$t" > "$c.new"; mv "$c.new" "$c"'
sudo grep -c -e "__[A-Z_]*__" -e CLIENT_ID_HERE /etc/ubique-gateway/config.yaml   # 0
sudo systemctl restart ubique-gateway
```

A marker the new template adds shows up in that count: fill it with `sudoedit` before the restart. To
go back: `sudo mv /etc/ubique-gateway/config.yaml.prev /etc/ubique-gateway/config.yaml`, then restart.

**The unit changed** (`gateway/ubique-gateway.service`). A `LoadCredential=` line it adds needs its
file in `/etc/ubique-gateway` first, root:root 0600, made the way step 1 makes the others. Then:

```sh
B=~/backups/ubique-gateway-$(date -u +%Y%m%dT%H%M%SZ); mkdir -p "$B"
cp -p /etc/systemd/system/ubique-gateway.service "$B/"
sudo install -m 0644 gateway/ubique-gateway.service /etc/systemd/system/ubique-gateway.service
sudo systemd-analyze verify /etc/systemd/system/ubique-gateway.service
sudo systemctl daemon-reload && sudo systemctl restart ubique-gateway
```

The unit is already enabled, so no `enable`. To go back, install the copy in `$B` the same way.

**The Pomerium binary changed.** The unit runs the binary by its versioned path. If that file was
replaced in place, `sudo systemctl restart ubique-gateway` is all. A new version in a new directory: read
its release notes against `gateway/pomerium.yaml` (a setting renamed or a default changed), put the new
path in the unit's `ExecStart` (and the new version in the unit's and the template's comments), then
follow "The unit changed" and, if the template changed too, "The config template changed".

**The Caddy block changed** (`gateway/Caddyfile.ubique`). Replace the block that is there, never
append a second one:

```sh
B=~/backups/ubique-gateway-$(date -u +%Y%m%dT%H%M%SZ); mkdir -p "$B"; cp -p /etc/caddy/Caddyfile "$B/"
grep -c '^ubique.example.com {' "$B/Caddyfile"                          # 1, else stop here
awk -v blk=gateway/Caddyfile.ubique '/^# Ubique public MCP endpoint/ {skip = 1}
  skip && /^}/ {skip = 0; while ((getline l < blk) > 0) print l; next} !skip' "$B/Caddyfile" > "$B/Caddyfile.new"
diff "$B/Caddyfile" "$B/Caddyfile.new"                                      # only the Ubique block
sudo install -m 0644 "$B/Caddyfile.new" /etc/caddy/Caddyfile
sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile && sudo systemctl reload caddy
```

If validation fails, copy `$B/Caddyfile` back before reloading. The awk finds the installed block by
its first line, `# Ubique public MCP endpoint`, and ends it at the first `}` in column one: keep both
so in `gateway/Caddyfile.ubique`.

## Kill switch

```sh
sudo systemctl disable --now ubique-gateway
```

Nothing outside the hub host reaches the hub then. The hub and the agents keep running.

## Changing the GitHub client secret

Generate a new client secret in the OAuth App, write it as in step 1 (the last line), run
`sudo systemctl restart ubique-gateway`, then delete the old secret in GitHub. Sessions survive.

## Removing

```sh
sudo systemctl disable --now ubique-gateway
sudo rm /etc/systemd/system/ubique-gateway.service && sudo systemctl daemon-reload
```

Remove the `ubique.example.com` block from `/etc/caddy/Caddyfile` (validate, reload).
`/etc/ubique-gateway` and the state in `/var/lib/private/ubique-gateway` stay until you remove them.
