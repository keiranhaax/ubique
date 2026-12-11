# Ubique

Ubique connects **claude.ai and Claude Duet to the Macs and Linux machines you own**. Add one self-hosted MCP connector to your Claude account, then name the machine you want to work on. Ask it to find a build error on your Linux server, read a spreadsheet on your Mac, or check a job you started earlier. The commands run on the machine you pick, as its local user.

> “Which of my machines are online? On each one, check the free space on `/` and tell me which is closest to full. Don’t change anything.”

## What runs where

```text
claude.ai or Claude Duet
  └─ HTTPS → gateway (Caddy + Pomerium, GitHub sign-in)
                └─ localhost → hub (Linux)
                                 └─ Tailscale → agent on each Mac or Linux machine
```

The **agent** runs commands, keeps processes available between calls, and reads, edits or searches files. The **hub** keeps the device list, routes calls and records a redacted audit log. It also handles document conversion, so the enrolled machines don't need their own PDF, Word or Excel libraries. Only the **gateway** faces the internet.

## Security

A connected account can run a shell with your user's permissions on every online, enrolled machine. The agent policy helps prevent mistakes; it is not a project sandbox. Keep the hub on loopback, allow only the hub to reach each agent, and use a separate token per device. The supplied gateway allows one GitHub email address. Ubique has not had a third-party security audit.

## Install: get one machine online first

The shortest path through the supplied configs is to use the Linux hub host as your first device. That lets you prove the whole connection before setting up a second computer.

**What you need**

- **Linux hub host:** systemd, `/usr/bin/python3.12` with venv support, `uv`, Go 1.23+ and ripgrep (`rg`). The [hub guide](hub/deploy/INSTALL.md) uses Ubuntu 24.04. For document conversion, use an **aarch64** hub with Landlock ABI 6 or later and the libraries listed in that guide. On other architectures, file, search and process tools still work without conversion.
- **Private network:** Tailscale on the hub and each enrolled machine. Allow the hub's tailnet address to reach TCP `47331` on each agent. Do not forward that port from the internet.
- **Public gateway:** a DNS name pointing directly at the hub host, Caddy, Pomerium v0.34.1 and a GitHub OAuth App. You'll use these in step 3. Claude connects from Anthropic's servers, not from your device, so the host must be reachable from the internet on port 443. The gateway checks the email of the GitHub account that signs in, not your Claude account.

### 1. Start the first Linux agent

On the **hub host**, as the ordinary user whose files Claude should see, start from a fresh install:

```sh
git clone https://github.com/keiranhaax/ubique.git
cd ubique/agent
install -d -m 0755 "$HOME/.local/bin"
go build -o "$HOME/.local/bin/ubique-agent" ./cmd/ubique-agent
"$HOME/.local/bin/ubique-agent" gen-token --out "$HOME/.config/ubique-agent/token"
install -m 0600 deploy/config.example.json "$HOME/.config/ubique-agent/config.json"
sudo install -d -m 0755 /etc/ubique-agent
sudo install -m 0644 deploy/policy.example.json /etc/ubique-agent/policy.json
tailscale ip -4
```

**Before starting the service**, edit `~/.config/ubique-agent/config.json`. Keep `device_id` as `vps` for this walkthrough. Set `listen` to the address printed above followed by `:47331`, and put that same IP (without the port) in `allowed_sources`. Replace `/home/alice` in `token_file` and `state_dir` with your absolute home path; the config doesn't expand `~`. Leave the token in its file.

Still in `ubique/agent`:

```sh
mkdir -p "$HOME/.config/systemd/user"
cp deploy/ubique-agent.service "$HOME/.config/systemd/user/"
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now ubique-agent
journalctl --user -u ubique-agent -n 20 --no-pager
```

Look for `serving` with your tailnet address and device ID before continuing.

### 2. Install the hub on the same host

Follow [Install the hub, steps 1–7](hub/deploy/INSTALL.md#1-build-as-the-build-user), starting in `ubique/hub`. Use the real tailnet IP for `vps` in `devices.yaml`. The guide installs the Python service, copies the first agent's token into a root-owned credential, and creates a **separate hub secret** for the gateway. Neither secret goes into Claude.

Run the guide's `--check` with its **temporary state directory**, not the live one. Exit `0` means the config and document sandbox passed; `1` means conversion is unavailable; `2` means the configuration must be fixed. After the service starts, this unauthenticated local request should return **403**:

```sh
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3490/mcp
```

### 3. Put the authenticated gateway in front of the hub

On the **hub host**, follow [Install the gateway](gateway/INSTALL.md) from the repository root. Replace `ubique.example.com` in both the Pomerium and Caddy templates with your DNS name. Set the GitHub OAuth App's callback to `https://YOUR-HOST/oauth2/callback` and the gateway policy to the email of the GitHub account you'll use.

Before opening Claude, run the [public endpoint checks](gateway/INSTALL.md#5-check). An unsigned MCP request to `/mcp` should return **401** with a `WWW-Authenticate` header. That's the sign-in challenge Claude needs. Opening `/` in a browser returns **404** by design.

### 4. Connect claude.ai and Claude Duet

1. On a **personal claude.ai account**, open **Customize → Connectors → + Add → Add custom connector**. On Team or Enterprise, an owner adds it under **Organization settings → Connectors → Add → Custom → Web** instead.
2. Enter `https://YOUR-HOST/mcp` with your gateway's DNS name and select **Continue**. Check the name Claude filled in, and that the sign-in method is **OAuth** with **Claude's OAuth client (CIMD)**. Select **Add**, then connect with the GitHub account allowed by the gateway. The GitHub app secret stays on the gateway. See [Claude's custom connector guide](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp).
3. In a new chat, enable Ubique under **+ → Connectors** if needed. Ask: **“Use Ubique to list my devices. If `vps` is online, run `hostname` on it. Change nothing.”** Seeing `vps` in the list proves the registry is loaded; seeing its actual hostname proves the call reached the agent.
4. In **[Claude Duet](https://claude.ai/duet)**, use the same Claude account and try the same prompt. [Duet uses the connectors already set up in Claude](https://support.claude.com/en/articles/17631495-get-started-with-claude-duet), so there is no second Ubique install or connector URL. Duet itself needs a paid plan in a supported country.

## Add another Mac or Linux machine

- **Mac:** follow the [macOS agent guide](agent/deploy/macos/INSTALL.md). Choose the build for Apple silicon or Intel, sign it in Terminal at the Mac's desktop, and set the Mac's own ID, tailnet address and home paths **before** loading the LaunchAgent. The user must be logged in at the desktop; check the agent log for `serving`.
- **Linux:** repeat step 1 on that machine with its own device ID, token, home paths and `listen` address. This time `allowed_sources` is still the **hub's** tailnet IP, not the new machine's IP.
- **On the hub:** follow [Adding a device](hub/deploy/INSTALL.md#adding-a-device). Transfer the token over SSH, add the device to `devices.yaml` and give its credential to the systemd unit with `LoadCredential=`. Run the guide's agent and hub checks before restarting the hub. Ask Claude to list devices again; both IDs should now be visible.

## If something doesn't connect

| Symptom | Where to look |
| --- | --- |
| Claude can't complete sign-in | Check the public `/mcp` challenge in step 3, the GitHub callback URL, and the email allowed by Pomerium. A `401` *before* sign-in is expected. |
| A device says `missing or invalid token` | The hub's credential must match that agent's token. Check the device ID and `LoadCredential=` mapping before generating anything new. |
| A device says `requests from this address are not allowed` | Check `allowed_sources` on that agent. It must include the hub's tailnet IP. |
| A device is offline | Read its `error` in `list_devices`. For connection refused, check the agent's listener; for a timeout, check sleep, Tailscale connectivity and the rule for port `47331`. |
| Commands work but PDF or Office conversion fails | Run the hub guide's document sandbox checks. Conversion runs on the hub, not the machine holding the file. |

To cut off Claude's access to **all** machines, run `sudo systemctl disable --now ubique-gateway` on the hub host; the hub and the agents keep running. To pause **one** machine, use Ubique's `shutdown` tool for that device; re-enable it locally with `ubique-agent enable`.

## Development and license

From the repository root:

```sh
(cd agent && go vet ./... && go test ./...)
(cd hub && uv run pytest)
```

See the [hub developer guide](hub/README.md) for the tool implementation and [the Ubique skill](skill/ubique/SKILL.md) for device selection, background jobs and document examples.

Ubique is [MIT licensed](LICENSE). Its tool names and parameter schemas follow Desktop Commander's interface; the descriptions are Ubique's own. See [third-party notices](THIRD_PARTY_NOTICES.md).
