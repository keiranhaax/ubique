# Installing ubique-hub on a Linux host

Installing the hub is a system change, and it makes this host the control point for every machine you enroll:
read the security section of the top-level `README.md` first. Everything below runs on the hub host (called
"the VPS" below; any Linux host on your tailnet will do). It was written on Ubuntu 24.04 (aarch64) with
systemd; other distributions need the same pieces under their own package names.

The build user (an ordinary account in the checkout) builds a wheel and a locked, hashed requirements file in the checkout. Root installs
those two artifacts into a venv made with the system Python. Root never runs uv, never builds from the
user-owned checkout and never resolves dependency versions itself.

Needed on the host:

- `/usr/bin/python3.12` with venv support (`python3.12-venv`), and `uv` for the build user
  (`~/.local/bin/uv`, build side only).
- For the document sandbox (step 6 checks it): an aarch64 machine, because the seccomp table holds
  system call numbers for aarch64 only (see the top-level `README.md`; on another architecture the hub starts and every
  non-document tool works, but document conversion is unavailable); a kernel with Landlock ABI 6 or later
  (Linux 6.12 or later); `libseccomp2`; WeasyPrint's libraries `libglib2.0-0t64`,
  `libpango-1.0-0`, `libpangoft2-1.0-0`, `libharfbuzz0b` and `libfontconfig1` (and
  `libharfbuzz-subset0` before any WeasyPrint upgrade); the fonts `fonts-dejavu-core` and
  `fonts-liberation`.
- For the suite in step 1: Go 1.23 at `/usr/local/go/bin` (the tests build the agent from `agent/`)
  and ripgrep (`rg`, which the agent's search runs).

## 1. Build (as the build user)

```sh
cd <checkout>/hub
uv run pytest                                   # the suite passes
D=$(mktemp -d)
uv build --wheel --out-dir "$D"
uv export --frozen --no-dev --no-emit-project --format requirements-txt -o "$D/requirements.txt"
ls "$D"                                         # requirements.txt  ubique_hub-<version>-py3-none-any.whl
```

`uv export --frozen` writes exactly the versions in `uv.lock`, with their sha256 hashes, and leaves out
the dev tools and the hub itself.

## 2. Stage the artifacts root-owned

```sh
sudo install -d -m 0755 /opt/ubique-hub /opt/ubique-hub/dist
sudo rm -f /opt/ubique-hub/dist/*
sudo install -m 0644 "$D"/requirements.txt "$D"/ubique_hub-*.whl /opt/ubique-hub/dist/
rm -r -- "$D"
```

## 3. Create the venv and install (as root, no uv)

```sh
sudo /usr/bin/python3.12 -m venv /opt/ubique-hub/venv
sudo /opt/ubique-hub/venv/bin/pip install --require-hashes --only-binary :all: \
     -r /opt/ubique-hub/dist/requirements.txt
sudo /opt/ubique-hub/venv/bin/pip install --no-deps /opt/ubique-hub/dist/ubique_hub-*.whl
```

- `--require-hashes` installs only the locked files.
- `--only-binary :all:` means no package's build code runs as root (every locked dependency has an
  arm64 wheel for Python 3.12).
- `--no-deps` stops the wheel from pulling in anything beyond the locked set.

The venv must use `/usr/bin/python3.12`: the unit's `ProtectHome=yes` hides a uv-managed Python under
`/home`.

## 4. Configuration

```sh
sudo install -d -m 0755 /etc/ubique-hub
sudo install -m 0644 deploy/hub.example.toml /etc/ubique-hub/hub.toml
sudo install -m 0644 deploy/devices.example.yaml /etc/ubique-hub/devices.yaml
sudoedit /etc/ubique-hub/hub.toml /etc/ubique-hub/devices.yaml
```

Run this from `<checkout>/hub`. The examples use documentation-style addresses: the hub host is `vps` at
100.64.0.1 with credential `vps.token`. Put the host's real tailnet IP (`tailscale ip -4`) in `devices.yaml`.
The defaults listen on 127.0.0.1:3490. The example keeps the default `wall_time_s` of 60; see "Changing the
per-call wall time".

## 5. Credentials (root:root, mode 0600)

```sh
sudo sh -c 'umask 077 && openssl rand -hex 32 > /etc/ubique-hub/hub_secret'
sudo install -m 0600 -o root -g root ~/.config/ubique-agent/token /etc/ubique-hub/vps.token   # the token of the agent that runs on this host
sudo ls -l /etc/ubique-hub                      # hub_secret and vps.token: -rw------- root root
```

- **Hub secret:** the gateway (`gateway/INSTALL.md`) must send the same value in `X-Ubique-Hub-Secret`.
- **Device token:** a copy of that device's agent token.
- **Mode:** the hub refuses a credential file its group or other users can read or change. It also
  refuses one that is shorter than 32 characters or holds anything but visible ASCII.
- **Systemd copy:** systemd hands each file to the service through `LoadCredential=`, one line per
  device in `ubique-hub.service`. The copy is root's 0400 file with a read entry for the service's user
  in its access list, so `stat` shows it as 0440; the hub reads the list and accepts it.

## 6. Check before enabling

```sh
S=$(sudo mktemp -d)
sudo /opt/ubique-hub/venv/bin/ubique-hub --config /etc/ubique-hub/hub.toml \
     --credentials-dir /etc/ubique-hub --state-dir "$S" --check; rc=$?
sudo rm -r -- "$S"; echo "--check exit status: $rc"
```

- Exit status 0, with `ubique-hub: configuration OK: 1 device (vps); document sandbox OK (6 checks
  passed)`: ready.
- Exit status 1: the configuration is fine but the document sandbox failed. The first line then stops
  after `(vps)`, and the next lines name the failed check and say that every document conversion would
  fail.
- Exit status 2: the configuration, devices.yaml or a credential is wrong; the message says which.

`--check` opens the audit log in its state directory and purges old rows. Always give it a temporary
`--state-dir`, never the live one.

The document sandbox (Landlock, seccomp, rlimits) has to work under the unit's own restrictions, which
`--check` run by root does not have. Check it the way the unit runs, before enabling or restarting:

```sh
sudo systemd-run --wait --pipe --quiet -p DynamicUser=yes -p PrivateTmp=yes -p ProtectSystem=strict \
     -p ProtectHome=yes -p NoNewPrivileges=yes -p ProtectKernelTunables=yes -p ProtectKernelModules=yes \
     -p ProtectControlGroups=yes -p LockPersonality=yes -p RestrictRealtime=yes -p CapabilityBoundingSet= \
     -p MemoryMax=1536M -p OOMPolicy=continue -p LimitNOFILE=65536 -p UMask=0077 \
     /opt/ubique-hub/venv/bin/python -m ubique_hub.documents.sandbox_check
echo "sandbox check exit status: $?"
```

Six `ok` lines and exit status 0: a job runs, no TCP (not even to the hub's own port), no programs or child
processes, markdown and WeasyPrint render, and credentials, state and other jobs cannot be opened.
Keep the `-p` list in step with `ubique-hub.service`.

## 7. The unit

```sh
sudo install -m 0644 deploy/ubique-hub.service /etc/systemd/system/ubique-hub.service
sudo systemd-analyze verify /etc/systemd/system/ubique-hub.service
sudo systemctl daemon-reload && sudo systemctl enable --now ubique-hub
systemctl status ubique-hub --no-pager; journalctl -u ubique-hub -n 20 --no-pager
ss -tlnp | grep 3490                            # 127.0.0.1:3490 only
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3490/mcp   # 403 without the secret
```

State lives in systemd's StateDirectory (`/var/lib/private/ubique-hub` with DynamicUser): the audit
log, the handle map and the runtime settings.

## Upgrading

The running hub keeps the code it loaded until it restarts, but every document conversion starts a new
worker from the venv, and a reboot starts whatever the venv holds. So the venv changes only after a
copy is kept, the checks run right after the install, and the restart comes only when they all pass.

1. Repeat step 1. Before step 2 replaces the staged `requirements.txt`, list the packages the new lock
   no longer has, because pip does not remove them:

   ```sh
   names() { grep -oE '^[A-Za-z0-9_.-]+==' "$1" | sed 's/==$//' | sort; }
   comm -23 <(names /opt/ubique-hub/dist/requirements.txt) <(names "$D/requirements.txt")
   ```

   Then repeat step 2.
2. Keep a copy of the live venv:

   ```sh
   sudo rm -rf /opt/ubique-hub/venv.prev && sudo cp -a /opt/ubique-hub/venv /opt/ubique-hub/venv.prev
   ```

3. Install with the venv's own pip and check, in one block that stops at the first failure and prints
   `ready to restart` only when every command passed:

   ```sh
   sudo bash -euo pipefail -c '
     V=/opt/ubique-hub/venv; S=$(mktemp -d); trap "rm -rf -- \"\$S\"" EXIT
     "$V/bin/pip" install --require-hashes --only-binary :all: -r /opt/ubique-hub/dist/requirements.txt
     "$V/bin/pip" install --no-deps --force-reinstall /opt/ubique-hub/dist/ubique_hub-*.whl
     "$V/bin/pip" check
     "$V/bin/ubique-hub" --config /etc/ubique-hub/hub.toml --credentials-dir /etc/ubique-hub \
       --state-dir "$S" --check
     echo ready to restart'
   ```

   The wheel's version may not have changed, so without `--force-reinstall` pip would skip it. If
   step 1 listed packages, remove them with `sudo /opt/ubique-hub/venv/bin/pip uninstall -y <name>...`
   and run `sudo /opt/ubique-hub/venv/bin/pip check` again.
4. If `deploy/ubique-hub.service` changed, keep the installed one
   (`sudo cp -p /etc/systemd/system/ubique-hub.service /opt/ubique-hub/ubique-hub.service.prev`), install
   the new one as in step 7 (`install`, `systemd-analyze verify`, `daemon-reload`, without the `enable`),
   and bring step 6's `-p` list in step with it.
5. Run the `systemd-run` sandbox check of step 6: six `ok` lines and exit status 0.
6. `sudo systemctl restart ubique-hub`, then the status, journal, `ss` and `curl` lines of step 7; the
   journal says "document sandbox available: 6 of 6 checks passed". Then
   `sudo rm -rf /opt/ubique-hub/venv.prev`.

If a step fails, do not restart. Put the old venv back
(`sudo rm -rf /opt/ubique-hub/venv && sudo mv /opt/ubique-hub/venv.prev /opt/ubique-hub/venv`), and the
service, still running, matches its venv again. If step 4 installed a unit, put
`/opt/ubique-hub/ubique-hub.service.prev` back the same way and run `sudo systemctl daemon-reload`.

## Adding a device

This is the sequence for a Mac (the examples call it `mac1`, at 100.64.0.2; a second one is `mac2` at
100.64.0.3). A Linux machine is the same with its own agent install. Do one device at a time and finish its
checks before the next. The steps here are A to F; "install step N" means a numbered step above.

Needed already:

- The agent runs on the device (a Mac: `agent/deploy/macos/INSTALL.md`) and its config lists
  `100.64.0.1`, the hub host, in `allowed_sources`.
- Your Tailscale access rules let the hub host reach the device on tcp:47331.
- The device's token is its own. Never give two devices the same token: a hub that sends one device's
  token to another gets 401, which is the point of keeping them apart.

Set the device on the VPS and on the Mac before you start (`mac1` shown; use `mac2` and 100.64.0.3 for the
second Mac):

```sh
ID=mac1; IP=100.64.0.2
```

### A. Keep copies and check the way in (on the VPS)

```sh
sudo cp -p /etc/ubique-hub/devices.yaml /opt/ubique-hub/devices.yaml.prev
sudo cp -p /etc/systemd/system/ubique-hub.service /opt/ubique-hub/ubique-hub.service.prev
curl -s -o /dev/null -w '%{http_code}\n' --max-time 5 "http://$IP:47331/v1/health"
```

- `401`: the agent answers and accepts the VPS as a source. Go on.
- `403`: the agent does not accept 100.64.0.1; fix `allowed_sources` in the agent's config.
- No answer: the agent is not running or not bound to its tailnet IP, the device is asleep, the grant is
  missing, or (a Mac) Local Network access is not granted. `agent/deploy/macos/INSTALL.md` has the Mac side.

### B. Move the token (on the Mac, in Terminal)

The VPS cannot reach the Mac, so the command runs on the Mac. The token goes from its file into `sudo
install` on the VPS through ssh's standard input: it is never printed, never in a command line and never
in shell history. The path is the `token_file` of the agent's config (`~/.config/ubique-agent/token` unless
the Mac guide says otherwise).

```sh
ID=mac1
ssh <admin-user>@100.64.0.1 "sudo install -m 0400 -o root -g root /dev/stdin /etc/ubique-hub/$ID.token" \
  < ~/.config/ubique-agent/token
ssh <admin-user>@100.64.0.1 "sudo cat /etc/ubique-hub/$ID.token" | cmp - ~/.config/ubique-agent/token \
  && echo "same token"
```

- `install` creates the file as 0600 and then sets 0400, so it is never open to other users. The hub
  accepts 0400 and 0600 (install step 5).
- Use an ssh key the Mac already has for the hub host. `sudo` cannot ask for a password here (the
  token is on its input), so the admin user needs passwordless sudo on the hub host.
- `$ID` expands on the Mac, before ssh sends the command.
- `cmp` prints nothing when the two files are the same; the second command only checks, and shows
  nothing but `same token`.

Then on the VPS, check that no two devices share a token (it prints a count, never a token):

```sh
sudo sh -c 'sha256sum /etc/ubique-hub/*.token | cut -d" " -f1 | sort | uniq -d | wc -l'   # 0
```

### C. The device's entry (on the VPS)

```sh
sudoedit /etc/ubique-hub/devices.yaml
```

Add the entry, or take the leading `# ` off its lines if the file came from `devices.example.yaml`:

```yaml
  - id: mac1
    name: example-mac1
    os: darwin
    address: 100.64.0.2
    credential: mac1.token
```

For a second Mac: `id: mac2`, `name: example-mac2`, `address: 100.64.0.3`, `credential: mac2.token`.
`os` is a hint for the offline row; once online, `list_devices` shows what the agent reports (`darwin`).

### D. The credential line (on the VPS)

```sh
sudoedit /etc/systemd/system/ubique-hub.service
```

Under the `LoadCredential=vps.token:...` line add (the repo's `deploy/ubique-hub.service` has it commented
out; take the `# ` off there too, so a later reinstall of the unit keeps it):

```
LoadCredential=mac1.token:/etc/ubique-hub/mac1.token
```

```sh
sudo systemd-analyze verify /etc/systemd/system/ubique-hub.service
```

### E. Check the setup, then restart (on the VPS)

Check the Mac with the token file the hub will read, before the hub knows the device. The live check runs
the agent's 25 steps (it makes and removes `/tmp/ubique-agent-check-*` on the Mac and starts short
processes there; it was written on Linux, so read a failure before blaming the token). Build it first with
`cd <checkout>/agent && go build -o bin/ubique-agent-check ./cmd/ubique-agent-check` if `agent/bin` is missing.

```sh
sudo <checkout>/agent/bin/ubique-agent-check --url "http://$IP:47331" --token-file "/etc/ubique-hub/$ID.token"
```

Then install step 6's `--check` command: it must say `configuration OK: 2 devices (vps, mac1)` and end with
`document sandbox OK (6 checks passed)`. Only then:

```sh
sudo systemctl daemon-reload && sudo systemctl restart ubique-hub
systemctl status ubique-hub --no-pager; journalctl -u ubique-hub -n 20 --no-pager
ss -tlnp | grep 3490                            # 127.0.0.1:3490 only
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3490/mcp   # 403 without the secret
```

A restart ends the calls in flight; the next call works at once. Processes on devices keep running and
their handles are in the state directory, so their PIDs still work.

### F. Check the device through the hub

In a new chat with the Ubique connector, run `list_devices`: the device is `online`, with `os` `darwin`, its `arch`, the agent
version and `envCaptured: true`. If it is `offline`, its `error` says what the agent or the network did:

- `missing or invalid token ... fix the device credential on the hub`: the copy in B is not the agent's
  token. Redo B and restart.
- `requests from this address are not allowed ... check allowed_sources`: the agent does not list the hub host.
- `cannot reach ... (connection refused)`: the machine is up but the agent is not listening there.
- `no answer from ... within 3 s`: nothing answers at that address: the device is asleep or off the
  tailnet, or the grant is missing.
- `no reply within 3 s`: the machine accepts the connection but answers nothing (frozen).

Then try the device from a chat: a command, a file read and write, a search, and a command that runs longer than three seconds.

### Rolling back one device

Undo the hub's side in the reverse order, so the unit never names a token file that is gone. The other
devices are not touched.

```sh
sudo cp -p /opt/ubique-hub/devices.yaml.prev /etc/ubique-hub/devices.yaml
sudo cp -p /opt/ubique-hub/ubique-hub.service.prev /etc/systemd/system/ubique-hub.service
sudo systemd-analyze verify /etc/systemd/system/ubique-hub.service
sudo systemctl daemon-reload && sudo systemctl restart ubique-hub
sudo rm -- "/etc/ubique-hub/$ID.token"
systemctl status ubique-hub --no-pager; journalctl -u ubique-hub -n 20 --no-pager
```

`list_devices` then lists the devices that were there before. The agent on the Mac keeps running; to
stop it accepting requests, stop it as `agent/deploy/macos/INSTALL.md` says. If the restart did not
happen yet (the check in E failed), nothing is running with the new entry: restore the two copies,
run `daemon-reload`, and delete the token file.

## Changing the per-call wall time

`wall_time_s` in `/etc/ubique-hub/hub.toml` (at most 240, Claude's own limit) is how long one call may take. The
code default is 60; the examples below use 180. Two more places must agree with it:

- Every device's agent clamps its waits to `max_wait_ms` in its own `config.json` (the hub host: `~/.config/ubique-agent/`;
  a Mac: the same path under its home). A device left at 60000 keeps cutting `start_process` waits at 60 s while
  the hub allows 180: `get_config` shows it as `devicePolicy.agentLimits.maxWaitMs`.
- The gateway needs nothing. Pomerium's 30 s default route timeout does not apply to an MCP server route (a
  throwaway instance on loopback passed a 200 s request on the template's route and cut a plain route at 30 s),
  and Caddy's `response_header_timeout` is 5 m. Do not add a `timeout:` to the route: it could only add a limit.

On the VPS, with no session or search live (`list_sessions` through the connector; restarting the agent ends them):

```sh
D=$(date -u +%Y%m%d)
sudo cp -p /etc/ubique-hub/hub.toml /etc/ubique-hub/hub.toml.bak-$D
cp -p ~/.config/ubique-agent/config.json ~/.config/ubique-agent/config.json.bak-$D
sudoedit /etc/ubique-hub/hub.toml                 # wall_time_s = 180
${EDITOR:-nano} ~/.config/ubique-agent/config.json   # "max_wait_ms": 180000
export XDG_RUNTIME_DIR=/run/user/$(id -u)
systemctl --user restart ubique-agent
sudo systemctl restart ubique-hub
```

Check: `get_config` for the device shows `limits.wallTimeSeconds` and `maxWaitMs` as set, and a `start_process` of
`sleep 90` with `timeout_ms` 120000 returns at 90 s. The hub's journal says `start_process device=vps ok=True
90012ms`, and the gateway's access line for it (`"path":"/mcp"`) has `response-code` 200 and a `duration` to match. A
client with a timeout of its own can give up first (a Claude Code script that calls the connector stops at 60 s);
the two journals show whether the call itself finished. To go back, copy the `.bak-$D` files over the
originals and restart the same two services. On a Mac the agent's restart is
`launchctl kickstart -k gui/$(id -u)/dev.ubique.agent`.

## Removing

```sh
sudo systemctl disable --now ubique-hub
sudo rm /etc/systemd/system/ubique-hub.service && sudo systemctl daemon-reload
```

`/opt/ubique-hub`, `/etc/ubique-hub` and the state directory stay until you remove them.
