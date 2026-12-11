# Installing ubique-agent on a Mac

Installing the agent gives whoever controls the hub a shell as the Mac's user. Do it only on a Mac you own
and with the owner's consent. Read the security section of the top-level `README.md` first.

The agent runs as the Mac's own user, in that user's desktop session, as a LaunchAgent. It needs that user
logged in at the desktop: after a reboot nothing starts until the login. On a headless Mac you can turn on
automatic login, but macOS does not offer it while FileVault is on; that trade-off is yours.

The examples below use these example values; replace them with your own:

| Device | Mac user | Tailnet IP | Architecture |
|--------|----------|-----------|--------------|
| `mac1` | `alice` | 100.64.0.2 | arm64 (step 0 tells you) |
| `mac2` | `bob` | 100.64.0.3 | arm64 or amd64 (step 0 tells you) |

The hub in the examples is at tailnet IP 100.64.0.1.

Files in this directory:

- `dev.ubique.agent.plist`: the LaunchAgent. Its label is `dev.ubique.agent`. `install.sh` writes it to
  `~/Library/LaunchAgents/` with `__HOME__` filled in. To use another label (for example your own
  reverse-DNS name), set `UBIQUE_AGENT_LABEL` in the environment of `install.sh` and of `uninstall.sh`:
  the plist is then written under that name with that `Label`, and every `launchctl` command below uses
  it. A label may hold letters, digits, `.`, `_` and `-`, and must start with a letter or digit.
- `install.sh`, `uninstall.sh`: load and unload it. Both take `--dry-run`, which prints every command and
  runs none of them.
- `sign.sh`, `check-signing.sh`: sign with one stable identity, and check the result. `check-signing.sh`
  only reads.
- `config.example.json`: an example agent config. `lib.sh`: shared by the scripts.
- `macos_test.go`: the Linux checks for all of the above (`go test ./deploy/macos`).

The `launchctl` commands below spell out the default label. If you set `UBIQUE_AGENT_LABEL`, use yours.

## 0. Look at the Mac first (read-only)

~~~sh
sw_vers; uname -m; sysctl -n hw.optional.arm64    # 1 means Apple silicon, even in a Rosetta shell
command -v go rg zsh; go version
tailscale ip -4      # if the CLI is not on the PATH: /Applications/Tailscale.app/Contents/MacOS/Tailscale ip -4
~~~

The build architecture is arm64 when `hw.optional.arm64` prints 1, and amd64 when it prints 0 or nothing.
Go 1.23 or newer is needed (the repo builds with 1.23).

## 1. Build and test

~~~sh
cd <checkout>/agent
go vet ./... && go test -race -count=1 ./...
go vet -tags ubique_small_buffer ./internal/proc
CGO_ENABLED=0 GOOS=darwin GOARCH=arm64 go build -o bin/ubique-agent ./cmd/ubique-agent
~~~

For an Intel Mac, also build `GOARCH=amd64` to `bin/ubique-agent-amd64` here, and sign it in
step 3 the same way. The Go linker signs an arm64 binary ad hoc and leaves an amd64 one unsigned; step 3
replaces both. Both build for macOS 11 or newer.
`CGO_ENABLED=0` is the build checked on Linux. Go's DNS and certificate code still use the system's libraries
on macOS without cgo.

## 2. The signing identity

~~~sh
deploy/macos/check-signing.sh           # lists identities; exit 0 if there is one, 3 if none
~~~

If there is none, see "Creating the signing identity" at the end. Only the Mac that signs needs an
identity. Another Mac can run a binary signed there (see "A second Mac").

## 3. Sign and verify

~~~sh
IDENTITY="<a code-signing identity that check-signing.sh lists>"
deploy/macos/sign.sh --dry-run "$IDENTITY" bin/ubique-agent     # read the plan
deploy/macos/sign.sh "$IDENTITY" bin/ubique-agent
deploy/macos/check-signing.sh bin/ubique-agent
~~~

Signing has to run in Terminal at the Mac's desktop, in the GUI login session. Over SSH, codesign fails with
`errSecInternalComponent`: the login keychain that holds the key is not unlocked for an SSH session. Sign
with your own Apple Development certificate (the one Xcode puts in your login keychain) or with a
self-signed code-signing certificate ("Creating the signing identity", below). With an Apple Development
certificate the requirement is `identifier "ubique-agent" and anchor apple generic and certificate
leaf[subject.CN] = "Apple Development: ..."` plus an Apple field check: it names the certificate under
Apple's root instead of pinning its hash, so a renewed certificate with the same name still matches.

The first run may ask to let codesign use the private key: choose Always Allow. The check must end with
`OK`. It reads `codesign -d -r-`: the designated requirement has to be the identifier `ubique-agent` plus
the certificate leaf (a self-signed identity gives `certificate leaf = H"..."`). A `cdhash` there means an ad
hoc signature, and every rebuild would lose the privacy grants. Keep the requirement text to compare after
rebuilds: `codesign -d -r- bin/ubique-agent 2>&1 | grep designated`.

## 4. The policy file (needs sudo, owned by root)

~~~sh
sudo install -d -o root -g wheel -m 0755 /etc/ubique-agent
sudo install -o root -g wheel -m 0644 deploy/policy.example.json /etc/ubique-agent/policy.json
~~~

The agent reports `policyOwnerOk` only when root owns the file and neither group nor others can write it.
The example protects `~/.config/ubique-agent`; consider adding
`~/Library/LaunchAgents/dev.ubique.agent.plist` (or the plist of your own label) to `protectedPaths` as well.

## 5. Token and config (as the Mac's user)

~~~sh
bin/ubique-agent gen-token --out ~/.config/ubique-agent/token
cp deploy/macos/config.example.json ~/.config/ubique-agent/config.json
chmod 700 ~/.config/ubique-agent; chmod 600 ~/.config/ubique-agent/token ~/.config/ubique-agent/config.json
~~~

Edit `config.json`. Every path is absolute (the agent does not expand `~`):

- `device_id`: the id you give this Mac in the hub's `devices.yaml` (`mac1` in the example). `listen`: the
  Mac's tailnet IP from step 0, port 47331.
- `token_file` and `state_dir`: under the Mac's home (for example `/Users/alice`).
- `allowed_sources`: only the hub's tailnet IP (`100.64.0.1` in the example). `shell`: `/bin/zsh`.
- `max_wait_ms`: `180000`, as in the example. It must be at least the hub's `wall_time_s`: the agent
  shortens every wait to this value, so a smaller one cuts `start_process` waits on this Mac short of the
  hub's limit.
- `rg_path`: leave it out. The agent looks for `rg` in the login shell's PATH, then in `/opt/homebrew/bin`,
  `/usr/local/bin` and `/usr/bin`, so Homebrew on either architecture is found. Set it only for another
  place (MacPorts: `/opt/local/bin/rg`). `rg` is looked up once at start: restart the agent after installing it.

Never print the token. The hub needs a copy of it ("Adding a device" in `hub/deploy/INSTALL.md`); move it
to the hub host over SSH, not through a chat.

## 6. Install the LaunchAgent

Log in at the Mac's desktop as that user first (the script needs the `gui/<uid>` domain).

~~~sh
deploy/macos/install.sh --dry-run --binary bin/ubique-agent
deploy/macos/install.sh --binary bin/ubique-agent
~~~

It checks that the binary runs and verifies as signed with a stable identity and that the config exists,
copies the binary to `~/.local/bin/ubique-agent` (the Linux unit uses the same path), writes the plist, makes
`~/Library/Logs/ubique-agent`, and runs `launchctl bootstrap gui/<uid>`. On a second run it boots the job
out first. It never writes the config, the token or the policy.

~~~sh
launchctl print gui/$(id -u)/dev.ubique.agent | grep -E "state|pid|last exit"
tail -n 20 ~/Library/Logs/ubique-agent/agent.log     # "serving ... as ..."; envCaptured is in /v1/health
~~~

If `agent.log` says it is waiting for the address, Tailscale is not up yet; the agent keeps trying.

On one Mac, the first start of a newly installed binary logged "serving" at once but answered its first
request only after about 79 s (cause unknown; macOS may have been assessing the new binary). A later
`launchctl kickstart -k` answered in 1 s. The hub shows the device offline until it answers.

## 7. The privacy grant

macOS blocks a process from Desktop, Documents, Downloads, removable and network volumes (Files and
Folders), and from the rest of the protected data (Full Disk Access), until the user allows it. Someone at
the Mac's screen has to click, once. A prompt that nobody sees makes a tool call hang until it times out.

macOS names **osascript**, not ubique-agent. Seen on one Mac: a read of ~/Documents through
the agent was attributed to the responsible process `/usr/bin/osascript` (accessing process
`ubique-agent`, service SystemPolicyAllFiles) and allowed with no prompt, because osascript already had
Full Disk Access there. So the agent gets whatever privacy access osascript has, and its own signature
plays no part in it. Read the attribution with `log show --last 2m --predicate 'subsystem ==
"com.apple.TCC"'` right after an access.

1. From the hub, run through the agent: `ls ~/Desktop ~/Documents ~/Downloads`. If osascript has no grant
   yet, the prompts name osascript.
2. Granting osascript Full Disk Access, or Files and Folders, gives it to every script that user runs
   through osascript, not only to the agent: decide that for each Mac. Adding
   `~/.local/bin/ubique-agent` alone is not expected to help under the launcher (not tested).
3. Files and Folders gives the least access. Full Disk Access also covers Mail, Messages, Safari data and
   the like, for every command a session runs.

Whether a rebuild keeps a grant matters only if a grant is ever given to ubique-agent itself; on that Mac,
where the grant is osascript's, it is moot.

## 8. Check it from the hub host

The agent answers only the hub host, so a request from the Mac itself gets 403.

~~~sh
cd <checkout>/agent
bin/ubique-agent-check --url http://100.64.0.2:47331 --token-file <a 0600 copy of the Mac's token>
~~~

All 25 steps must pass. Then enroll the device in the hub and try it from a chat. On macOS also try: `sw_vers`, a LAN connection from a session (`nc -z -w 3 <a LAN host> 22` or
`curl -m 5 <a LAN URL>`), `read_file` with a URL, and a process that runs longer than 30 seconds while the
Mac is idle (`caffeinate` holds it awake, see below).

Seen on one Mac: the 25 steps pass through the listener on the tailnet address, and a LAN
connection from a session works (`nc -z` to the home gateway). If a LAN connection from a session fails
with "No route to host" on another Mac, the osascript launcher did not give the agent its exemption there.
Whether the launcher is needed at all was not tried.

## A second Mac

A Mac that only runs the agent needs no identity and no build. Copy the binary that was signed on the first
Mac (`scp`, or AirDrop, then `xattr -d com.apple.quarantine <file>` if macOS added that mark). Run
`deploy/macos/check-signing.sh <file>` there: it must say `OK`, which proves the copy kept its signature.
Then do steps 4 to 8 with that Mac's values (its own device id, tailnet IP and user). A privacy grant is
per Mac: a grant on one does not carry over.

Before debugging the agent, check from the hub host that the port is reachable (`nc -vz 100.64.0.3 47331`
once the agent runs). A 403 `source_not_allowed` in `agent.log` would mean the request came from another
address. If the Mac's Tailscale node key expires, it drops offline: turn off key expiry for it in the
Tailscale admin console or sign it in again.

## Sleep

While a process session runs, the agent runs `/usr/bin/caffeinate -i -w <pid>`, which stops idle sleep and
ends when that process exits. With no session running, the Mac sleeps as usual. A laptop with its lid
closed or asleep is offline to the hub; it shows online again after wake, when Tailscale is back. To test
it: close the lid, see `offline` in `list_devices`, open it, see `online`.

## Upgrade and rollback

~~~sh
cp -p ~/.local/bin/ubique-agent ~/.local/bin/ubique-agent.prev      # before an upgrade
# ... build, sign, check-signing.sh, then install.sh --binary bin/ubique-agent
~~~

Rollback: `cp -p ~/.local/bin/ubique-agent.prev ~/.local/bin/ubique-agent`, then
`launchctl kickstart -k gui/$(id -u)/dev.ubique.agent`. A binary signed with another identity
or identifier loses the grants.

## Kill switch

- Stop it now: `launchctl bootout gui/$(id -u)/dev.ubique.agent`.
- Stop it for good: `deploy/macos/uninstall.sh` (removes the plist; keeps the binary, config, token, state,
  logs and policy), or `launchctl disable gui/$(id -u)/dev.ubique.agent`.
- From Claude: the hub's shutdown writes the disabled flag. The agent stays up and refuses every request
  but health, also after a restart. Bring it back on the Mac with `ubique-agent enable`.
- Also available: remove the device from the hub's `devices.yaml`, or the tailnet grant.

## Known limits

- `agent.log` grows (it logs every health poll, about 2,900 lines a day). Empty it with
  `: > ~/Library/Logs/ubique-agent/agent.log`; the shell opened it for appending, so writing goes on.
- Sessions start with `setsid`, so a crashed agent can leave them running. launchd restarts the agent,
  and the new run does not know the old sessions.
- A rewrite on macOS keeps no creation time and no access control list.

## Creating the signing identity

Only if you have no code-signing identity (step 2). It adds a private key and a certificate to the login
keychain of the Mac that signs. Do it once, at that Mac's screen (the same visit as the privacy grant).

1. Keychain Access, menu Keychain Access, Certificate Assistant, Create a Certificate.
2. Name `Ubique Agent Signing`, Identity Type `Self Signed Root`, Certificate Type `Code Signing`, and tick
   "Let me override defaults". Set the validity to 3650 days: a new certificate is a new identity, and
   every grant is lost with it. Keychain: login.
3. Check: `security find-identity -v -p codesigning` lists it as valid. If it says
   `CSSMERR_TP_NOT_TRUSTED`, open the certificate, Trust, set Code Signing to Always Trust.
4. Export the identity (right-click, Export, .p12, with a passphrase) and keep it somewhere safe. Without
   it, losing the signing Mac means a new identity and new grants on every Mac.

An Apple Development or Developer ID identity you already have works as well as a self-signed one; the
guide and `check-signing.sh` accept either, because both pin a certificate.
