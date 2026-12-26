"""KiCAD MCP prompts — Python port of the retired ``src/prompts/*.ts``.

The prompt texts mark where each argument goes with ``{{name}}``. The SDK passes
the arguments to the handler but does not fill them in, so a handler that
ignored its arguments would send the literal placeholder to the model and drop
what the user supplied. Substitution is a single pass: a value that itself
contains ``{{...}}`` is inserted as written and not expanded again. An optional
argument the caller left out becomes ``(not provided)``.

Definitions live in ``python/schemas/prompts.json``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

PROMPTS_FILE = Path(__file__).resolve().parent / "schemas" / "prompts.json"

NOT_PROVIDED = "(not provided)"
_PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")


def load_prompts() -> List[Dict[str, Any]]:
    return json.loads(PROMPTS_FILE.read_text(encoding="utf-8"))


def list_prompts(prompts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Entries for prompts/list."""
    return [
        {
            "name": prompt["name"],
            "description": prompt.get("description") or None,
            "arguments": [
                {
                    "name": argument["name"],
                    "description": argument.get("description") or None,
                    "required": bool(argument.get("required")),
                }
                for argument in prompt.get("arguments") or []
            ],
        }
        for prompt in prompts
    ]


def fill_template(text: str, arguments: Dict[str, Any]) -> str:
    """Replace each {{name}} with arguments[name] (single pass)."""

    def substitute(match: "re.Match[str]") -> str:
        value = arguments.get(match.group(1))
        if value is None or not str(value).strip():
            return NOT_PROVIDED
        return str(value)

    return _PLACEHOLDER.sub(substitute, text)


def get_prompt(
    prompts: List[Dict[str, Any]], name: str, arguments: Optional[Dict[str, Any]] = None
) -> Optional[Dict[str, Any]]:
    """Rendered prompt, or None when `name` is not a prompt."""
    for prompt in prompts:
        if prompt["name"] == name:
            return {
                "description": prompt.get("description") or None,
                "messages": [
                    {
                        "role": "user",
                        "content": {
                            "type": "text",
                            "text": fill_template(prompt["text"], arguments or {}),
                        },
                    }
                ],
            }
    return None
