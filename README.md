# Ubique

Ubique lets Claude work on your own computers. It is a self-hosted, multi-machine counterpart to Desktop
Commander Remote: Claude gets tools to run commands, keep long jobs going, read, edit and search files, and
read or write PDF, Word, Excel and image files, on any machine you enroll, through one MCP connector.

## Security warning: read this first

**Whoever holds the connector gets a shell, as you, on every online machine you enroll.** That includes
reading and writing every file you can, and running any command you can run. There is no per-project
sandbox. The agent's policy file guards against accidents only: commands still run with your rights, and by
default every path on the machine is allowed. Treat the connector like an SSH key to all of your machines.

Three layers stand between the internet and a shell:

1. **Gateway login.** Pomerium puts a GitHub sign-in in front of the hub's `/mcp` path, and its policy
   allows exactly one email address.
2. **Hub header secret.** The hub listens on 127.0.0.1 only and answers a request only if it carries the
   `X-Ubique-Hub-Secret` header with the right value. The gateway adds that header; a client cannot.
3. **Per-device token and source check.** The hub reaches each machine's agent over Tailscale with that
   device's own token, and the agent accepts requests only from the addresses in its `allowed_sources`
   (normally just the hub host).

If one layer fails, the next one is all that is left. Install the gateway only if you accept that risk. The
hub keeps a redacted audit log of every tool call. Claude can switch an agent off with the `shutdown` tool
(the agent then refuses everything except its health check until you run `ubique-agent enable` on that
machine), and the install guides list the other kill switches.

Nothing in this repository has been audited by a third party.

## What is in it

- `agent/`: `ubique-agent`, a Go program that runs on each machine, as the machine's own user. It serves
  files, search (ripgrep) and processes (in a PTY) over HTTP on the machine's Tailscale address, port
  47331. Linux and macOS are the supported systems. `ubique-agent-check` runs 25 live checks against one
  agent.
- `hub/`: `ubique-hub`, a Python 3.12 MCP server (Streamable HTTP, built on the `mcp` package, managed with
  uv). It serves 26 tools whose names and input schemas follow Desktop Commander's, keeps the device list and each device's
  health, sends every call to the right agent, converts documents, and writes the audit log.
- `gateway/`: a Pomerium v0.34.1 configuration and a Caddy site block that put the hub on the internet
  behind a GitHub login, for use as a custom connector in claude.ai.
- `skill/ubique/`: a skill (`SKILL.md`) that teaches Claude how to use the connector, with evaluation cases
  under `evals/`.
- `tools/crap` and `tools/crap-py`: development tools that report CRAP scores (complexity weighed against
  test coverage) for Go and Python code.

## How it fits together

```
 claude.ai  --HTTPS-->  Caddy  -->  Pomerium (login)  -->  ubique-hub  --Tailscale-->  ubique-agent (machine 1)
                                     127.0.0.1:3480        127.0.0.1:3490                ubique-agent (machine 2)
```

- A machine's agent holds one token file. The hub holds a copy of each device's token, in files that only
  root can read, handed to the service by systemd (`LoadCredential`).
- Every call goes through the hub, which applies a time and size budget, turns failures into clear tool
  errors, hides credentials in output, and records the call.
- Document conversion (PDF, Word, Excel, images) runs in the hub, in a separate worker process locked down
  with Landlock, seccomp and resource limits. The hub reads the file's bytes from the agent, converts them, and
  writes the result back through the agent, so the agent needs no document libraries.

## Requirements

- **Tailscale** on the hub host and on every machine you enroll. The agents listen on their Tailscale
  address, and your access rules must let the hub host reach tcp port 47331 on each of them.
- **A Linux hub host** with systemd. The hub needs Python 3.12 exactly (`requires-python` is
  `>=3.12,<3.13`). The install guide was written for Ubuntu 24.04.
- **Document conversion works only on aarch64 hubs for now.** The seccomp filter needs system call numbers
  that libseccomp 2.5.5 (the version on Ubuntu 24.04) does not know, and `hub/src/ubique_hub/documents/lockdown_seccomp.py`
  holds them for aarch64 only. On another architecture the hub still starts, and files, search and
  processes work, but every document conversion fails (`ubique-hub --check` exits 1 and says so). The
  sandbox also needs a kernel with Landlock ABI 6 or later (Linux 6.12 or later), `libseccomp2` and
  WeasyPrint's system libraries; `hub/deploy/INSTALL.md` lists them.
- **Go 1.23 or later** to build the agent. The hub's test suite builds the agent too, and needs ripgrep.
- **For the gateway:** Caddy, a host name with a public DNS record, and a GitHub OAuth App of your own.
- **macOS agents** must be signed with a stable code-signing identity, normally your own Apple Development
  certificate (a self-signed code-signing certificate also works). Without one, macOS forgets the agent's
  privacy grants every time it is rebuilt, and `install.sh` refuses an ad hoc signature unless you pass
  `--allow-adhoc`. Signing has to run in a Terminal in the Mac's GUI login session: over SSH the login
  keychain is locked and `codesign` fails. The agent runs as a LaunchAgent, so that user must be logged in
  at the desktop.

## Install

Install in this order, one machine at a time, and check each step before the next:

1. The hub: [`hub/deploy/INSTALL.md`](hub/deploy/INSTALL.md)
2. Each agent. On a Mac: [`agent/deploy/macos/INSTALL.md`](agent/deploy/macos/INSTALL.md). On Linux, build
   `agent/cmd/ubique-agent` and use the user unit `agent/deploy/ubique-agent.service` with
   `agent/deploy/config.example.json` and `agent/deploy/policy.example.json` (the unit's comments say how);
   there is no separate step-by-step guide for Linux agents. Then enroll the device in the hub ("Adding a device" in the hub
   guide).
3. The gateway, only if you want claude.ai to reach the hub: [`gateway/INSTALL.md`](gateway/INSTALL.md)

The addresses in the examples (100.64.0.1 and so on), the host name `ubique.example.com`, the user `alice`
and the device ids (`vps`, `mac1`, `mac2`, `linux1`) are placeholders. Replace them with your own.

## Development

```sh
cd agent && go vet ./... && go test ./...
cd hub && uv run pytest        # needs Go and ripgrep; starts its own temporary agents and hubs
```

`hub/README.md` describes the hub's code and how to add a tool or a document format.

## License

MIT, see [`LICENSE`](LICENSE). The tool names and parameter schemas in
`hub/src/ubique_hub/tools/reference.json` follow Desktop Commander's interface, which is under its own MIT
license; the descriptions are Ubique's own. See [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
