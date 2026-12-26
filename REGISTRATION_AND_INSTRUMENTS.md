# KiCAD-MCP-Server — Registration, Instruments & Client Tuning

This document covers, for `/home/timur/VSCodeProj/KicadMCP`:

1. where everything lives (paths & processes),
2. how a tool is registered end-to-end (the five layers you must touch),
3. how to use the **instruments** — the shared batch options and the unified
   `query_design` / `check_design_parity` / `run_design_audit`,
4. the live-session resolver (`process_probe`) and how to verify it,
5. how to register and **tune** the server in **GigaCode** and **SourceCraft**,
6. verification and restart notes.

---

## 1. Paths & processes

| Thing | Path / value |
|---|---|
| Server root | `/home/timur/VSCodeProj/KicadMCP` |
| Server entry point | `python/mcp_server.py` |
| Python interpreter (venv) | `/home/timur/VSCodeProj/.venv/bin/python` (Python 3.14, has `kipy`, `pcbnew`) |
| Tool schemas (MCP surface) | `python/schemas/tool_schemas_mcp.json` |
| Tool schemas (JSON-RPC surface) | `python/schemas/tool_schemas.py` |
| Tool categories | `python/schemas/tool_categories.json` |
| Command routing / classification | `python/kicad_interface.py` |
| Live session cache | `~/.kicad-mcp/session.json` |
| KiCad IPC socket (Linux) | `ipc:///tmp/kicad/api.sock` |
| GigaCode MCP config | `~/.config/Code/User/globalStorage/gigacode.gigacode-vscode/settings/mcp_settings.json` |
| SourceCraft MCP config | `~/.config/Code/User/globalStorage/yandex-cloud.sourcecraft-code-assist/settings/mcp_settings.json` |

KiCad 10.0.9's **project manager** hosts `api.sock` but does **not** implement
`GetOpenDocuments`, so `kipy.get_open_documents()` raises
`no handler available for request of type kiapi.common.commands.GetOpenDocuments`.
That is why the server resolves the active project from the OS (see §4).

---

## 2. How a tool is registered (the five layers)

Adding a tool requires all of these; miss one and it silently does not appear or
fails a guard test.

### 2.1 Command handler + route
Implement the method (a `commands/*.py` module is conventional) and wire it into
`command_routes` in `python/kicad_interface.py`:

```python
# python/kicad_interface.py — inside KiCADInterface.__init__
self.query_design_commands = QueryDesignCommands(self.board, self)
...
self.command_routes = {
    ...
    "get_pads": self.component_commands.get_pads,
    "query_design": self.query_design_commands.query_design,
    "check_design_parity": self.query_design_commands.check_design_parity,
    "run_design_audit": self.query_design_commands.run_design_audit,
}
```

If the handler holds a board reference, also refresh it in
`_update_command_handlers()` (guard it, because some tests build the interface
with `__new__`):

```python
if getattr(self, "query_design_commands", None) is not None:
    self.query_design_commands.board = self.board
```

### 2.2 Schemas (both surfaces)
Add an entry to **both**:

- `python/schemas/tool_schemas_mcp.json` — what the MCP server serves
  (`mcp_server.py` reads it).
- `python/schemas/tool_schemas.py` — what the standalone JSON-RPC path's
  `tools/list` returns.

`additionalProperties: false` is used, so every accepted key must be declared.

### 2.3 Category map
Add the tool name to a category in `python/schemas/tool_categories.json`
(used by `list_tool_categories` / toolboxes):

```json
"get_pads",
"query_design",
"check_design_parity",
"run_design_audit",
"get_net_pads",
```

### 2.4 Operating-mode allow-list
If the tool is read-only, add it to the read set in
`python/operating_mode.py` so `readonly`/`manufacturing` modes permit it.

### 2.5 Board-guard classification
`tests/test_ipc_live_board_guard.py::test_every_board_command_is_ipc_capable_or_guarded`
requires every route to be classified. A board **read** with no IPC route goes
into `_BOARD_READS_WITHOUT_IPC` (a board **edit** goes into
`_BOARD_EDITS_WITHOUT_IPC`):

```python
_BOARD_READS_WITHOUT_IPC = {
    ...
    "check_design_parity",
    ...
    "query_design",
    "query_zones",
    "run_design_audit",
    "run_drc",
}
```

> Guard tests that will catch mistakes: `test_schema_param_names.py`
> (every declared param must be read by the handler — including via a callee
> such as `batch_query.apply_query`), `test_ipc_live_board_guard.py`,
> `test_ts_tool_registry.py`.

---

## 3. Instruments

### 3.1 Shared batch options (`python/commands/batch_query.py`)
Every instrument below accepts the same options, applied in this order:
**filter → sort → unique → select → limit/count**.

| Option | Meaning |
|---|---|
| `filter` | `{referencePrefix, referencePattern, libId, value, footprint}` (prefix = startswith, pattern = glob, others = case-insensitive substring) |
| `select` / `fields` | field projection — return only these keys ("only coords", "only references") |
| `sortBy` | field name (`position` sorts by x then y) |
| `descending` | reverse |
| `unique` / `uniqueBy` | **make unique by some key**: a field, a list of fields, or `true` for whole-row |
| `limit` | slice |
| `countOnly` | return only the count |

### 3.2 PCB component / pad queries (updated)
`get_component_list`, `get_pads`, `get_component_pads` now expose all of the
above. `get_pads` / `get_component_pads` accept **glob refs** and collapse the
per-layer duplicates of one physical pad.

```jsonc
// only the coordinates of every capacitor, sorted
{ "tool": "get_component_list",
  "args": { "filter": {"referencePrefix": "C"}, "select": ["reference", "position"], "sortBy": "reference" } }

// explode a whole class to unique pads
{ "tool": "get_pads",
  "args": { "refs": ["C*"], "unique": true, "select": ["reference", "number", "position"] } }

// count only
{ "tool": "get_pads", "args": { "refs": ["R*"], "countOnly": true } }
```

### 3.3 Unified `query_design` (`python/commands/query_design.py`)
One instrument across the design. `scope` selects what to list:

`pcb_components`, `pcb_pads`, `pcb_nets`, `sch_components`, `sch_nets`,
`sch_labels`, `erc`, `drc`, `erc_drc`.

Domain-aware defaults: pads dedupe by `reference+number+position`, nets by
`name`, violations by `type+severity+description` (with an occurrence `count`).

```jsonc
{ "tool": "query_design", "args": { "scope": "pcb_nets", "sortBy": "padCount",
  "descending": true, "limit": 5, "select": ["name","padCount","trackCount","viaCount"] } }

{ "tool": "query_design", "args": { "scope": "erc",
  "schematicPath": "/home/timur/Документы/KiCAD/RFMeasurer/RFMeasurer.kicad_sch" } }
```

Invalid `select` / `sortBy` / `uniqueBy` return a clear validation error, not a
silent no-op.

### 3.4 Parity & audit (Phase 3)
```jsonc
{ "tool": "check_design_parity",
  "args": { "schematicPath": ".../RFMeasurer.kicad_sch", "boardPath": ".../RFMeasurer.kicad_pcb" } }
// -> unplacedFootprints, extraFootprints, valueMismatches, missingNets, counts

{ "tool": "run_design_audit",
  "args": { "schematicPath": ".../RFMeasurer.kicad_sch", "boardPath": ".../RFMeasurer.kicad_pcb" } }
// -> { summary: { ercViolations, drcViolations, unplacedFootprints, valueMismatches, missingNets, ok }, erc, drc, parity }
```

`check_design_parity` loads `boardPath` when given (else the loaded board) and
ignores `#PWR*`/`#FLG*` schematic symbols.

---

## 4. Live-session resolution (`python/kicad_api/process_probe.py`)

Because `GetOpenDocuments` is unavailable on KiCad 10.0.9, the server falls back
to the OS:

- `/proc/<pid>/comm` — which KiCad binary runs (`kicad`/`eeschema`/`pcbnew`)
- `/proc/<pid>/cmdline` — explicit `.kicad_pro`/`.kicad_sch`/`.kicad_pcb` args (checked before `cwd`)
- `/proc/<pid>/cwd` — start directory
- `~<name>.lck` — a file an editor holds open

The `.lck` body is JSON `{"hostname","username"}` (no PID), so a lock counts as
live only while a matching KiCad process is running — crash leftovers are
ignored. Editors outrank the project manager; `rootSchematic` is reported
separately from active sub-sheets.

Wiring: [`IPCBackend.get_open_board_path()`](python/kicad_api/ipc_backend.py) and
`get_open_schematics()` consult kipy first and fall back to the probe **only on
the "no handler" exception** (never on a valid empty result, never when
disconnected — this keeps unit tests from leaking the real GUI).

Verify it live:

```bash
/home/timur/VSCodeProj/.venv/bin/python - <<'PY'
import sys, json; sys.path.insert(0, "/home/timur/VSCodeProj/KicadMCP/python")
from kicad_api import process_probe as pp
print(json.dumps(pp.detect_open_documents(), ensure_ascii=False, indent=2))
PY
```

Expected on this machine:

```json
{ "projectDir": "/home/timur/Документы/KiCAD/RFMeasurer",
  "openBoard": "/home/timur/Документы/KiCAD/RFMeasurer/RFMeasurer.kicad_pcb",
  "openSchematics": ["/home/timur/Документы/KiCAD/RFMeasurer/RFMeasurer.kicad_sch"],
  "rootSchematic": "/home/timur/Документы/KiCAD/RFMeasurer/RFMeasurer.kicad_sch",
  "source": "proc" }
```

---

## 5. Registering & tuning in GigaCode and SourceCraft

Both clients store MCP servers as a `mcpServers` map. Edit the file, save, then
**restart the MCP server** from the client's MCP panel (a running session keeps
the old code/tool list).

### 5.1 GigaCode
File: `~/.config/Code/User/globalStorage/gigacode.gigacode-vscode/settings/mcp_settings.json`

### 5.2 SourceCraft Code Assist
File: `~/.config/Code/User/globalStorage/yandex-cloud.sourcecraft-code-assist/settings/mcp_settings.json`

### 5.3 The `kicad` entry (identical in both)

```json
"kicad": {
  "disabled": false,
  "timeout": 120,
  "alwaysAllow": [ "get_pads", "query_design", "check_design_parity", "run_design_audit", "..." ],
  "disabledTools": [],
  "type": "stdio",
  "command": "/home/timur/VSCodeProj/.venv/bin/python",
  "args": [ "/home/timur/VSCodeProj/KicadMCP/python/mcp_server.py" ],
  "cwd": "/home/timur/VSCodeProj/KicadMCP",
  "env": {
    "KICAD_MCP_TOOLBOXES": "all",
    "KICAD_MCP_COMMAND_TIMEOUT_MS": "180000",
    "KICAD_ALLOW_OPEN_SCHEMATIC_EDITS": "true",
    "KICAD_MCP_OPEN_SCHEMATIC_WARNING": "false"
  }
}
```

### 5.4 Tuning knobs

| Knob | Effect / recommendation |
|---|---|
| `timeout` | Per-call client timeout (s). 120 is fine; raise to 300 for `autoroute` / `export_3d_cli`. |
| `alwaysAllow` | Tools that skip the per-call approval prompt. Add the read instruments (`get_*`, `query_design`, `check_design_parity`, `run_design_audit`, `list_*`, `summarize_*`) for a smoother flow; keep board **edits** gated. |
| `disabledTools` | Hide specific tools without disabling the server. |
| `env.KICAD_MCP_TOOLBOXES` | `all` exposes every toolbox; restrict to shrink the tool list. |
| `env.KICAD_MCP_COMMAND_TIMEOUT_MS` | Server-side command timeout (ms). Raise for long exports/autoroute. |
| `env.KICAD_ALLOW_OPEN_SCHEMATIC_EDITS` | `true` (default): edit a schematic KiCad has open and warn to reload. `false`: refuse while open. |
| `env.KICAD_MCP_OPEN_SCHEMATIC_WARNING` | `false` suppresses the "reload in KiCad" warning for open-schematic edits. |
| `env.KICAD_API_SOCKET` | Override the IPC socket (default `ipc:///tmp/kicad/api.sock`). |
| `env.KICAD_MCP_SESSION_FILE` | Override the session cache path (default `~/.kicad-mcp/session.json`). |

> When you add a new tool, append its name to `alwaysAllow` in **both** files if
> you want it auto-approved.

---

## 6. Verification

```bash
cd /home/timur/VSCodeProj/KicadMCP
VP=/home/timur/VSCodeProj/.venv/bin/python

# Schemas parse + modules compile
$VP -c "import json; json.load(open('python/schemas/tool_schemas_mcp.json')); print('ok')"
$VP -m py_compile python/commands/batch_query.py python/commands/query_design.py \
                   python/kicad_api/process_probe.py python/kicad_api/ipc_backend.py

# The guard + instrument test set
$VP -m pytest tests/test_schema_param_names.py tests/test_ipc_live_board_guard.py \
  tests/test_schematic_open_guard.py tests/test_get_component_list_region.py \
  tests/test_ipc_pad_tools.py tests/test_schematic_batch.py -o addopts="" -q

# Confirm the served surface includes the new tools
$VP scripts/compare_mcp_surface.py --python-only
```

After editing server code or schemas, **restart the MCP server** in GigaCode and
SourceCraft so the running session picks up the new tools and options.
