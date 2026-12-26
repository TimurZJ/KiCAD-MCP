#!/usr/bin/env python3
"""Compare the TypeScript and Python MCP servers surface by surface.

Boots each server over stdio, asks for its tools, resources and prompts, and
reports every difference. Also compares the tool list under
``KICAD_MCP_OPERATING_MODE=readonly`` and ``=manufacturing``, and compares one
rendered resource read and one rendered prompt so text drift shows up too.

Usage:
    python scripts/compare_mcp_surface.py            # TS (dist/) vs Python, if built
    python scripts/compare_mcp_surface.py --python-only   # sanity-check Python alone

The TypeScript front end is retired. When its build (``dist/index.js``) is not
present, only the Python surface is checked and the script exits 0.

Exit code 0 when the surfaces checked match, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
VENV_PYTHON = Path("/home/timur/VSCodeProj/.venv/bin/python")
PROTOCOL = "2025-06-18"

TS_CMD = ["node", str(ROOT / "dist" / "index.js")]
PY_CMD = [str(VENV_PYTHON), str(ROOT / "python" / "mcp_server.py")]


def _session(cmd: List[str], env_extra: Dict[str, str], requests: List[Dict[str, Any]],
             timeout: float = 180.0) -> Dict[Any, Dict[str, Any]]:
    """Run one MCP session and return {id: response}."""
    env = dict(os.environ)
    env.update(env_extra)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=str(ROOT),
        env=env,
        text=True,
        bufsize=1,
    )
    assert proc.stdin and proc.stdout
    for request in requests:
        proc.stdin.write(json.dumps(request) + "\n")
        proc.stdin.flush()

    wanted = {request.get("id") for request in requests if request.get("id") is not None}
    answers: Dict[Any, Dict[str, Any]] = {}
    deadline = time.time() + timeout
    try:
        while wanted - set(answers) and time.time() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if message.get("id") in wanted:
                answers[message["id"]] = message
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    return answers


def _handshake() -> List[Dict[str, Any]]:
    return [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": PROTOCOL, "capabilities": {},
                    "clientInfo": {"name": "surface-compare", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
    ]


def _surface(cmd: List[str], env_extra: Dict[str, str]) -> Dict[str, Any]:
    requests = _handshake() + [
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}},
        {"jsonrpc": "2.0", "id": 4, "method": "prompts/list", "params": {}},
        {"jsonrpc": "2.0", "id": 5, "method": "resources/read",
         "params": {"uri": "kicad://board/info"}},
        {"jsonrpc": "2.0", "id": 6, "method": "prompts/get",
         "params": {"name": "component_selection", "arguments": {"requirements": "3v3 LDO"}}},
    ]
    answers = _session(cmd, env_extra, requests)
    result: Dict[str, Any] = {"raw": answers}
    for key, request_id in (("tools", 2), ("resources", 3), ("prompts", 4),
                            ("resource_read", 5), ("prompt_get", 6)):
        payload = answers.get(request_id, {}).get("result")
        result[key] = payload
    return result


def _names(items: Optional[List[Dict[str, Any]]], key: str = "name") -> List[str]:
    return sorted(item.get(key, "") for item in (items or []))


def _schemas(tools: Optional[List[Dict[str, Any]]]) -> Dict[str, str]:
    def normalise(schema: Any) -> str:
        schema = dict(schema or {})
        schema.pop("$schema", None)
        return json.dumps(schema, sort_keys=True)

    return {tool["name"]: normalise(tool.get("inputSchema")) for tool in (tools or [])}


def _diff(label: str, left: Any, right: Any) -> bool:
    same = left == right
    print(f"  [{'OK ' if same else 'DIFF'}] {label}")
    if not same:
        print(f"        TS     : {left}")
        print(f"        Python : {right}")
    return same


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--python-only", action="store_true",
                        help="only check that the Python server answers")
    parser.add_argument("--env", action="append", default=[],
                        help="extra KEY=VALUE for both servers")
    args = parser.parse_args()

    env_extra = {}
    for pair in args.env:
        key, _, value = pair.partition("=")
        env_extra[key] = value

    print("Python server surface")
    py = _surface(PY_CMD, env_extra)
    py_tools = py.get("tools", {}).get("tools") if py.get("tools") else None
    print(f"  tools: {len(py_tools or [])} | resources: "
          f"{len((py.get('resources') or {}).get('resources') or [])} | prompts: "
          f"{len((py.get('prompts') or {}).get('prompts') or [])}")
    if not py_tools:
        print("  FAIL: the Python server answered no tools")
        return 1
    if args.python_only:
        return 0

    if not (ROOT / "dist" / "index.js").exists():
        print("TypeScript build absent (front end retired); "
              "Python surface checked alone")
        return 0

    ts = _surface(TS_CMD, env_extra)
    ts_tools = ts.get("tools", {}).get("tools") if ts.get("tools") else None
    print("TypeScript server surface")
    print(f"  tools: {len(ts_tools or [])} | resources: "
          f"{len((ts.get('resources') or {}).get('resources') or [])} | prompts: "
          f"{len((ts.get('prompts') or {}).get('prompts') or [])}")

    ok = True
    print("Comparisons")
    ts_names, py_names = _names(ts_tools), _names(py_tools)
    if ts_names != py_names:
        ok &= _diff("tools only in TS", sorted(set(ts_names) - set(py_names)), [])
        ok &= _diff("tools only in Python", sorted(set(py_names) - set(ts_names)), [])
    else:
        print(f"  [OK ] tool names ({len(ts_names)})")
    ok &= _diff("tool schemas", _schemas(ts_tools), _schemas(py_tools))

    ts_res = _names((ts.get("resources") or {}).get("resources") or [], "uri")
    py_res = _names((py.get("resources") or {}).get("resources") or [], "uri")
    ok &= _diff("resource URIs", ts_res, py_res)

    ts_prm = _names((ts.get("prompts") or {}).get("prompts") or [])
    py_prm = _names((py.get("prompts") or {}).get("prompts") or [])
    ok &= _diff("prompt names", ts_prm, py_prm)

    def prompt_args(payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        return {
            entry["name"]: sorted(
                (argument["name"], bool(argument.get("required")))
                for argument in (entry.get("arguments") or [])
            )
            for entry in ((payload or {}).get("prompts") or [])
        }

    ok &= _diff("prompt arguments", prompt_args(ts.get("prompts")), prompt_args(py.get("prompts")))

    def read_outcome(answer: Optional[Dict[str, Any]]) -> Tuple[str, Any]:
        """Normalised outcome of one resource read.

        JSON whitespace differs between the servers, and a resource that cannot
        be read (no board loaded, command not routed) is an error object on both
        sides, so compare the *meaning* rather than the bytes.
        """
        if answer is None:
            return ("no-answer", None)
        if "error" in answer:
            return ("error", (answer["error"] or {}).get("message"))
        contents = ((answer.get("result") or {}).get("contents") or [{}])[0]
        text = contents.get("text")
        if text is None:
            return ("blob", contents.get("mimeType"))
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return ("text", text)
        if isinstance(parsed, dict) and "error" in parsed:
            return ("error", parsed.get("details") or parsed.get("error"))
        return ("json", json.dumps(parsed, sort_keys=True))

    ok &= _diff(
        "resources/read kicad://board/info",
        read_outcome(ts.get("raw", {}).get(5)),
        read_outcome(py.get("raw", {}).get(5)),
    )

    def prompt_text(payload: Optional[Dict[str, Any]]) -> str:
        messages = (payload or {}).get("messages") or []
        return (messages[0]["content"].get("text") if messages else "")

    ok &= _diff("prompts/get component_selection", prompt_text(ts.get("prompt_get")),
                prompt_text(py.get("prompt_get")))

    # operating modes
    for mode in ("readonly", "manufacturing"):
        mode_env = dict(env_extra, KICAD_MCP_OPERATING_MODE=mode)
        ts_mode = _surface(TS_CMD, mode_env)
        py_mode = _surface(PY_CMD, mode_env)
        ts_mode_names = _names((ts_mode.get("tools") or {}).get("tools") or [])
        py_mode_names = _names((py_mode.get("tools") or {}).get("tools") or [])
        ok &= _diff(f"mode={mode} tool names", ts_mode_names, py_mode_names)

    print("RESULT:", "identical" if ok else "differences found")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
