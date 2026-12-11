# ubique-hub

The Ubique hub: one MCP endpoint (Streamable HTTP, stateless, JSON responses) that serves Desktop
Commander's tool names and input schemas and routes each call to a device's `ubique-agent` over Tailscale.
It keeps the device registry (health polling, the one-online-device rule for deviceId), applies per-call budgets, turns failures into
clear MCP tool errors and writes one redacted audit row per call to a SQLite log. Process and search
handles live in a small SQLite map, so a hub restart keeps sessions usable. The tool contract (names, input schemas, descriptions) is
`src/ubique_hub/tools/reference.json`; the names and schemas follow Desktop Commander's, the descriptions are
Ubique's own, see `../THIRD_PARTY_NOTICES.md`.

## Layout

```
src/ubique_hub/
  cli.py              ubique-hub command (also python -m ubique_hub)
  config.py           Settings from the --config TOML (frozen dataclasses)
  devices.py          devices.yaml -> Device
  credentials.py      read_credential (checks a token or the hub secret), SecretFilter (hides their values)
  agent_client.py     AgentClient: one async httpx client per device, one method per agent endpoint
  errors.py           HubError and the typed agent errors (one per agent error code)
  registry.py         Registry: health polling, DeviceStatus, resolve()/acquire() (deviceId rule)
  budget.py           Budget (wall time, waits), truncate_text, cap_blocks
  pipeline.py         run_tool: the wrapper every tool call goes through (validation, routing, budget,
                      credential filter, audit); unknown_tool for names the hub does not serve
  context.py          HubContext: settings, registry, audit sink, runtime config, secrets (SecretFilter)
  server.py           ASGI app: secret-header middleware, MCP server, lifespan (polling)
  audit.py            the SQLite audit log: CallRecord, AuditSink (record, recent, usage, close), create_sink
  redact.py           secret redaction for the audit log (pure: redact_text, redact_arguments)
  runtime_config.py   hub settings Claude can change (fileReadLineLimit, fileWriteLineLimit), saved in the state dir
  files_common.py     file tools: errors, the messages for text files sent document parameters, argument helpers
  files_pages.py      file tools: text paging inside the response budget, budget sharing across files
  files_web.py        file tools: read_file with isUrl on a text page (fetched on the device)
  files_render.py     file tools: messages for write_file, edit_block, list_directory, get_file_info
  files_documents.py  file tools: dispatch to document formats, document reads in read_multiple_files, isUrl
  files_multi.py      file tools: read_multiple_files' reply with documents (text and image blocks, shared budget)
  documents/          document formats, converted in a sandbox worker (see "Writing a document format").
                      hub: runs in the hub process, never imports a document library; worker: runs only
                      in the sandbox worker; shared: standard library only, imported by both
    formats.py        Format, the handler signatures, refusals, the per-format parameter check
    catalog.py        the table of formats (images, PDF, Excel, DOCX, .xls) and lookups by path, type, URL
    transfer.py       bytes to and from the agent: read_document, read_bytes, write_document (ifMatch), fetch,
                      fetch_document, keep_fetched, sources; each takes room first (room.py)
    room.py           the room for document bytes, shared by all calls: take, give_back, scope, NoRoom
    images.py         images, hub: room, run_job, checking the result (image_content), the description line
    images_convert.py images, worker (Pillow): decode, bomb guard, first frame, downscale, re-encode;
                      also used by pdf_read_convert for the images in a PDF
    pdf_read.py       PDF, hub: read_file (pages as markdown, images after their page), refusals to write_pdf
    pdf_read_layout.py    PDF, shared: offset and length as pages, text clean-up, what each reply line costs
    pdf_read_result.py    PDF, hub: the converter's result checked before anything reaches Claude
    pdf_read_reply.py     PDF, hub: the reply from a checked result
    pdf_read_convert.py   PDF, worker (pypdfium2, Pillow): text, embedded images, pages rendered whole
    pdf_write.py      write_pdf (a tool, not a format), hub: create from markdown, or delete and insert pages
    pdf_write_args.py     write_pdf, hub: modes, output path, page options and operations, checked before I/O
    pdf_write_assets.py   write_pdf, hub: the <img> sources the converter found, loaded through the agent
    pdf_write_reply.py    write_pdf, hub: the converter's result checked, the message for Claude
    pdf_write_convert.py  write_pdf, worker (markdown, WeasyPrint): markdown to HTML to PDF
    pdf_write_convert_pages.py   write_pdf, worker (pypdf): a copy with pages deleted and inserted
    excel.py          Excel (.xlsx, .xlsm), hub: read_file, write_file, edit_block (range), get_file_info
    excel_args.py     Excel, hub: read_file, write_file and edit_block arguments, checked before I/O
    excel_refs.py     Excel, shared: cell references, ranges, JSON rows
    excel_typing.py   Excel, shared: what a written value becomes, how a read text cell is quoted
    excel_reply.py    Excel, hub: the converters' results checked, the text Claude sees
    excel_convert.py  Excel, worker (openpyxl, lxml): the converters excel.py runs
    excel_package.py, excel_xml.py   Excel, worker: the ZIP with limits and parts copied unchanged; safe XML
    excel_scan.py, excel_cells.py, excel_view.py   Excel, worker: streamed sheets, cell values, rows fitted to the room
    excel_edit.py, excel_book.py, excel_guards.py   Excel, worker: cells changed row by row, workbook parts
                      that go with it, refusals for tables, pivots, array formulas and merged ranges
    docx.py           DOCX, hub: read_file (outline or XML by lines), edit_block (find and replace in the
                      XML), write_file (new from markdown, or paragraphs appended)
    docx_reply.py     DOCX, hub: the converters' results checked, the text Claude reads
    docx_markdown.py  DOCX, shared: write_file's lines to paragraphs, characters a DOCX cannot hold
    docx_convert.py   DOCX, worker (lxml, zipfile): the converters docx.py runs
    docx_package.py, docx_xml.py, docx_names.py   DOCX, worker: the ZIP with limits and repacking; safe XML and
                      the pretty-printed view; element names (transitional and Strict)
    docx_view.py, docx_outline.py   DOCX, worker: body, headers and footers as one line-numbered view; the outline
    docx_edit.py, docx_nearmiss.py, docx_new.py   DOCX, worker: find and replace; the closest text when
                      old_string is not found; new documents and appended paragraphs
    types.py          the converter contract: Converted, ConversionError, SandboxError and its subclasses
    sandbox.py        run_job: one converter in a fresh, locked-down worker; Limits, job slots (two at once)
    sandbox_job.py, sandbox_process.py, sandbox_protocol.py   the job directory and command line; running
                      one worker (deadline, output cap, process-group kill); the request and result frames
    sandbox_check.py  the six-step check behind ubique-hub --check and the startup log line
    worker.py         the worker process: lockdown, then the converter
    lockdown.py, lockdown_landlock.py, lockdown_seccomp.py, lockdown_paths.py   Landlock, seccomp and
                      rlimits, applied before any input is read; the paths the worker may read
    selftest.py       converters that test the sandbox itself (and one working call per library)
  proc_handles.py     the handle map (HandleStore): PID / search sessionId -> device and agent boot ID
  proc_route.py       routing for session tools (deviceId, else the handle map, else the one-online-device rule), restart handling
  proc_format.py      process tools: reply formatting
  search_format.py    search tools: argument mapping, match counting, reply formatting
  tools/__init__.py   the @tool registry, ToolCall, ToolSpec; reference.json holds names/descriptions/schemas
  tools/devices.py    list_devices
  tools/files.py      read_file, read_multiple_files, write_file, edit_block, create_directory,
                      list_directory, move_file, get_file_info
  tools/processes.py  start_process, interact_with_process, read_process_output, force_terminate,
                      list_sessions, list_processes, kill_process
  tools/search.py     start_search, get_more_search_results, stop_search, list_searches
  tools/admin.py      get_config, set_config_value, get_recent_tool_calls, get_usage_stats, shutdown
scripts/dev-run.sh                  run the hub in the foreground for live checks
deploy/                             ubique-hub.service, hub.example.toml, devices.example.yaml (not installed),
                                    INSTALL.md (the install, upgrade and add-a-device recipe)
tests/                              conftest.py (shared fixtures) and one or more test files per module
```

Documents: images, PDF (read), Excel and DOCX through the file tools, and write_pdf as a
tool of its own. .xls is refused for good.

## State directory

`state_dir` (systemd's `StateDirectory=ubique-hub` when installed; a new temporary directory for
`dev-run.sh`) is created mode 0700. The hub process is the only writer of everything in it:

| File | Owner module | What it holds |
|---|---|---|
| `audit.sqlite3` (+ `-wal`, `-shm`) | audit.py | One row per tool call: time, tool, device, arguments, output, duration, ok. Mode 0600, WAL. Arguments and output are redacted before they are written; argument strings are cut at 1,000 characters (arguments over 8,000 are kept as cut text) and outputs at 4,000, with a marker. Rows older than 30 days are deleted when the log opens and then once a day, checked as calls are recorded. |
| `handles.sqlite3` | proc_handles.py | The handle map: for each process PID and search sessionId, the device and agent boot ID, the program name for list_sessions (taken from the redacted command, never the command line), plus search match tallies. Mode 0600. Every operation opens the file, so a new hub on the same state dir sees every handle. |
| `runtime-config.json` | runtime_config.py | Only the hub settings Claude changed with set_config_value. Mode 0600; absent until something changes. |

A damaged `audit.sqlite3` or `runtime-config.json` stops startup with a message naming the file.

## Commands

```sh
cd <checkout>/hub
uv run pytest                                  # all tests; needs Go (builds the agent if agent/bin is stale)
uv run pytest tests/test_contract.py           # the interface contract, one case per tool
<checkout>/tools/crap-py/crap-py             # CRAP per function; exits 1 if any reaches 10 or the tests fail
<checkout>/tools/crap-py/crap-py src/ubique_hub/tools/files.py -- tests/test_files_read.py   # a subset
UBIQUE_TEST_AGENT=/path/to/ubique-agent uv run pytest   # test against a given agent build (e.g. the installed version)
```

The tests run a fresh agent build when `agent/bin` is older than the agent sources. `UBIQUE_TEST_AGENT`
pins another binary. To check that the hub still works with the installed agent, point it at
`~/.local/bin/ubique-agent`; the tests start their own copy on an ephemeral port and leave the service alone.

Dev run, in the foreground as the current user (never port 3490, the installed hub's port):

```sh
hub/scripts/dev-run.sh --port 3499 --devices ~/hub-dev/devices.yaml --credentials-dir ~/hub-dev/creds
hub/scripts/dev-run.sh --port 3499 --devices ... --credentials-dir ... --check   # validate, check the sandbox, exit
uv run python -m ubique_hub.documents.sandbox_check   # the document sandbox's six checks alone
```

The credentials directory holds `hub_secret` and one token file per device, named as the device's
`credential` in devices.yaml. Clients must send `X-Ubique-Hub-Secret: <hub_secret>`; anything else gets
403.

## Credentials

The hub checks every credential file when it loads it (`credentials.read_credential`):

- **Access:** nobody but the file's owner and the hub's own user (`credentials.access_problem`). For a
  plain file that means no group or other mode bits (0600 or 0400). A file with an access list (ACL) is
  judged by the list, because its group mode bits then hold the list's mask: `LoadCredential=` hands the
  service root's 0400 file plus a read entry for the service's user, which `stat` shows as 0440 and the
  hub accepts. An entry that lets in another user, a group or everyone else is refused.
- **Content:** at least 32 characters (the agent's own minimum) of visible ASCII, after surrounding
  whitespace is stripped. No spaces, tabs, control characters or non-ASCII bytes: the value goes in an
  HTTP header.

A bad file stops startup (exit 2) with a message that names the file and the problem, never its content.

The hub secret and every device token are then kept by value in `HubContext.secrets`, a `SecretFilter`.
The pipeline replaces any occurrence of them, plain or JSON-escaped, with `[hidden Ubique credential]`.
That covers every reply and error, the audited arguments and result, and the traceback it logs for a
hub bug. So a tool that happens to print a token (`cat` of a token file) shows the marker instead. The
audit's own redaction looks for secret shapes, and a bare 64-character hex token has none; the filter
closes that for the credentials the hub holds.

A request that gets no HTTP reply never quotes the HTTP library's message, which can contain a header
value. `agent_client.transport_reason` picks a fixed reason from the errno underneath or the exception
type, so `DeviceOffline`, the registry, list_devices, the log and the audit only see text such as
`cannot reach 100.64.0.1:47331 (connection refused)`. Other reasons are host unreachable, connection
reset, `the connection closed without a valid HTTP reply` and `the hub could not send a valid HTTP
request`.

`--check` builds the whole hub without serving: it opens (or creates) `audit.sqlite3` in the state
directory it is given and purges rows older than 30 days. Run it with a temporary `--state-dir`, never
against the live StateDirectory while the service runs. It then runs the document sandbox's own check
(`documents.sandbox_check`: a job runs locked down, no TCP, no programs or child processes, markdown
and WeasyPrint render, credentials, state and other jobs cannot be opened; each denial passes only with
the lockdown's own error, EPERM or EACCES; about 1.5 s). Success prints
`ubique-hub: configuration OK: 1 device (vps); document sandbox OK (6 checks passed)`. A failed sandbox
check exits 1 and prints each failed check with its detail (an unavailable sandbox names the lockdown
step); exit 2 stays "cannot start". The sandbox only behaves as it will in production when the check
runs under the unit's conditions (`deploy/INSTALL.md`, step 6).

A normal start never waits for the sandbox and never refuses to serve without it: files, search and
processes work, and every document job fails closed on its own. Once the hub serves, the same check runs
as a background task in its event loop (subprocess jobs, one at a time, so the loop never blocks; about
1.5 s of one CPU and one of the two job slots) and logs one line: `document sandbox available: 6 of 6
checks passed in 1.5 s`, or a WARNING `document sandbox not available: ... first "<check>": <detail>`. An
unavailable sandbox also logs sandbox.py's own `document sandbox not available: lockdown step <step>
failed` error for each job. Shutting down while it runs cancels it; the sandbox kills the worker and
removes its job directory.

## Writing a tool

Each tool module owns its tools, its helper modules and its tests; the shared core does not change.

### Register

```python
from ubique_hub.tools import ToolCall, tool

@tool("get_file_info")
async def get_file_info(call: ToolCall) -> str:
    info = await call.client.fs_stat(call.budget, path=call.arguments["path"])
    return render_info(info)
```

- The name must be in `tools/reference.json`. The description and input schema come from there. The
  schema follows Desktop Commander's; keep names, parameters, types, defaults and required lists as they
  are, so clients written for it keep working. The description is Ubique's own text: write it from what
  the tool does here, and edit it in that file, not in code. The contract test checks the schema and that
  every tool describes deviceId.
- server.py imports `tools.devices`, `tools.files`, `tools.search`, `tools.processes`, `tools.admin` and
  `documents.pdf_write` (write_pdf); the decorator registers a tool when its module is imported.
- Arguments are validated against the schema before your handler runs (types, required, no extra
  keys). Defaults in the schema are not filled in: use `call.arguments.get("depth", 2)`.

### What a handler gets: `ToolCall`

| Field | |
|---|---|
| `call.arguments` | Claude's arguments, validated; `deviceId` removed for device tools |
| `call.device` | the resolved `Device` (id, name, os, address, port); None for hub tools |
| `call.client` | that device's `AgentClient` (device tools only) |
| `call.route_to(device)` | hub tools: report the device this call went to, once, so the audit names it |
| `call.budget` | this call's `Budget` |
| `call.hub.settings` | startup `Settings` (frozen); `settings.state_dir` for files a tool keeps |
| `call.hub.registry` | `Registry`: `statuses()`, `status(id)` (os, version, boot_id, env_captured, ...), `client(id)`, `await acquire(id_or_None)` |
| `call.hub.runtime` | `RuntimeConfig`: `get("fileReadLineLimit")`, `set(key, value)`, `as_dict()` |
| `call.hub.audit` | the audit log, for reading only: `await recent(CallQuery(limit, tool, device_id, since))` gives `CallPage(calls, matched)` (newest first), `await usage()` gives one `UsageRow` per tool and device (calls, failed, total_ms, max_ms, first, last) |

### Device tools and hub tools

A tool is a device tool when its reference schema has `deviceId` (all except list_devices). The
pipeline resolves the device (deviceId may be omitted only when exactly one device is
online), removes `deviceId` from the arguments and audits the call with that device.

Register `@tool(name, on_device=False)` for a tool that runs on the hub or picks its device itself. Then
`call.device` is None, `call.client` raises, and `deviceId` (if sent) stays in `call.arguments`. A hub
tool that works on a device resolves it and reports it:

```python
device = await call.hub.registry.acquire(call.arguments.get("deviceId") or handle_owner)  # the one-online-device rule if None
call.route_to(device)                                    # the audit records this device
client = call.hub.registry.client(device.id)
```

Hub tools today: four that run on the hub only (list_devices, set_config_value, get_recent_tool_calls,
get_usage_stats), and six session tools that route by the handle map before the one-online-device rule
(interact_with_process, read_process_output, force_terminate, kill_process, get_more_search_results,
stop_search; see proc_route.py). The server's instructions and list_devices' guidance tell Claude so: a
pid or sessionId the hub started goes to its own device without deviceId, and everything else follows
the one-online-device rule.

### Calling the agent

`AgentClient` has one method per agent endpoint. Each takes the budget and the agent's JSON body as
keyword arguments, exactly as `agent/internal/server/handlers.go` defines them, and returns the reply
object:

```
policy(b)  shutdown(b)
fs_stat(b, path)  fs_list(b, path, depth)  fs_mkdir(b, path)  fs_move(b, source, destination, overwrite)
fs_read_text(b, path, offset, length)  fs_read_bytes(b, path, offset, length, hash)
fs_write(b, path, content | data, mode, ifMatch)  fs_edit_text(b, path, old, new, expected, ifMatch)
search_start(b, path, pattern, searchType, ..., wait_ms)  search_results(b, sessionId, offset, length)
search_stop(b, sessionId)  search_list(b)
proc_start(b, command, shell, cwd, wait_ms, length, prompts)
proc_input(b, pid, bootId, input, wait_ms, wait_for_prompt, prompts, length)
proc_output(b, pid, bootId, offset, length, wait_ms)  proc_terminate(b, pid, bootId)  proc_sessions(b)
ps_list(b)  ps_kill(b, pid, tree)  fetch(b, url, maxBytes, timeout_ms)
```

Binary fields (`fs_write`'s `data`, `fs_read_bytes`'s reply `data`) are base64 strings, as Go encodes
`[]byte`. Text reads return lines without the final newline.

Every request carries `X-Ubique-Timeout-Ms` from the remaining budget, so the agent stops waiting
just before the call must answer. Process sessions belong to one agent boot: pass the `bootId` the
agent returned (the handle map keeps it) so a restarted agent answers `AgentRestarted` instead of
touching a reused PID.

### Budgets

- `call.budget.clamp_wait_ms(call.arguments.get("timeout_ms"), default_ms=3000,
  cap_ms=int(call.budget.wall_time_s * 1000))`: the wait to ask the agent for. It uses the default when
  timeout_ms is missing or not positive, caps it, and leaves 1 s of the wall time for the round trip.
  Ubique waits 3000 ms by default and honours longer waits up to the wall time (see proc_route.wait_ms).
- `truncate_text(text, call.budget.response_chars, "Call read_file with offset=1200 to continue.")`:
  trim your own output with a continuation hint that names the next call.
- The pipeline caps every reply (`cap_blocks`) with a generic note: results, tool errors, argument
  errors that quote huge input, and the unknown-tool reply.
- The wall time starts when the call arrives. It covers argument validation, finding the device
  (including the health re-check of a device that is not online) and the handler; the pipeline cancels
  all of it when the time runs out.
- `call.budget.remaining_s()` and `call.budget.ensure(reserve_s)` for loops that make several calls.
- The settings bound the budgets: `wall_time_s` at most 240 and `response_chars` 1,000 to 150,000
  (Claude's own limits are 240 s and about 150,000 characters).

### Errors

- Raise `ToolInputError("...")` (from `ubique_hub.errors`) for arguments you cannot use. The message is
  what Claude sees, so say what to change.
- Agent failures arrive as typed `AgentError` subclasses: `PolicyDenied`, `NotFound`, `PermissionDenied`,
  `Conflict`, `AlreadyExists`, `BinaryContent`, `NoMatch`, `CountMismatch`, `NoSession`,
  `TooManySessions`, `Unavailable`, `AgentTimeout`, `AgentRestarted`, `ProcessExited` (agent 0.2.0: a
  kill of a session that has ended), `DeviceDisabled`, `AgentAuthError`, `SourceNotAllowed`,
  `AgentBadRequest`, `AgentInternalError`, plus `DeviceOffline` (unreachable, with a fixed reason) and
  `AgentProtocolError` (a reply that makes no sense). Each has `.device_id`, `.code`, `.status`,
  `.agent_message` and `.result` (the partial result the agent sent with the error, such as the
  edit_text near miss). Let them propagate unless you add something; catch the specific class you handle.
- Do not catch `Exception` or `HubError` wholesale. Any non-HubError exception becomes "Internal hub error
  in <tool> (<type>)" for Claude and a traceback in the hub log.

### Output and audit

Return a string (one text block) or a list of `mcp_types` content blocks (`TextContent`,
`ImageContent(type="image", data=<base64>, mime_type=...)`). Record nothing yourself: the pipeline sends
one `CallRecord` per call to the audit log, with Claude's arguments, the result text (the capped reply)
and the duration. The hub's credentials are hidden in both (see Credentials).

The record's device is never caller text. It is the device tool's device, else the hub tool's
`route_to` device, else the deviceId Claude sent when it names an enrolled device. A deviceId that
names none is `pipeline.UNKNOWN_DEVICE` (`"(unknown deviceId)"`), and no deviceId is None. So a typo
cannot appear as a device in get_usage_stats.

The log redacts secrets before writing. Do not store Claude's arguments anywhere else in clear (the
handle map keeps only what routing needs).

### Tests

Test through MCP against the real temporary agent, in your own test files (`tests/test_files_read.py`,
`tests/test_processes.py`, ...), with unit tests for pure helpers on top:

```python
def test_get_file_info_counts_lines(hub, workspace):
    (workspace / "a.txt").write_text("one\ntwo\n")
    reply = hub.call("get_file_info", path=str(workspace / "a.txt"))
    assert not reply.is_error
    assert "lineCount: 2" in reply.text
```

- `hub` (session): a hub serving `real_agent` (device id "test"), shared by everyone. Do not change its
  state (runtime config, sessions you do not clean up); use `make_hub` for that.
- `workspace` (function): a fresh directory inside the agent's allowed directory.
- `real_agent` (session): `.workspace`, `.device_id`, `.url`, `.token_file`, `device_entry(**fields)`.
- `agent_binary` (session): the agent binary every fixture agent runs (`$UBIQUE_TEST_AGENT` or a build
  of `agent/`); compare against its `version` output, never a fixed version.
- `start_agent(id, allowed_sources=[...])` (session factory): another agent, e.g. for a two-device test or
  one you stop. `allowed_sources` without 127.0.0.1 makes an agent that answers every request from the
  hub with 403 source_not_allowed. Never shut down `real_agent`; use `start_agent` for shutdown tests. Every fixture agent gets SIGTERM
  when pytest dies, even killed with no teardown (`die_with_this_process`); start any other process
  that could outlive a test with `preexec_fn=die_with_this_process()` from pytest's main thread.
- `make_hub(*devices, tools=None, **settings)` (function factory): its own hub and state dir; devices
  are agents or devices.yaml entries such as `offline_device("mac1")`; settings override `Settings`
  fields, e.g. `wall_time_s=5` or `state_dir=...` (a second hub on the same state dir is a hub
  restart). `hub.context` is the live `HubContext`; `hub.poll_now()` polls at once.
- `hub.call(tool, **args)` returns `Reply(text, is_error, content)`; `reply.json()` parses the text.
  Inside `@pytest.mark.anyio` tests use `await hub.acall(...)`.
- `tests/test_enrollment.py` is the model for a device that sleeps (SIGSTOP and SIGCONT of a fixture
  agent: it answers nothing, then carries on with its sessions), one that refuses the hub (`allowed_sources`),
  and two devices with their own tokens (`agent.device_entry(_token_file=other.token_file)` makes the hub
  hold another device's token). Always send SIGCONT in a `finally`: the agent outlives the test.
- Helpers in other test files: `test_processes.restart(agent)` restarts a fixture agent on the same port
  with a new boot ID; `test_processes.recorded` (fixture) makes hubs created in the test audit into a
  list instead of SQLite (it records only, so get_recent_tool_calls and get_usage_stats do not work there).
- Parallel runs share this tree: use `workspace`/`tmp_path`, never fixed paths or ports.
- The contract test (`tests/test_contract.py`) fails for every reference tool not yet registered; a
  tool is done when its case passes.

## Writing a document format

A document format plugs into the file tools (read_file, read_multiple_files, write_file, edit_block,
get_file_info) by extension and media type. Four are built, each a worked example of something:

| Format | Operations | Look at it for |
|---|---|---|
| images (`images.py`, `images_convert.py`) | read | the smallest whole format: one converter, one checked image block |
| PDF (`pdf_read*.py`) | read; write and edit refused, pointing at write_pdf | paging by offset and length, images inside a text reply, a converter that plans for its time left |
| Excel (`excel*.py`) | read, write, edit (range mode), info | arguments checked before I/O, a package rewritten with every other part copied byte for byte, an info line |
| DOCX (`docx*.py`) | read, write, edit (find and replace in the XML) | edit_block's text contract on a document, with a near miss when old_string is not found |

write_pdf (`pdf_write*.py`) is a tool of its own, not a format, but uses the same sandbox and transfer.
The tests are `tests/test_documents_<format>*.py`.

They share a module layout. Copy it:

- `<format>.py` (hub): `FORMAT` and the handlers. It checks the arguments, loads the bytes, calls
  `run_job`, and writes the bytes back; nothing else.
- `<format>_args.py` (hub, when the arguments are more than offset and length): every argument checked
  and typed before any byte moves, each problem a `ToolInputError` saying what to change.
- `<format>_reply.py` (hub; PDF splits it into `pdf_read_result.py` and `pdf_read_reply.py`): the
  converter's result checked field by field, then the text Claude reads. Pure functions over JSON values.
- `<format>_convert.py` (worker): the converter functions `run_job` names, which may import their
  library at the top. Helpers it needs go in more `<format>_*.py` worker modules.
- A module both sides need (`pdf_read_layout.py`, `excel_refs.py`, `excel_typing.py`, `docx_markdown.py`)
  uses the standard library only, so that the hub and the worker count characters and read references the
  same way.

### Two halves, two processes

- **Hub side** (`documents/<format>.py`): runs in the hub process. It loads the bytes, asks the sandbox to
  convert them, checks the result and builds the reply. It moves bytes and formats text, and never
  imports pypdf, pypdfium2, lxml, openpyxl, Pillow, markdown or WeasyPrint, nor opens a user's file with
  zipfile. `tests/test_dependencies.py` imports the server and every tool in a fresh interpreter and
  fails if one of those libraries loaded.
- **Converter** (`documents/<format>_convert.py`): a plain function that runs only inside a sandbox
  worker, so its module may import its library at the top:

  ```python
  def render_image(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted: ...
  ```

  `inputs` and `Converted.files` are named bytes (names `[A-Za-z0-9._-]`, at most 64 characters, chosen
  by the hub, never a path from Claude); `params` and `Converted.data` are JSON values. It does no I/O
  outside its job directory (no network, no other files: the worker is locked down with Landlock,
  seccomp and rlimits before the converter module is even imported). Changing any file's mode, owner,
  times or extended attributes fails with EPERM inside the worker, even in the job directory: create a
  file with the mode it needs. The hub reads the result as hostile: a header (`Converted.data` as JSON
  with the file list) over 4 MiB or nested deeper than 32 levels, or a result from a worker that did
  not exit cleanly, is a crash (`SandboxCrashed`). A `ConversionError` message reaches Claude cut to
  2,000 characters, with unprintable characters other than newline and tab escaped.

The hub side calls it with `await run_job("<module>.<function>", inputs, params, call.budget)`
(`documents/sandbox.py`; module relative to `ubique_hub.documents`, e.g. `"images_convert.render_image"`).
The module is one name with no dots; modules named sandbox*, lockdown*, worker and types are refused, and
the function must be public and defined in that module.

### Inside the worker

- **Works:** the working directory and HOME are the job directory (the inputs are also on disk in
  `in/`), TMPDIR and `tempfile`, threads, the installed packages, system libraries and fonts. Locale
  C.UTF-8, TZ UTC.
- **Fails:** any network (socket creation is EPERM), any file outside the job directory and the read-only
  allowlist (EACCES, a `PermissionError`), /proc, /sys and /dev (even /dev/null), exec, fork and
  `subprocess` (EPERM), signals to other processes. stdout goes to stderr and stderr is discarded (its
  last 8 KiB are on `SandboxError.worker_stderr` for tests).
- **Limits** (`sandbox.Limits`): inputs 64 MiB in all, output (data as JSON plus files) 32 MiB, 768 MiB of
  address space (WeasyPrint and pdfium take about 300 MiB of it on a small document), 256 MiB per file
  written, 256 open files, CPU and wall time = what is left of the call minus 1 s, and two jobs at once
  across the whole hub. A job costs about 60 ms plus its library's import: WeasyPrint about 1 s, pypdf
  0.4 s, openpyxl 0.3 s, pdfium 0.2 s, markdown 0.15 s, Pillow and lxml about 0.1 s.
- **Debugging a denied access:** the hub log names the converter and the error, e.g.
  `document converter pdf_read_convert.f failed: PermissionError [EACCES]`, with frames but never the
  exception's message. To see the path, run the test under strace and look for EACCES and EPERM:

  ```sh
  T=$(mktemp); strace -f -qq -e trace=%file,%network,%process -e status=failed -o "$T" \
      uv run pytest -k yourtest; grep -E 'EACCES|EPERM' "$T"
  ```

  A public file a library genuinely needs (as `/etc/mime.types` was) is a Request to doc-sandbox for a
  `lockdown_paths` change. Never catch the error to work around it.
- **Coverage:** the converter runs in a subprocess, so `crap-py` sees no coverage from tests that go
  through `run_job`. Test your converter functions in-process as well (call them directly; a test may
  import the library), or keep worker-only functions at cyclomatic complexity 2 or less.
- **Examples and helpers:** `selftest.py`'s `library_*` converters show one working call per library;
  `tests/test_documents_sandbox.py` has a `jobs_dir` fixture and a `job()` helper for running a
  converter through the sandbox without a hub.

### Images a format returns

Any image that goes back to Claude (an image file, an image embedded in a PDF, a PDF page rendered
whole) follows the image format's rules, because Claude's API refuses an image over 8000 px on a side
even when the file is tiny:

- at most `images.MAX_SIDE` (1568 px) on its longer side, and
- within its share of the base64 budget: one image takes at most `images.IMAGE_MAX_BASE64` (75,000)
  characters, and several share `request.room`. Base64 is 4/3 of the bytes, so pass the worker
  `max_bytes = base64_room // 4 * 3`.

Do not write your own resizing. In the worker, reuse `documents/images_convert.py`:

- `render_image({"image": data}, {"max_bytes": n, "max_side": images.MAX_SIDE})` for image bytes you
  already have (PNG, JPEG, GIF, WebP): call it as a function inside your converter; it returns a
  `Converted` with the report and `files["image"]`, or raises ConversionError.
- `prepare(pil_image, max_side)` (upright, RGB or RGBA, at most max_side; it may scale the image you pass
  in place) then `fit(image, max_bytes)` (returns the bytes, `"JPEG"` or `"WEBP"`, and the size shown)
  for an image you made, e.g. a page rendered with pypdfium2. Render at a scale whose longer side is at
  most max_side to begin with. `pdf_read_convert.py` does both, for embedded images and whole pages.
- `check_pixels(width, height, decoded_size)` before decoding anything large (50 megapixels at most).

On the hub side, build every image block with `images.image_content(data, fmt, max_bytes)`: it checks
the size and that the bytes start like `fmt`, and raises SandboxError otherwise. If these do not fit your
format, send doc-core a Request instead of writing your own.

### Register

Each format module exports `FORMAT = Format(...)` (`documents/formats.py`), and `documents/catalog.py`
lists it in `FORMATS`. Two formats claiming one extension or media type fail at import.

```python
FORMAT = Format(
    kind="image",                                   # the name Claude sees
    extensions=frozenset({".png", ".jpg", ...}),    # lower case, with the dot
    media_types=frozenset({"image/png", ...}),      # for read_file with isUrl
    read=read_image,                                # None: refused (see refusals)
    write=None, edit=None, info=None,
    read_options=frozenset(),                       # which of sheet, range, options read_file accepts
    edit_options=frozenset(),                       # which of range, content, options edit_block accepts
    refusals={"write": IMAGE_CHANGE, "edit": IMAGE_CHANGE},   # message for an operation set to None
    multi_room=IMAGE_MAX_BASE64 + LINE_RESERVE,     # most characters one file wants in read_multiple_files
)
```

- A path with no registered extension is text and never reaches a format. A text file still rejects
  sheet, range and options (read_file) and range, content and options (edit_block), with the messages in
  `files_common` (`DOCUMENT_ARGUMENTS`, `EDIT_MODES`); update them when a format starts taking one.
- An operation set to None is refused with `refusals[op]` (a message with `{tool}`, `{path}`, `{kind}`, or a
  function of `(tool, path)`), else "does not support". Images refuse write and edit (text would replace
  the image), PDF refuses them with a pointer to write_pdf (`pdf_read.write_refusal`, `edit_refusal`), and
  `catalog.XLS` refuses everything for good.
- The dispatcher checks `read_options` / `edit_options` before calling the handler, and before any I/O: a
  parameter the format does not use is an error naming it ("read_file's sheet parameter does not apply to
  image files"). Today Excel takes sheet, range and options in read_file and range and content in
  edit_block; DOCX takes options in read_file (`{"from": N}`); nothing takes edit_block's options.
- A format's own options are checked by the format (`excel_args`, `docx.py`), which names the keys it
  takes when it gets another.

### Handlers (hub side)

```python
async def read(call, source, request) -> list[ContentBlock]    # read_file, read_multiple_files
async def write(call, path, content, mode) -> str              # write_file; mode "rewrite" or "append"
async def edit(call, path, arguments) -> str                   # edit_block; arguments as Claude sent them
async def info(call, path, stat) -> list[str]                  # get_file_info: extra "key: value" lines
```

- `source` (`transfer.Source`): `source.name` (the path or URL as Claude gave it), `source.is_url`, and
  `await source.load(max_bytes=...)`, which returns a `Document(name, data, sha256, media_type)`. A file
  is read from the device with `fs/read_bytes` (`FileSource`); a URL was already fetched on the device
  (`UrlSource`). Check your arguments before `load()`, so a bad call costs no transfer.
- `request` (`formats.ReadRequest`): `tool` ("read_file" or "read_multiple_files", for messages),
  `arguments` (read_file's, without defaults filled in; empty for read_multiple_files) and `room`: the
  characters your blocks may take in all, base64 included. read_file gives the whole response budget;
  read_multiple_files gives each document a share (small text files keep what they need, a document asks
  for `multi_room` or, if None, everything) and then gives the text files what the documents left.
- Changing a file: `document = await transfer.read_document(call, path)`, convert, then
  `await transfer.write_document(call, path, new_bytes, if_match=document.sha256)`. If the file changed in
  between, nothing is written and Claude is told to read it again. `if_match=transfer.IF_ABSENT` creates a
  file only if none exists; no `if_match` overwrites.
- Size: `transfer.MAX_DOCUMENT_BYTES` (16 MiB) per document, checked with `fs/stat` before any bytes move
  (the reasoning is in transfer.py). Pass a smaller `max_bytes` to `load()` or `read_document()` if your
  format needs one. Every load and write-back in transfer takes room (room.py) first; with none left the
  call is refused with a busy message. The pipeline opens a room scope for every call. Code that calls
  transfer outside a tool call (a unit test with a fake call) must wrap it in `with room.scope():`.
- Room: work out what your reply needs around the content (header lines, three copies of a long name)
  before loading anything, and refuse with a message naming the characters needed when `request.room` is
  too small (each format has a `NO_ROOM`). Pass the converter the room left for content, so it stops
  where the reply would no longer fit.
- Time: a converter whose work grows with the document can take the seconds it may plan for in its
  params and stop with a note rather than be killed at the deadline. PDF does this
  (`pdf_read.conversion_time`: the call's time left, less the sandbox's 1 s and a margin).
- Writing back: Excel and DOCX rewrite only the package parts they changed and copy every other part byte
  for byte, so charts, images, macros and anything they do not understand survive. A file written where
  the format found none is written with `IF_ABSENT` (an Excel .xlsx rewrite reads nothing and replaces
  whatever is there, like a text file). Replacing a file is refused where rewriting would lose content: a
  DOCX whose Application property is not Ubique, and a .xlsm that holds macros or cannot be opened to
  rule them out.
- `info`: Excel adds a `sheets:` line. When the workbook cannot be read, the handler returns
  `sheets: not available (<reason>)` so get_file_info still gives the plain file facts.
- Trust nothing the worker returns: it parsed a hostile file. Check the shape of `Converted.data`, the
  names and sizes of `Converted.files`, and that bytes are what they claim, in your `_reply` module
  (`images.check_result`, `pdf_read_result.parse`, `excel_reply.check_*`, `docx_reply.check_*`). Anything
  unexpected is a `SandboxError`.
- write_pdf is a separate tool, not a format: `@tool("write_pdf")` in `documents/pdf_write.py`, imported
  by `server.py`. write_file and edit_block on a PDF point at it (`pdf_read.write_pdf_note`). Its images
  are loaded through the agent on the hub side first (`pdf_write_assets`), only those the caller's
  markdown names (`pdf_write_reply.needs`), and its WeasyPrint `url_fetcher` serves only those bytes
  (`pdf_write_convert.job_fetcher`).

### Limits and errors

- Every call: the wall time (`wall_time_s`: 60 s by default) and 100,000
  characters (base64 included); the pipeline cuts anything over the budget
  (`cap_blocks` drops a whole image), so fit your blocks into `request.room` yourself. Images take at most
  75,000 base64 characters (about 56 KB of image) and fewer when the room is smaller.
- Raise `ConversionError("...")` in the converter for an expected failure (damaged file, unsupported
  feature). Its message reaches Claude unchanged: write it without the file name (images says
  "it is not a readable PNG, JPEG, GIF or WebP image (...)"), and let the hub side add the name
  (`FileToolError(f"Cannot show {name} on device {device}: {e}")`; the other formats say "Cannot read",
  "Cannot write" or "Cannot change", e.g. through `excel.convert`). Never put document content in a
  message or a log line.
- A ConversionError message is cut at 2,000 characters. Any other converter exception, a timeout, a
  memory or output limit (MemoryError and EFBIG are reported as limits), a busy hub or an unavailable
  sandbox arrives as a `SandboxError` subclass with a fixed message; the hub's log gets the exception type
  and up to 25 frames, never its message, which could quote the document.
- `UnsupportedFormat`, `FileToolError`, `ConversionError`, `SandboxError` and the agent's file errors are
  per-file in read_multiple_files (`files_documents.PER_FILE_ERRORS`): the file's section shows the error
  and the others still read.
- The audit log and the logs hold a marker for each image block (`[image/png image, N base64
  characters]`), never the base64.

### Tests and fixtures

- Through MCP against the real agent and the real sandbox: `hub.call("read_file", path=...)`, with
  `reply.images` giving each image block as `(mime_type, bytes)`. `make_hub(real_agent, response_chars=8000)`
  for a small budget.
- Fixtures in `tests/fixtures/<format>/` (`images`, `pdf`, `pdf_write`, `excel`, `docx`), at most about
  100 KB each, no personal data, and that directory's README saying how each file was made (a
  `make_*.py` or `build_fixtures.py` beside it regenerates them). Prefer at least one file not produced by
  the library under test: the images come from ffmpeg, the PDFs from Ghostscript or written byte by byte,
  `excel/handmade.xlsx` and `docx/report.docx` are XML parts written by hand and zipped.
  Hostile files (bombs, huge pages, thousands of pages) are made at test time, not stored.
  `put_fixture(workspace, "images/testcard.png", "x.png")` copies one into the agent's workspace;
  `fixture_bytes(...)` reads it.
- `probe_tool(handler)` serves your own coroutine as a tool for `make_hub(..., tools=...)`, to run
  `transfer` or a handler inside a real call (`tests/test_documents_transfer.py`).
- `serve_routes({"/path": (status, content_type, body)})` serves bytes over HTTP on 127.0.0.1 for isUrl
  reads; `png_bytes(width, height, noise=..., alpha=..., declared=...)` writes PNGs without a library.
  `serve_routes` also takes a list of answers per path (given in turn, the last repeating) and a
  `served` Counter. `hub.submit(coroutine)` runs a coroutine in the hub's event loop and returns a
  future you can cancel.
- Unit-test the converter by calling it directly (`tests/test_documents_images_convert.py`): the test
  process may import the library, only the hub process may not.
- Run the CRAP checker on your files: `<checkout>/tools/crap-py/crap-py src/ubique_hub/documents/<yours>.py
  -- tests/test_documents_<yours>*.py`.

## Deploying

`deploy/ubique-hub.service` uses DynamicUser, StateDirectory=ubique-hub and LoadCredential for `hub_secret`
and each device token from `/etc/ubique-hub/`, with systemd's sandboxing options.

`deploy/INSTALL.md` is the recipe:

1. The build user builds a wheel (`uv build`) and exports the locked runtime requirements with hashes
   (`uv export --frozen --no-dev --no-emit-project`).
2. Root makes `/opt/ubique-hub/venv` with `/usr/bin/python3.12 -m venv` (ProtectHome hides `/home`). It
   installs the requirements with the venv's own pip (`--require-hashes --only-binary :all:`), then the
   wheel with `--no-deps`. Root needs no uv.
3. The `.example` files are copied to `/etc/ubique-hub/hub.toml` and `devices.yaml`, and the
   credentials go in as root:root 0600.
4. `--check` runs with a temporary `--state-dir` before the unit starts (exit status 0 all good, 1 the
   document sandbox failed, 2 the configuration is wrong), and so does the sandbox check under the
   unit's restrictions.
5. An upgrade keeps a copy of the venv, installs and checks in one block that stops at the first
   failure, and restarts the service only when every check passed.
