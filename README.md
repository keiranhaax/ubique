# Ubique

Ubique lets Claude work on your own computers. You host it yourself: a hub on a Linux server, a small agent on
each machine you enroll, and a gateway that puts the hub behind a GitHub sign-in so that claude.ai can reach it
as a custom connector. Claude gets tools to run commands, keep long jobs going, read, edit and search files, and
read or write PDF, Word, Excel and image files.

Here is what it looks like once it runs. You have a Mac mini, a Linux server and a laptop, all on one Tailscale
network. In a new claude.ai chat you type:

> On every machine that is online, run `uptime` and `df -h /`, tell me which one has the least free disk space,
> and change nothing.

Claude lists the devices and runs the two commands on each online machine through the hub. The reply names each
machine. The hub records each call in its audit log. Nothing is written.

**Ubique gives whoever holds the connector a shell, as you, on every online machine you enroll. Read
[Security](#security) before you install.**

## What runs where

| Piece | Runs on | Runs as | Job |
|---|---|---|---|
| `ubique-hub` | The hub host: a Linux server with systemd and Python 3.12 | Its own service user | One MCP endpoint at `/mcp`: device list, routing, budgets, audit log |
| `ubique-gateway` (Caddy and Pomerium) | The hub host | Caddy serves public HTTPS on 443; Pomerium listens on 127.0.0.1 only | GitHub sign-in in front of `/mcp`; the only public route |
| `ubique-agent` | Each machine you enroll, the hub host included if you want it | That machine's own user | Files, search and processes on that machine, served on its Tailscale address, port 47331 |
| Tailscale | Every machine above | | Private addresses; the hub reaches each agent over them |
| claude.ai, Claude Duet | Anthropic's cloud, signed in to your Claude account | | Sends tool calls to `https://<your-host>/mcp` |

The examples below use four machines. Replace the names and addresses with your own:

| Example id | Machine | Tailnet IP |
|---|---|---|
| `vps` | Hub host (Linux, also enrolled as a device) | 100.64.0.1 |
| `mac1` | A Mac you own | 100.64.0.2 |
| `mac2` | A second Mac | 100.64.0.3 |
| `linux1` | A Linux machine | 100.64.0.4 |

## Security

Ubique is a remote shell for your machines with a file browser attached. Treat the connector like an SSH key to
every enrolled machine.

- **Three layers stand between the internet and a shell.**
  1. *Gateway login.* Pomerium requires a GitHub sign-in, and its policy allows exactly one email address.
  2. *Hub secret.* The hub listens on 127.0.0.1 and answers only requests that carry the
     `X-Ubique-Hub-Secret` header. The gateway adds that header; a client cannot.
  3. *Device token and source check.* The hub sends each device's own token. The agent accepts requests only from
     the addresses in its `allowed_sources`, normally just the hub host.
- **claude.ai connects from Anthropic's cloud**, over the public internet, on HTTPS port 443. That is why the
  gateway must be public. The agents never are: each listens only on its Tailscale address.
- **The policy file guards against accidents, not against a determined user of the connector.** Commands run with
  your rights. The example policy blocks a short list of commands (`dd`, `mkfs`, `shutdown` and similar) and
  protects the agent's own config directory. Every other path on the machine is allowed.
- **Audit and off switches.** The hub writes one redacted row per call. From Claude, the `shutdown` tool switches
  one agent off until someone runs `ubique-agent enable` on that machine. On the machine itself, stop the agent
  with `launchctl bootout gui/$(id -u)/dev.ubique.agent` (Mac) or `systemctl --user disable --now ubique-agent`
  (Linux). To cut off all remote access, run `sudo systemctl disable --now ubique-gateway` on the hub host.
- Enroll only machines you own, with the owner's consent. The install guides move tokens over SSH standard
  input, so they never appear in a command line or a chat. Do not paste a token or the GitHub client secret into
  a chat.
- Nothing in this repository has been audited by a third party.

## Prerequisites

- **Tailscale** on the hub host and on every enrolled machine. Your access rules must let the hub host reach
  TCP port 47331 on each agent.
- **Hub host:** Linux with systemd, `/usr/bin/python3.12` and `python3.12-venv`. The hub needs Python 3.12
  exactly. The guide was written for Ubuntu 24.04 on aarch64. Other distributions need the same pieces under
  their own package names.
- **Go 1.23 or newer** on the machine where you build the agent. The hub's test suite also builds the agent and
  needs ripgrep.
- **ripgrep (`rg`)** on each agent machine. The agent's file search runs it.
- **Mac agents:** a code-signing identity on the Mac that signs (an Apple Development certificate, or a
  self-signed one), a logged-in desktop session, and Terminal for the signing step. Signing over SSH fails.
- **Linux agents:** a user systemd session, with lingering enabled so the agent runs without a login.
- **Gateway only:** a DNS name for the hub host that points at its public address and is not proxied (see
  `gateway/INSTALL.md` for why), Caddy, the Pomerium v0.34.1 release binary, and a GitHub OAuth App of your own.
- **claude.ai:** a plan that allows custom connectors. Free allows one custom connector. On Team or Enterprise, an
  owner adds the connector for the organization first (see [Connect Claude](#5-connect-claude)).

## Install

Install in this order, and finish each checkpoint before the next step. Start with the agent on the hub host if
the hub host is also a device: the hub's setup copies that agent's token.

### 1. Agents

Each agent reads one config file, holds one token and listens on its Tailscale address. Do the hub host first
(`vps` in the examples), then each Mac and Linux machine.

#### Linux agent

The repository has no separate Linux guide. These steps follow the agent's source and the systemd user unit,
[`agent/deploy/ubique-agent.service`](agent/deploy/ubique-agent.service). Run them on the Linux machine, from the
checkout's `agent/` directory, as the user who will own the agent:

```sh
go build -o bin/ubique-agent ./cmd/ubique-agent
install -d -m 0755 ~/.local/bin
install -m 0755 bin/ubique-agent ~/.local/bin/ubique-agent
~/.local/bin/ubique-agent gen-token --out ~/.config/ubique-agent/token
cp deploy/config.example.json ~/.config/ubique-agent/config.json
chmod 600 ~/.config/ubique-agent/config.json
sudo install -d -m 0755 /etc/ubique-agent
sudo install -m 0644 deploy/policy.example.json /etc/ubique-agent/policy.json
```

Edit `~/.config/ubique-agent/config.json`. Every path must be absolute, because the agent does not expand `~`:

- `device_id`: the id this machine has in `devices.yaml` (for example `linux1`).
- `listen`: this machine's Tailscale IP with port 47331 (`tailscale ip -4` prints the IP).
- `allowed_sources`: the hub host's Tailscale IP only (`100.64.0.1` in the examples).
- `token_file` and `state_dir`: under your home directory, for example `/home/alice/...`.
- `policy_file`: `/etc/ubique-agent/policy.json`. The agent refuses to start if that file is missing, so keep the
  `sudo install` line above, or delete the `policy_file` key.
- `shell`: your login shell, for example `/bin/bash`. `max_wait_ms`: at least the hub's `wall_time_s`
  (`180000` in the example).

Then start it as a user service:

```sh
mkdir -p ~/.config/systemd/user
cp deploy/ubique-agent.service ~/.config/systemd/user/
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now ubique-agent
```

Checkpoint: `systemctl --user status ubique-agent --no-pager` shows `active (running)`, and
`journalctl --user -u ubique-agent -n 20 --no-pager` includes a line that says `serving` and names the device id.

#### Mac agent

The full guide is [`agent/deploy/macos/INSTALL.md`](agent/deploy/macos/INSTALL.md). Run these from the checkout's
`agent/` directory, as the Mac user who will run the agent, logged in at the desktop:

```sh
CGO_ENABLED=0 GOOS=darwin GOARCH=arm64 go build -o bin/ubique-agent ./cmd/ubique-agent
deploy/macos/check-signing.sh                       # lists identities; exit 0 if there is one, 3 if there is none
IDENTITY="<an identity that check-signing.sh lists>"
deploy/macos/sign.sh "$IDENTITY" bin/ubique-agent   # run in Terminal at the Mac's desktop, not over SSH
deploy/macos/check-signing.sh bin/ubique-agent      # must end with OK
bin/ubique-agent gen-token --out ~/.config/ubique-agent/token
cp deploy/macos/config.example.json ~/.config/ubique-agent/config.json
chmod 700 ~/.config/ubique-agent
chmod 600 ~/.config/ubique-agent/token ~/.config/ubique-agent/config.json
sudo install -d -o root -g wheel -m 0755 /etc/ubique-agent
sudo install -o root -g wheel -m 0644 deploy/policy.example.json /etc/ubique-agent/policy.json
deploy/macos/install.sh --dry-run --binary bin/ubique-agent   # prints every command, runs none
deploy/macos/install.sh --binary bin/ubique-agent
```

Edit `config.json` as for Linux, with the Mac's values: `device_id` (`mac1`), `listen` (the Mac's Tailscale IP, port
47331), the Mac user's home paths (for example `/Users/alice/...`), and `allowed_sources` (the hub host's IP).

Checkpoint:

```sh
launchctl print gui/$(id -u)/dev.ubique.agent | grep -E "state|pid|last exit"
tail -n 20 ~/Library/Logs/ubique-agent/agent.log   # a line that says "serving"
```

The first access to a folder such as Desktop or Documents raises a macOS privacy prompt that someone at the Mac
must answer. Section 7 of the Mac guide explains which program macOS names in that prompt.

### 2. Hub host

Follow [`hub/deploy/INSTALL.md`](hub/deploy/INSTALL.md) steps 1 to 7 in order. They build a locked wheel and
requirements file as a non-root user, install them into `/opt/ubique-hub/venv` as root with hashes required, write
`/etc/ubique-hub/hub.toml`, `devices.yaml` and the credentials, and start the `ubique-hub` unit.

Before you enable the unit, run the check in step 6:

```sh
S=$(sudo mktemp -d)
sudo /opt/ubique-hub/venv/bin/ubique-hub --config /etc/ubique-hub/hub.toml \
     --credentials-dir /etc/ubique-hub --state-dir "$S" --check; rc=$?
sudo rm -r -- "$S"; echo "--check exit status: $rc"
```

Checkpoint: the output ends `configuration OK: 1 device (vps); document sandbox OK (6 checks passed)` and the
status is 0. Status 1 means the hub can start but every document conversion would fail. Status 2 means it cannot
start, and the message names the file or setting at fault.

### 3. Enroll each machine

For every agent after the hub host, follow [`hub/deploy/INSTALL.md`](hub/deploy/INSTALL.md), section "Adding a
device", steps A to F. In outline:

1. **Move the token to the hub host.** Run this on the machine that holds the agent's token, not on the hub.
   The token goes through SSH standard input and is never printed:

   ```sh
   ID=mac1
   ssh <admin-user>@100.64.0.1 "sudo install -m 0400 -o root -g root /dev/stdin /etc/ubique-hub/$ID.token" \
     < ~/.config/ubique-agent/token
   ssh <admin-user>@100.64.0.1 "sudo cat /etc/ubique-hub/$ID.token" | cmp - ~/.config/ubique-agent/token \
     && echo "same token"
   ```

   The admin user needs passwordless `sudo` on the hub host, because the token arrives on standard input.

2. **Add the device to `/etc/ubique-hub/devices.yaml`** on the hub host, under `devices:`:

   ```yaml
     - id: mac1
       name: example-mac1
       os: darwin
       address: 100.64.0.2
       credential: mac1.token
   ```

3. **Add a `LoadCredential=` line** to `/etc/systemd/system/ubique-hub.service`, next to the others:
   `LoadCredential=mac1.token:/etc/ubique-hub/mac1.token`. Then run `sudo systemd-analyze verify` on the unit.
4. **Check the agent from the hub host**, with the hub's copy of its token. Build the checker first
   (`go build -o bin/ubique-agent-check ./cmd/ubique-agent-check` in `agent/`). All 25 steps must pass:

   ```sh
   sudo <checkout>/agent/bin/ubique-agent-check --url "http://100.64.0.2:47331" --token-file "/etc/ubique-hub/mac1.token"
   ```

5. **Run the hub's `--check` again.** It must now say `configuration OK: 2 devices (vps, mac1)`. Then
   `sudo systemctl daemon-reload && sudo systemctl restart ubique-hub`.

Checkpoint: in a new chat, `list_devices` shows the device as `online`. If it shows `offline`, its `error` field
gives the reason; see [Troubleshooting](#troubleshooting). Never give two devices the same token.

### 4. Gateway

Only if you want claude.ai to reach the hub. Follow [`gateway/INSTALL.md`](gateway/INSTALL.md) steps 1 to 5 in
order: create the gateway's secrets (the GitHub client secret is typed at a prompt, never pasted into a chat),
render `/etc/ubique-gateway/config.yaml` with your GitHub email, install and start the `ubique-gateway` unit, and
append the Caddy site block.

Checkpoint, with your host name in place of `<your-host>`:

```sh
curl -s -o /dev/null -w '%{http_code}\n' https://<your-host>/                    # 404
curl -s -o /dev/null -D - -H 'Content-Type: application/json' \
     -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' https://<your-host>/mcp |
     grep -i -E "^HTTP|www-authenticate"                                          # 401 without a sign-in
```

A 404 on the root and a 401 on `/mcp` are the expected results. Anything else means the gateway or Caddy is not
serving the route yet.

### 5. Connect Claude

Claude.ai and Claude Duet are set up differently. Use the section for your account.

#### claude.ai, personal account

1. Go to **Customize > Connectors > Add > Custom > Web**.
2. Enter the name `Ubique` and the URL `https://<your-host>/mcp`, then select **Continue**.
3. Review the OAuth method Claude detected. The gateway expects Claude's own client (CIMD). Dynamic client
   registration is off on this gateway, and you never enter a client ID here: the GitHub OAuth App belongs to the
   gateway, not to Claude.
4. Sign in with the GitHub account that the gateway allows.

Official reference:
[Get started with custom connectors using remote MCP](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp).

Checkpoint: start a new chat and run the first check in [step 6](#6-first-checks).

#### claude.ai, organization

An owner (or Primary Owner) adds the connector once, under **Organization settings > Connectors**, using the same
URL. Each member then connects individually. This gateway allows one GitHub email address, so other members cannot
sign in until its policy lists them; widening that policy is a change to `gateway/pomerium.yaml` and is not covered
here.

#### Claude Duet

Claude Duet works with the apps already connected to your Claude account. After Ubique is connected to claude.ai on
an account, check whether Duet shows it for that same account, and run the same read-only checks there. Do not
install a second hub, gateway or connector for Duet. These docs do not confirm that Duet exposes the same tools or
permissions as claude.ai, so test it rather than assume it. Plans and countries that Duet supports are listed in
[Get started with Claude Duet](https://support.claude.com/en/articles/17631495-get-started-with-claude-duet).

### 6. First checks

Start a new chat for each check. Each one is read-only.

1. `List my Ubique devices and their status. Change nothing.` Each enrolled machine appears with `online` or
   `offline`.
2. `On mac1, run whoami and uname -a. Change nothing.` (Use your own device id.) The output names the Mac user
   and the system.
3. `On linux1, list /home/<user> with list_directory at depth 1. Change nothing.` The reply lists that folder with
   absolute paths.

If check 1 works and check 2 fails, the device is offline or its agent refuses the hub. The error text says which.

## Troubleshooting

Device errors begin `Device "<id>":`. Agent errors begin `ubique-agent:`.

| What you see | Cause | Fix |
|---|---|---|
| `Device "mac1": missing or invalid token. The hub's token for this device does not match the agent's; fix the device credential on the hub` | The hub holds a token that is not the agent's. | Repeat "Move the token" in step 3, then restart the hub. |
| `requests from this address are not allowed` (HTTP 403, `source_not_allowed`) | The agent's `allowed_sources` does not list the hub host's Tailscale IP. | Fix `allowed_sources` in the agent's config and restart the agent. |
| `cannot reach 100.64.0.2:47331 (connection refused)` | The machine is up, but no agent is listening on that port. | Check the agent's `listen` address and its service or LaunchAgent status. |
| `no answer from 100.64.0.2:47331 within 3 s` | The machine is asleep or off the tailnet, or the access rule or grant is missing. | Wake it, check `tailscale status`, and check the grant. |
| `no reply within 3 s` | The connection is accepted, but nothing answers (for example, the machine is frozen). | Check the machine's load and the agent's log. |
| `remote access to this device is turned off; run 'ubique-agent enable' on the device` (HTTP 503, `disabled`) | `shutdown` was used on that machine. | Run `ubique-agent enable` on that machine. |
| `ubique-agent: read policy: open /etc/ubique-agent/policy.json: no such file or directory` | The config's `policy_file` points at a file that is not there. | Install the policy file, or remove the `policy_file` key. |
| `ubique-agent: config is missing <key>, ...` | Required keys are absent. The names after `missing` are the keys. | Add them. `device_id`, `listen`, `token_file`, `state_dir` and `allowed_sources` are required. |
| `ubique-agent: <path> exists; pass --force to replace it` | `gen-token` refuses to overwrite a token. | Do not use `--force` on a device already in use: its token changes and the hub's copy stops matching. |
| `errSecInternalComponent` from `codesign` | Signing ran over SSH, where the login keychain is locked. | Sign in Terminal at the Mac's desktop. |
| `the binary is not signed with a stable identity (sign.sh, or --allow-adhoc to try it anyway)` | `install.sh` found no stable signature. | Sign with `sign.sh`. `--allow-adhoc` works, but privacy grants do not survive a rebuild. |
| `no gui/501 session: log in to this Mac's desktop as alice first` | `install.sh` needs the user's desktop session, and nobody is logged in there. | Log in at the desktop as that user, then run `install.sh` again. |
| `no permission for this path` | macOS has not granted the agent access to that folder, or the grant was lost. | Allow it in System Settings, Privacy & Security, Files and Folders or Full Disk Access (see the Mac guide, section 7). |
| `denied by policy: command ... is blocked` | The policy file blocks the command. This is deliberate. | Do not look for a way around it. Change the policy only if you mean to. |
| `The hub is busy with other documents ...` | Two conversions are running, or the hub has no room left. | Wait a few seconds and retry. |
| Every claude.ai call fails with 401 | The connector's sign-in has lapsed. | Sign in again in the connector's settings. |
| `ubique-hub --check` exits 1: `document sandbox failed its check` | The hub starts, but the document sandbox does not work on this host (often a non-aarch64 host or a kernel without Landlock ABI 6). | Files, search and processes still work. Documents fail until the host meets the requirements. |

## Platform limits

- **Hub host:** Linux with systemd, and Python 3.12 exactly. Written and checked on Ubuntu 24.04 aarch64.
- **Document conversion works only on aarch64 hubs for now.** The seccomp filter's system call table covers
  aarch64 only, so on another architecture document conversion fails while files, search and processes keep
  working. The sandbox also needs Linux 6.12 or later (Landlock ABI 6), `libseccomp2` and WeasyPrint's libraries.
  See `hub/deploy/INSTALL.md`.
- **Each call has a wall-time limit.** The install examples set 180 seconds; the hub's code default is 60, and its
  ceiling is 240, which is Claude's own limit. A reply is cut at 100,000 characters, and the cut names the offset
  to continue from. A document is at most 16 MiB.
- **Mac agents run only while the user is logged in at the desktop.** After a reboot nothing starts until that
  login. A laptop that is asleep or has its lid closed is offline to the hub.
- **Mac signing and privacy grants:** signing needs the GUI session. macOS attributes file access to the program it
  judges responsible, and on one tested Mac that was `osascript`, not the agent (Mac guide, section 7).
- **claude.ai reaches the gateway from Anthropic's cloud**, on HTTPS port 443 only. A hub on a private network is
  not reachable from claude.ai unless you allowlist Anthropic's IP ranges, which these guides do not cover.
- **Claude plan limits:** Free allows one custom connector. Team and Enterprise connectors must be added by an owner.
- **One user.** The gateway's policy allows one GitHub email address.
- **Files:** `.xls` is refused. The file tools do not write PNG, JPEG, GIF or WebP images. Write PDFs with
  `write_pdf`, not with `write_file`.
- **The Linux agent steps** have no separate guide in the repository. Check the output of each step as you go.
- **Not audited.** Nothing in this repository has been audited by a third party.

## Development

```sh
cd agent && go vet ./... && go test ./...
cd hub && uv run pytest        # needs Go and ripgrep; starts its own temporary agents and hubs
```

`hub/README.md` describes the hub's code, how to add a tool or a document format, and the CRAP checker
(`tools/crap-py/crap-py`).

## Deeper reference

- [`hub/deploy/INSTALL.md`](hub/deploy/INSTALL.md): the hub's install, upgrade, enrollment and rollback steps.
- [`agent/deploy/macos/INSTALL.md`](agent/deploy/macos/INSTALL.md): the Mac agent, its signing identity, privacy
  grants, sleep and known limits.
- [`gateway/INSTALL.md`](gateway/INSTALL.md): the gateway, Caddy, the GitHub OAuth App, and upgrades.
- [`hub/README.md`](hub/README.md): the hub's code layout, state directory, tests and extension points.
- [`skill/ubique/SKILL.md`](skill/ubique/SKILL.md): the skill that describes how Claude uses the connector, with
  evaluation cases in `skill/ubique/evals/`.

## License

MIT, see [`LICENSE`](LICENSE). The tool names and parameter schemas in
`hub/src/ubique_hub/tools/reference.json` follow Desktop Commander's interface, which is under its own MIT
license; the descriptions are Ubique's own. See [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
