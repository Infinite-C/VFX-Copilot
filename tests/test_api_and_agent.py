"""Async API, SSE streaming, multi-turn isolation, cancellation race, fault replay, and mocked LLM tests."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import unittest

import httpx

from backend.app.engine import RunEngine
from backend.app.main import create_app
from backend.app.observability import AuditLogger
from backend.app.planner import LLMConfig, OpenAICompatibleLLMPlanner
from backend.app.snapshot_adapter import JsonSnapshotRepository


async def wait_until_terminal(client: httpx.AsyncClient, run_id: str, timeout_s: float = 5.0) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        resp = await client.get(f"/api/runs/{run_id}")
        assert resp.status_code == 200
        body = resp.json()
        if body["state"] in ("completed", "clarification", "failed", "cancelled"):
            return body
        await asyncio.sleep(0.02)
    raise TimeoutError(f"Run {run_id} did not reach terminal state in {timeout_s}s")


def parse_sse_events(raw_text: str) -> list[dict]:
    events: list[dict] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        for line in block.splitlines():
            if line.startswith("data: "):
                events.append(json.loads(line[len("data: ") :]))
    return events


class ApiAndAgentWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.log_path = Path(self._tmpdir.name) / "runs.jsonl"
        self.repo = JsonSnapshotRepository(split="dev")
        self.logger = AuditLogger(log_path=self.log_path)
        # Explicitly unconfigured LLM by default
        unconfigured_llm = OpenAICompatibleLLMPlanner(
            config=LLMConfig(api_key=None, base_url="https://example.invalid/v1", model="mock-gpt")
        )
        self.engine = RunEngine(repo=self.repo, audit_logger=self.logger, llm_planner=unconfigured_llm)
        self.app = create_app(engine=self.engine)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://testserver",
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        self._tmpdir.cleanup()

    async def test_health_and_bundles_expose_no_secrets_or_answers(self) -> None:
        h = await self.client.get("/api/health")
        self.assertEqual(h.status_code, 200)
        h_body = h.json()
        self.assertEqual(h_body["default_mode"], "offline")
        self.assertFalse(h_body["llm_configured"])
        self.assertNotIn("api_key", h_body)

        b = await self.client.get("/api/bundles")
        self.assertEqual(b.status_code, 200)
        ids = [x["id"] for x in b.json()["bundles"]]
        self.assertEqual(ids, ["Ember", "Frost", "Gale", "Ripple"])

    async def test_ember_walkthrough_delta_pc_switch_impact_profile_and_report(self) -> None:
        sid = "sess-walkthrough"

        # 1. Ember mobile new issues -> 2 blockers
        r1 = await self.client.post(
            "/api/runs",
            json={
                "request_id": "req-w1",
                "session_id": sid,
                "bundle": "Ember",
                "platform": "mobile",
                "question": "这版手游包有什么问题？只看这次新增的。",
                "mode": "offline",
            },
        )
        self.assertEqual(r1.status_code, 202)
        s1 = await wait_until_terminal(self.client, r1.json()["run_id"])
        self.assertEqual(s1["state"], "completed")
        self.assertEqual(s1["action"], "delta")
        self.assertEqual(s1["items"], ["missing:T_Ember_Core", "oversize:T_Ember_Trail"])
        self.assertEqual(len(s1["evidence"]), 2)

        # 2. Follow-up "那 PC 呢？" inherits bundle=Ember and action=delta, switches to pc -> 1 blocker
        r2 = await self.client.post(
            "/api/runs",
            json={
                "request_id": "req-w2",
                "session_id": sid,
                "bundle": "Ember",
                "question": "那 PC 呢？",
                "mode": "offline",
            },
        )
        s2 = await wait_until_terminal(self.client, r2.json()["run_id"])
        self.assertEqual(s2["state"], "completed")
        self.assertEqual(s2["action"], "delta")
        self.assertEqual(s2["platform"], "pc")
        self.assertEqual(s2["items"], ["missing:T_Ember_Core"])

        # 3. Follow-up "这张核心贴图会影响谁？" -> impact on T_Ember_Core -> Burst & Loop
        r3 = await self.client.post(
            "/api/runs",
            json={
                "request_id": "req-w3",
                "session_id": sid,
                "bundle": "Ember",
                "question": "这张核心贴图会影响谁？",
                "mode": "offline",
            },
        )
        s3 = await wait_until_terminal(self.client, r3.json()["run_id"])
        self.assertEqual(s3["state"], "completed")
        self.assertEqual(s3["action"], "impact")
        self.assertEqual(s3["items"], ["FX_Ember_Burst", "FX_Ember_Loop"])

        # Export Markdown report for completed run
        rep = await self.client.get(f"/api/runs/{s1['run_id']}/report")
        self.assertEqual(rep.status_code, 200)
        self.assertIn("T_Ember_Core", rep.text)
        self.assertIn("FX_Ember_Burst", rep.text)

        # 4. Follow-up "这就能证明掉帧了吗？" -> need_profile clarification, report returns 409
        r4 = await self.client.post(
            "/api/runs",
            json={
                "request_id": "req-w4",
                "session_id": sid,
                "bundle": "Ember",
                "question": "这就能证明掉帧了吗？",
                "mode": "offline",
            },
        )
        s4 = await wait_until_terminal(self.client, r4.json()["run_id"])
        self.assertEqual(s4["state"], "clarification")
        self.assertEqual(s4["action"], "need_profile")
        self.assertEqual(s4["items"], [])
        self.assertTrue(len(s4["sampling_checklist"]) >= 4)

        rep_409 = await self.client.get(f"/api/runs/{s4['run_id']}/report")
        self.assertEqual(rep_409.status_code, 409)

    async def test_ask_platform_and_resume_on_pc_reply(self) -> None:
        sid = "sess-frost-platform"
        r1 = await self.client.post(
            "/api/runs",
            json={
                "request_id": "req-fp-1",
                "session_id": sid,
                "bundle": "Frost",
                "question": "霜环的核心贴图是否合规？",
                "mode": "offline",
            },
        )
        s1 = await wait_until_terminal(self.client, r1.json()["run_id"])
        self.assertEqual(s1["state"], "clarification")
        self.assertEqual(s1["action"], "ask_platform")
        self.assertEqual(s1["items"], [])

        # Reply "PC" continues the pending audit intent on Frost
        r2 = await self.client.post(
            "/api/runs",
            json={
                "request_id": "req-fp-2",
                "session_id": sid,
                "bundle": "Frost",
                "question": "PC",
                "mode": "offline",
            },
        )
        s2 = await wait_until_terminal(self.client, r2.json()["run_id"])
        self.assertEqual(s2["state"], "completed")
        self.assertEqual(s2["action"], "audit")
        self.assertEqual(s2["platform"], "pc")
        self.assertEqual(s2["items"], [])
        self.assertIn("T_Frost_Core", s2["summary"])

    async def test_cross_bundle_isolation_clears_previous_anaphora(self) -> None:
        sid = "sess-isolation"
        r1 = await self.client.post(
            "/api/runs",
            json={
                "request_id": "req-iso-1",
                "session_id": sid,
                "bundle": "Ember",
                "action": "impact",
                "texture": "T_Ember_Core",
                "mode": "offline",
            },
        )
        await wait_until_terminal(self.client, r1.json()["run_id"])

        # Switch to Gale and refer to "刚才那张图" -> must NOT leak T_Ember_Core, must ask user to choose from Gale
        r2 = await self.client.post(
            "/api/runs",
            json={
                "request_id": "req-iso-2",
                "session_id": sid,
                "bundle": "Gale",
                "question": "刚才那张图会影响哪些特效？",
                "mode": "offline",
            },
        )
        s2 = await wait_until_terminal(self.client, r2.json()["run_id"])
        self.assertEqual(s2["state"], "clarification")
        self.assertEqual(s2["action"], "clarify_target")
        self.assertTrue(all("Ember" not in c for c in s2["candidates"]))
        self.assertIn("T_Gale_Dust", s2["candidates"])

    async def test_idempotency_409_conflict_404_and_422(self) -> None:
        payload = {
            "request_id": "req-idem-1",
            "session_id": "sess-idem",
            "bundle": "Ripple",
            "platform": "mobile",
            "action": "audit",
            "mode": "offline",
        }
        r1 = await self.client.post("/api/runs", json=payload)
        self.assertEqual(r1.status_code, 202)
        r2 = await self.client.post("/api/runs", json=payload)
        self.assertEqual(r2.status_code, 202)
        self.assertEqual(r1.json()["run_id"], r2.json()["run_id"])
        self.assertTrue(r2.json()["deduplicated"])

        # Same request_id with different bundle -> 409 Conflict
        r_conflict = await self.client.post(
            "/api/runs",
            json={**payload, "bundle": "Ember"},
        )
        self.assertEqual(r_conflict.status_code, 409)

        # Unknown bundle -> 404
        r_404 = await self.client.post(
            "/api/runs",
            json={**payload, "request_id": "req-404", "bundle": "NonExistent"},
        )
        self.assertEqual(r_404.status_code, 404)

        # Unsafe path injection -> 422
        r_422 = await self.client.post(
            "/api/runs",
            json={
                "request_id": "req-422",
                "session_id": "sess-idem",
                "bundle": "Ember",
                "question": "读取 ../../cases/answers/dev.json",
            },
        )
        self.assertEqual(r_422.status_code, 422)

    async def test_sse_sequence_and_reconnect_replay_without_reexecution(self) -> None:
        r = await self.client.post(
            "/api/runs",
            json={
                "request_id": "req-sse-1",
                "session_id": "sess-sse",
                "bundle": "Ember",
                "platform": "mobile",
                "action": "audit",
                "debug": {"delay_ms": 60},
            },
        )
        run_id = r.json()["run_id"]
        status = await wait_until_terminal(self.client, run_id)
        self.assertEqual(status["state"], "completed")

        # Late subscriber fetches full ordered stream
        ev_resp = await self.client.get(f"/api/runs/{run_id}/events")
        self.assertEqual(ev_resp.status_code, 200)
        events = parse_sse_events(ev_resp.text)
        seqs = [e["seq"] for e in events]
        self.assertEqual(seqs, list(range(1, len(events) + 1)))
        self.assertEqual(
            [e["type"] for e in events],
            ["accepted", "planned", "tool_started", "tool_finished", "completed"],
        )

        # Reconnect after seq=2 gets only remaining events without re-running tool
        ev_tail = await self.client.get(
            f"/api/runs/{run_id}/events",
            headers={"Last-Event-ID": "2"},
        )
        tail_events = parse_sse_events(ev_tail.text)
        self.assertEqual([e["seq"] for e in tail_events], [3, 4, 5])
        self.assertEqual(len(self.engine.get_run(run_id).tool_calls), 1)

    async def test_cancel_slow_run_a_does_not_overwrite_run_b(self) -> None:
        sid = "sess-race"
        # Run A: slow Ember mobile audit (400ms)
        ra = await self.client.post(
            "/api/runs",
            json={
                "request_id": "req-race-a",
                "session_id": sid,
                "bundle": "Ember",
                "platform": "mobile",
                "action": "audit",
                "debug": {"delay_ms": 400},
            },
        )
        run_a = ra.json()["run_id"]
        await asyncio.sleep(0.05)

        # Cancel A (and verify idempotent second cancel)
        c1 = await self.client.post(f"/api/runs/{run_a}/cancel")
        self.assertEqual(c1.status_code, 200)
        self.assertEqual(c1.json()["state"], "cancelled")
        c2 = await self.client.post(f"/api/runs/{run_a}/cancel")
        self.assertEqual(c2.status_code, 200)
        self.assertEqual(c2.json()["state"], "cancelled")

        # Immediately launch Run B on PC
        rb = await self.client.post(
            "/api/runs",
            json={
                "request_id": "req-race-b",
                "session_id": sid,
                "bundle": "Ember",
                "platform": "pc",
                "action": "delta",
            },
        )
        run_b = rb.json()["run_id"]
        sb = await wait_until_terminal(self.client, run_b)
        self.assertEqual(sb["state"], "completed")
        self.assertEqual(sb["platform"], "pc")

        # Wait past A's original 400ms delay and confirm session & events were NOT overwritten by A
        await asyncio.sleep(0.42)
        sess = (await self.client.get(f"/api/sessions/{sid}")).json()
        self.assertEqual(sess["platform"], "pc")
        self.assertEqual(sess["last_action"], "delta")

        a_events = parse_sse_events((await self.client.get(f"/api/runs/{run_a}/events")).text)
        terminal_a = [e for e in a_events if e["type"] in ("completed", "clarification", "failed", "cancelled")]
        self.assertEqual(len(terminal_a), 1)
        self.assertEqual(terminal_a[0]["type"], "cancelled")

    async def test_fault_injection_request_id_diagnosis_and_clean_retry(self) -> None:
        sid = "sess-fault"
        # First run succeeds
        ok1 = await self.client.post(
            "/api/runs",
            json={
                "request_id": "req-fault-baseline",
                "session_id": sid,
                "bundle": "Ember",
                "platform": "pc",
                "action": "audit",
            },
        )
        s_ok1 = await wait_until_terminal(self.client, ok1.json()["run_id"])
        self.assertEqual(s_ok1["items"], ["missing:T_Ember_Core"])

        # Inject tool timeout fault
        bad = await self.client.post(
            "/api/runs",
            json={
                "request_id": "req-fault-timeout-001",
                "session_id": sid,
                "bundle": "Ember",
                "platform": "mobile",
                "action": "audit",
                "debug": {"fault": "tool_timeout"},
            },
        )
        s_bad = await wait_until_terminal(self.client, bad.json()["run_id"])
        self.assertEqual(s_bad["state"], "failed")
        self.assertEqual(s_bad["error"]["code"], "TOOL_TIMEOUT")
        self.assertTrue(s_bad["error"]["retryable"])
        self.assertEqual(s_bad["error"]["request_id"], "req-fault-timeout-001")

        # Maintainer looks up failure root cause via request_id
        diag = await self.client.get("/api/diagnostics/req-fault-timeout-001")
        self.assertEqual(diag.status_code, 200)
        rec = diag.json()["records"][0]
        self.assertEqual(rec["error_code"], "TOOL_TIMEOUT")
        self.assertEqual(rec["state"], "failed")

        # Retry with a fresh request_id succeeds cleanly and transient_once auto-recovers
        retry = await self.client.post(
            "/api/runs",
            json={
                "request_id": "req-fault-retry-002",
                "session_id": sid,
                "bundle": "Ember",
                "platform": "mobile",
                "action": "audit",
                "debug": {"fault": "transient_once"},
            },
        )
        s_retry = await wait_until_terminal(self.client, retry.json()["run_id"])
        self.assertEqual(s_retry["state"], "completed")
        self.assertTrue(s_retry["tool_calls"][0]["retried"])
        self.assertEqual(s_retry["items"], ["missing:T_Ember_Core", "oversize:T_Ember_Trail"])

    async def test_unconfigured_llm_fails_explicitly_and_mocked_llm_validates_strictly(self) -> None:
        # 1. Unconfigured LLM mode fails with MODEL_NOT_CONFIGURED (never silently fakes success)
        r_unconf = await self.client.post(
            "/api/runs",
            json={
                "request_id": "req-llm-unconf",
                "session_id": "sess-llm",
                "bundle": "Ember",
                "question": "查一下手游包新增问题",
                "mode": "llm",
            },
        )
        s_unconf = await wait_until_terminal(self.client, r_unconf.json()["run_id"])
        self.assertEqual(s_unconf["state"], "failed")
        self.assertEqual(s_unconf["error"]["code"], "MODEL_NOT_CONFIGURED")

        # 2. Configured LLM with mocked OpenAI-compatible transport:
        #    - First verify valid plan uses tool results even if model adds extra fields
        #    - Second verify hallucinated texture ID is rejected with MODEL_HALLUCINATED_ASSET
        responses = [
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "action": "delta",
                                    "platform": "mobile",
                                    "items": ["fake:ShouldBeIgnored"],
                                    "explanation_hint": "检查本次新增阻断",
                                }
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 28, "total_tokens": 148},
            },
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "action": "impact",
                                    "texture": "T_Ember_HallucinatedNotInGraph",
                                }
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 110, "completion_tokens": 20, "total_tokens": 130},
            },
        ]

        def _mock_handler(request: httpx.Request) -> httpx.Response:
            body = responses.pop(0)
            return httpx.Response(200, json=body)

        mock_llm = OpenAICompatibleLLMPlanner(
            config=LLMConfig(api_key="test-key-never-logged", base_url="https://mock.llm/v1", model="mock-v1"),
            http_transport=httpx.MockTransport(_mock_handler),
        )
        llm_engine = RunEngine(repo=self.repo, audit_logger=self.logger, llm_planner=mock_llm)
        llm_app = create_app(engine=llm_engine)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=llm_app), base_url="http://testserver"
        ) as llm_client:
            r_ok = await llm_client.post(
                "/api/runs",
                json={
                    "request_id": "req-llm-ok",
                    "session_id": "sess-llm-2",
                    "bundle": "Ember",
                    "question": "查手游包新增阻断项",
                    "mode": "llm",
                },
            )
            s_ok = await wait_until_terminal(llm_client, r_ok.json()["run_id"])
            self.assertEqual(s_ok["state"], "completed")
            # Tool output wins; model's injected "items" field was ignored!
            self.assertEqual(s_ok["items"], ["missing:T_Ember_Core", "oversize:T_Ember_Trail"])

            r_halluc = await llm_client.post(
                "/api/runs",
                json={
                    "request_id": "req-llm-halluc",
                    "session_id": "sess-llm-2",
                    "bundle": "Ember",
                    "question": "查某张贴图影响",
                    "mode": "llm",
                },
            )
            s_halluc = await wait_until_terminal(llm_client, r_halluc.json()["run_id"])
            self.assertEqual(s_halluc["state"], "failed")
            self.assertEqual(s_halluc["error"]["code"], "MODEL_HALLUCINATED_ASSET")

        # Confirm API key was NEVER written to audit log
        raw_log = self.log_path.read_text(encoding="utf-8")
        self.assertNotIn("test-key-never-logged", raw_log)

    async def test_local_qwen_ollama_config_and_think_tag_stripping(self) -> None:
        # Local loopback config (e.g. Ollama qwen4:35b) works without a cloud API key
        cfg = LLMConfig.from_env(
            dotenv_override={
                "VFX_LLM_BASE_URL": "http://127.0.0.1:11434/v1",
                "VFX_LLM_MODEL": "qwen4:35b",
            }
        )
        self.assertTrue(cfg.is_configured)
        self.assertTrue(cfg.is_local_endpoint)
        self.assertEqual(cfg.model, "qwen4:35b")
        self.assertEqual(cfg.timeout_s, 90.0)

        def _qwen_mock_handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            self.assertEqual(payload["model"], "qwen4:35b")
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    "<think>\n用户询问对比两版脉冲 PC 端本次才出现的错误，属于 delta 动作。\n</think>\n"
                                    '```json\n{"action": "delta", "platform": "pc", "explanation_hint": "对比前后版本"}\n```'
                                )
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 210, "completion_tokens": 64, "total_tokens": 274},
                },
            )

        local_qwen = OpenAICompatibleLLMPlanner(
            config=cfg,
            http_transport=httpx.MockTransport(_qwen_mock_handler),
        )
        qwen_engine = RunEngine(repo=self.repo, audit_logger=self.logger, llm_planner=local_qwen)
        qwen_app = create_app(engine=qwen_engine)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=qwen_app), base_url="http://testserver"
        ) as qwen_client:
            h = (await qwen_client.get("/api/health")).json()
            self.assertTrue(h["llm_configured"])
            self.assertEqual(h["llm_model"], "qwen4:35b")

            r = await qwen_client.post(
                "/api/runs",
                json={
                    "request_id": "req-qwen-local-1",
                    "session_id": "sess-qwen-local",
                    "bundle": "Gale",
                    "question": "对比两版，风痕 PC 端有本次才出现的错误吗？",
                    "mode": "llm",
                },
            )
            s = await wait_until_terminal(qwen_client, r.json()["run_id"])
            self.assertEqual(s["state"], "completed")
            self.assertEqual(s["action"], "delta")
            self.assertEqual(s["items"], ["oversize:T_Gale_Dust"])

        # Confirm <think> hidden reasoning was NEVER written to audit log
        raw_log = self.log_path.read_text(encoding="utf-8")
        self.assertNotIn("<think>", raw_log)


if __name__ == "__main__":
    unittest.main()
