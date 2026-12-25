"""Zero-dependency Model Context Protocol (MCP) stdio server for VFX Copilot.

Exposes deterministic VFX asset audit, version delta, texture impact tracing,
and binary texture header inspection tools over MCP JSON-RPC 2.0 stdio transport.
Compatible with VS Code (GitHub Copilot Agent Mode), Cursor, Cline, Claude Code,
and Antigravity without requiring any extra third-party packages.
"""
from __future__ import annotations

import json
import sys
from typing import Any

from .app import __version__ as APP_VERSION
from .app.snapshot_adapter import SnapshotError
from .cli import execute_cli_action


SUPPORTED_PROTOCOL_VERSION = "2024-11-05"

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "vfx_audit",
        "description": (
            "Audit reachable VFX delivery assets for missing references and oversize textures "
            "against policy.json platform limits, returning edge-verified shortest dependency chains. "
            "Target can be a UE5 exported snapshot JSON, a local texture folder, or a registered bundle ID."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Path to UE5 snapshot/bundle JSON, local texture directory, or registered bundle ID (e.g. 'Ember').",
                },
                "platform": {
                    "type": "string",
                    "enum": ["mobile", "pc"],
                    "description": "Target platform ('mobile' or 'pc'). Omit if user has not specified platform so platform sensitivity is checked.",
                },
                "policy_path": {
                    "type": "string",
                    "description": "Optional custom policy.json file path.",
                },
            },
            "required": ["target"],
        },
    },
    {
        "name": "vfx_delta",
        "description": (
            "Compare current vs previous VFX snapshot or directory on the same platform and return "
            "ONLY newly introduced blocking issues (excluding unchanged legacy issues and fixed issues)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Registered bundle ID, current UE5 snapshot JSON path, or current folder path.",
                },
                "previous": {
                    "type": "string",
                    "description": "Optional previous UE5 snapshot JSON path or previous folder path when target is single-version.",
                },
                "platform": {
                    "type": "string",
                    "enum": ["mobile", "pc"],
                    "description": "Target platform ('mobile' or 'pc').",
                },
                "policy_path": {
                    "type": "string",
                    "description": "Optional custom policy.json file path.",
                },
            },
            "required": ["target"],
        },
    },
    {
        "name": "vfx_impact",
        "description": (
            "Trace all delivery FX roots (NiagaraSystem / ParticleSystem / FX_*) that directly or "
            "indirectly depend on a given texture ID, even if the texture is currently missing."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Registered bundle ID, UE5 snapshot JSON path, or local folder path.",
                },
                "texture": {
                    "type": "string",
                    "description": "Texture asset ID to trace (e.g. 'T_Ember_Core').",
                },
            },
            "required": ["target", "texture"],
        },
    },
    {
        "name": "vfx_inspect_textures",
        "description": (
            "Read actual pixel width and height directly from binary PNG, TGA, DDS, JPEG, or BMP "
            "texture headers on disk and evaluate compliance against platform pixel limits."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Path to a local texture file (.png/.tga/.dds/.jpg/.bmp) or directory.",
                },
                "platform": {
                    "type": "string",
                    "enum": ["mobile", "pc"],
                    "description": "Optional platform ('mobile' or 'pc') to check threshold compliance.",
                },
                "policy_path": {
                    "type": "string",
                    "description": "Optional custom policy.json file path.",
                },
            },
            "required": ["target"],
        },
    },
]

_TOOL_TO_COMMAND = {
    "vfx_audit": "audit",
    "vfx_delta": "delta",
    "vfx_impact": "impact",
    "vfx_inspect_textures": "inspect-textures",
}


def handle_jsonrpc_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Processes a single MCP JSON-RPC 2.0 request/notification."""
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    # Notifications (no "id") do not receive responses
    if msg_id is None:
        return None

    if method == "initialize":
        client_ver = params.get("protocolVersion") or SUPPORTED_PROTOCOL_VERSION
        negotiated = client_ver if isinstance(client_ver, str) else SUPPORTED_PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": "vfx-copilot-mcp",
                    "version": APP_VERSION,
                },
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"tools": MCP_TOOLS},
        }

    if method == "tools/call":
        tool_name = params.get("name")
        tool_args = params.get("arguments") or {}
        cli_cmd = _TOOL_TO_COMMAND.get(str(tool_name))
        if cli_cmd is None:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32602, "message": f"Unknown tool: {tool_name}"},
            }
        try:
            outcome = execute_cli_action(
                command=cli_cmd,
                target=str(tool_args.get("target", "")),
                platform=tool_args.get("platform"),
                previous=tool_args.get("previous"),
                texture=tool_args.get("texture"),
                policy_path=tool_args.get("policy_path"),
            )
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(outcome, ensure_ascii=False, indent=2),
                        }
                    ],
                    "isError": False,
                },
            }
        except (SnapshotError, ValueError) as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"error": "VFX_TOOL_ERROR", "message": str(exc)},
                                ensure_ascii=False,
                            ),
                        }
                    ],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio() -> None:
    """Runs the MCP stdio loop supporting both line-delimited JSON and Content-Length headers."""
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer

    while True:
        first_line = stdin.readline()
        if not first_line:
            break
        stripped = first_line.strip()
        if not stripped:
            continue

        use_content_length = False
        if stripped.lower().startswith(b"content-length:"):
            use_content_length = True
            length = int(stripped.split(b":", 1)[1].strip())
            # Consume remaining headers up to blank line
            while True:
                hdr = stdin.readline()
                if not hdr or hdr.strip() == b"":
                    break
            raw_body = stdin.read(length)
        else:
            raw_body = stripped

        try:
            request_obj = json.loads(raw_body.decode("utf-8"))
        except json.JSONDecodeError:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
            payload = json.dumps(err_resp, ensure_ascii=False).encode("utf-8")
            stdout.write(payload + b"\n")
            stdout.flush()
            continue

        response_obj = handle_jsonrpc_message(request_obj)
        if response_obj is not None:
            encoded = json.dumps(response_obj, ensure_ascii=False).encode("utf-8")
            if use_content_length:
                header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
                stdout.write(header + encoded)
            else:
                stdout.write(encoded + b"\n")
            stdout.flush()


if __name__ == "__main__":
    serve_stdio()
