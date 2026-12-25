"""End-to-end tests for real binary texture scanning, UE5 exporter, CLI, and MCP stdio server."""
from __future__ import annotations

import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

from backend.app.local_scanner import (
    inspect_local_textures,
    read_texture_dimensions,
    resolve_target_to_bundle,
)
from backend.cli import execute_cli_action, main as cli_main
from backend.mcp_server import handle_jsonrpc_message
from integrations.ue5.export_vfx_snapshot import main as ue5_export_main


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def write_minimal_png(path: Path, width: int, height: int) -> None:
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    chunk = struct.pack(">I", 13) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    path.write_bytes(sig + chunk)


def write_minimal_tga(path: Path, width: int, height: int) -> None:
    # Uncompressed true-color TGA (image_type=2, pixel_depth=32)
    header = struct.pack("<BBBHHBHHHHBB", 0, 0, 2, 0, 0, 0, 0, 0, width, height, 32, 0)
    path.write_bytes(header)


def write_minimal_dds(path: Path, width: int, height: int) -> None:
    # 'DDS ' + dwSize(124) + dwFlags(0) + dwHeight + dwWidth + padding
    header = b"DDS " + struct.pack("<IIII", 124, 0x1007, height, width) + (b"\x00" * 108)
    path.write_bytes(header)


def write_minimal_bmp(path: Path, width: int, height: int) -> None:
    file_hdr = b"BM" + struct.pack("<IHHI", 54, 0, 0, 54)
    dib_hdr = struct.pack("<IiiHHIIIIII", 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
    path.write_bytes(file_hdr + dib_hdr)


def write_minimal_jpeg(path: Path, width: int, height: int) -> None:
    # SOI + APP0 + SOF0 (0xFFC0) + EOI
    app0 = b"\xff\xe0" + struct.pack(">H", 4) + b"\x00\x00"
    sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 8, 8, height, width, 1)
    path.write_bytes(b"\xff\xd8" + app0 + sof0 + b"\xff\xd9")


class LocalScannerAndIntegrationsTests(unittest.TestCase):
    def test_binary_texture_headers_png_tga_dds_bmp_jpeg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            write_minimal_png(d / "T_Core.png", 1024, 2048)
            write_minimal_tga(d / "T_Trail.tga", 2048, 4096)
            write_minimal_dds(d / "T_Noise.dds", 512, 8192)
            write_minimal_bmp(d / "T_Mask.bmp", 256, 512)
            write_minimal_jpeg(d / "T_Glow.jpg", 4096, 2048)

            self.assertEqual(read_texture_dimensions(d / "T_Core.png"), (1024, 2048))
            self.assertEqual(read_texture_dimensions(d / "T_Trail.tga"), (2048, 4096))
            self.assertEqual(read_texture_dimensions(d / "T_Noise.dds"), (512, 8192))
            self.assertEqual(read_texture_dimensions(d / "T_Mask.bmp"), (256, 512))
            self.assertEqual(read_texture_dimensions(d / "T_Glow.jpg"), (4096, 2048))

            rows = inspect_local_textures(d)
            self.assertEqual(len(rows), 5)

            # Audit raw directory directly via CLI executor:
            # Mobile (<=2048): T_Glow (4096), T_Noise (8192), T_Trail (4096) are oversize
            mob_audit = execute_cli_action(command="audit", target=str(d), platform="mobile")
            self.assertEqual(
                mob_audit["items"],
                ["oversize:T_Glow", "oversize:T_Noise", "oversize:T_Trail"],
            )
            # PC (<=4096): only T_Noise (8192) is oversize!
            pc_audit = execute_cli_action(command="audit", target=str(d), platform="pc")
            self.assertEqual(pc_audit["items"], ["oversize:T_Noise"])

            # Without platform: returns ask_platform because mobile != pc
            ask_res = execute_cli_action(command="audit", target=str(d), platform=None)
            self.assertEqual(ask_res["action"], "ask_platform")

    def test_directory_with_sidecar_vfx_links_and_missing_texture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            write_minimal_tga(d / "T_Slash_Trail.tga", 2048, 4096)
            write_minimal_png(d / "T_Slash_UnusedSpare.png", 8192, 8192)
            links = {
                "deliver": ["FX_Sword_Slash"],
                "assets": {
                    "FX_Sword_Slash": {"refs": ["M_Sword_Main"]},
                    "M_Sword_Main": {"refs": ["T_Slash_Trail", "T_Slash_MissingCore"]},
                },
            }
            (d / "vfx_links.json").write_text(json.dumps(links), encoding="utf-8")

            bundle = resolve_target_to_bundle(str(d))
            self.assertIn("FX_Sword_Slash", bundle.data["current"]["deliver"])

            # Unused 8192 spare is NOT reachable from FX_Sword_Slash, so ignored!
            mob = execute_cli_action(command="audit", target=str(d), platform="mobile")
            self.assertEqual(
                mob["items"],
                ["missing:T_Slash_MissingCore", "oversize:T_Slash_Trail"],
            )
            imp = execute_cli_action(command="impact", target=str(d), texture="T_Slash_MissingCore")
            self.assertEqual(imp["items"], ["FX_Sword_Slash"])

    def test_ue5_self_test_export_and_cli_delta_and_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_curr = Path(tmp) / "ue5_curr.json"
            out_prev = Path(tmp) / "ue5_prev.json"
            rc = ue5_export_main(["--self-test", "--out", str(out_curr)])
            self.assertEqual(rc, 0)
            self.assertTrue(out_curr.is_file())

            # Create a clean previous snapshot where T_Fire_DeletedMask still existed at 1024x1024
            curr_data = json.loads(out_curr.read_text(encoding="utf-8"))
            prev_data = json.loads(out_curr.read_text(encoding="utf-8"))
            prev_data["assets"]["T_Fire_DeletedMask"] = {"refs": [], "width": 1024, "height": 1024}
            out_prev.write_text(json.dumps(prev_data), encoding="utf-8")

            # On mobile, T_Fire_Noise (2048x4096) was ALREADY oversize in prev, so delta only reports newly missing mask!
            delta_res = execute_cli_action(
                command="delta",
                target=str(out_curr),
                previous=str(out_prev),
                platform="mobile",
            )
            self.assertEqual(delta_res["items"], ["missing:T_Fire_DeletedMask"])

            # Verify CLI main writes markdown report cleanly
            md_out = Path(tmp) / "report.md"
            cli_rc = cli_main(
                ["audit", str(out_curr), "--platform", "mobile", "--format", "markdown", "--out", str(md_out)]
            )
            self.assertEqual(cli_rc, 0)
            md_text = md_out.read_text(encoding="utf-8")
            self.assertIn("T_Fire_DeletedMask", md_text)
            self.assertIn("FX_Fire_Burst", md_text)

    def test_mcp_server_jsonrpc_protocol_and_stdio_subprocess(self) -> None:
        # Unit-check tool listing
        list_resp = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert list_resp is not None
        tool_names = [t["name"] for t in list_resp["result"]["tools"]]
        self.assertEqual(
            tool_names,
            ["vfx_audit", "vfx_delta", "vfx_impact", "vfx_inspect_textures"],
        )

        # Spawn real stdio MCP subprocess and run initialize + tools/call roundtrip
        proc = subprocess.Popen(
            [sys.executable, "-m", "backend.mcp_server"],
            cwd=PROJECT_ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            requests = [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test"}},
                },
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "vfx_audit",
                        "arguments": {"target": "Ember", "platform": "mobile"},
                    },
                },
            ]
            payload_bytes = ("\n".join(json.dumps(r) for r in requests) + "\n").encode("utf-8")
            out_bytes, err_bytes = proc.communicate(input=payload_bytes, timeout=10)
            self.assertEqual(proc.returncode, 0, msg=err_bytes.decode("utf-8", errors="replace"))

            lines = [json.loads(line) for line in out_bytes.decode("utf-8").splitlines() if line.strip()]
            # Notification produces no response -> exactly 2 responses (id=1, id=2)
            self.assertEqual([r["id"] for r in lines], [1, 2])
            self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "vfx-copilot-mcp")
            call_result = json.loads(lines[1]["result"]["content"][0]["text"])
            self.assertEqual(call_result["action"], "audit")
            self.assertEqual(
                call_result["items"],
                ["missing:T_Ember_Core", "oversize:T_Ember_Trail"],
            )
        finally:
            proc.kill()


if __name__ == "__main__":
    unittest.main()
