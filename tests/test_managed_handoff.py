"""Address managed conversations by explicit provider, project and native session."""
import json
import os
import sys
import tempfile
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

import autoswarm
from autoswarm import engine, managed_handoff as handoff, messages
from autoswarm.providers import BINARIES
from autoswarm.records import Records, SwarmError, read_json, write_json

FIXTURE = Path(__file__).parent / "fixtures" / "provider.py"


class ManagedHandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        self.records = Records(self.root / "state")
        self.sender = "call_" + "1" * 32
        self.owner = "main_" + "2" * 32
        self.write_target("opencode", "sender-session", "caller", self.owner, agent_id=self.sender)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AUTOSWARM_", "CLAUDE", "CODEX_", "DSH_"))}
        env.update(HOME=str(self.root), AUTOSWARM_HOME=str(self.records.home), AUTOSWARM_CALL_ID=self.sender)
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.trace = self.root / "wire.jsonl"
        write_json(self.records.home / "config.json", {"providers": {provider: {
            "command": [sys.executable, str(FIXTURE.resolve()), provider, "--selection-trace=" + str(self.trace)],
            **({"python": [sys.executable, str(FIXTURE.resolve()), provider]} if provider in {"nanobot", "jiuwen"} else {})
        } for provider in BINARIES}})

    def write_target(self, provider, native, title, owner, *, project=None, agent_id=None, peers=None):
        agent_id = agent_id or "call_" + uuid.uuid4().hex
        directory = self.records.call(agent_id)
        write_json(directory / "task.json", {"provider": provider, "call_id": agent_id, "agent_id": agent_id,
                  "workspace": str(project or self.workspace), "prompt": "private content", "controller_id": owner,
                  "native_session_id": native, "created_at": "2026-01-01T00:00:00Z", "return_mode": "wait"})
        write_json(directory / "result.json", {"native_session_id": native, "outcome": "completed", "content": "private result"})
        write_json(messages.agent_path(self.records, agent_id) / "agent.json",
                   {"agent_id": agent_id, "owner_id": owner, "call_id": agent_id, "title": title, "peers": peers or [], "idle": True})
        return agent_id

    def find(self, provider, title):
        return handoff.find(self.records, self.workspace, title, provider=provider)

    def send(self, provider, native="target-session", text="Please review the plan.", key="followup"):
        return handoff.send(self.records, self.workspace, native, text, provider=provider, request_id=key)

    def until(self, check):
        end = time.monotonic() + 15
        while time.monotonic() < end:
            value = check()
            if value:
                return value
            time.sleep(.03)
        self.fail("The synthetic native process did not reach the expected state")

    def state(self, provider, sent):
        return handoff.status(self.records, sent["receipt_id"], workspace=self.workspace, provider=provider)["state"]

    def test_title_search_is_metadata_only_and_scoped_to_sender_project_and_provider(self):
        a = self.write_target("dsh", "d1", "Rollout", self.sender)
        self.write_target("dsh", "d2", "Rollout", self.sender)
        self.write_target("claude-code", "d1", "Rollout", self.sender)
        self.write_target("dsh", "other-owner", "Rollout", self.owner)
        self.write_target("dsh", "other-project", "Rollout", self.sender, project=self.root)
        page = self.find("dsh", "ROLL")
        self.assertEqual([r["id"] for r in page["threads"]], ["d1", "d2"])
        self.assertEqual(page["threads"][0]["agent_id"], a)
        self.assertEqual(set(page["threads"][0]), {"id", "agent_id", "provider", "workspace", "title", "updated_at"})
        self.assertEqual(len(self.find("claude-code", "Roll")["threads"]), 1)
        self.assertEqual(self.find("dsh", "private")["threads"], [])
        with self.assertRaises(SwarmError):
            self.send("dsh", "other-owner")
        self.write_target("dsh", "d1", "Duplicate binding", self.owner)
        self.assertEqual([r["id"] for r in self.find("dsh", "roll")["threads"]], ["d2"])
        with self.assertRaises(SwarmError):
            self.send("dsh", "d1")

    def test_explicitly_authorized_peer_and_bound_pagination(self):
        allowed = self.write_target("dsh", "peer", "Review", self.owner)
        self.write_target("dsh", "peer2", "Review", self.sender)
        path = messages.agent_path(self.records, self.sender) / "agent.json"
        write_json(path, {**read_json(path), "peers": [allowed]})
        with patch.object(handoff, "PAGE_SIZE", 1):
            page = self.find("dsh", "review")
            self.assertEqual(page["threads"][0]["agent_id"], allowed)
            next_page = handoff.find(self.records, self.workspace, "review", page["next_cursor"], provider="dsh")
            self.assertEqual(next_page["threads"][0]["id"], "peer2")
            with self.assertRaises(SwarmError):
                handoff.find(self.records, self.workspace, "other", page["next_cursor"], provider="dsh")

    def test_resumed_peer_can_discover_only_its_existing_contacts(self):
        peer = self.write_target("dsh", "permitted", "Review", self.owner)
        self.write_target("dsh", "other", "Review", self.owner)
        index = messages.agent_path(self.records, self.sender) / "agent.json"
        write_json(index, {**read_json(index), "peers": [peer]})
        binding = {"host": "opencode", "session_id": "sender-session", "workspace": str(self.workspace)}
        with patch.dict(os.environ, {"AUTOSWARM_CALL_ID": "", "AUTOSWARM_PARENT": json.dumps(binding)}):
            self.assertEqual([row["id"] for row in self.find("dsh", "Review")["threads"]], ["permitted"])
            with self.assertRaises(SwarmError):
                self.send("dsh", "other")
            self.write_target("opencode", "sender-session", "Conflicting claim", self.owner)
            with self.assertRaises(SwarmError) as conflict:
                self.find("dsh", "Review")
            self.assertEqual(conflict.exception.code, "handoff_sender_invalid")

    def test_native_listing_cannot_bypass_managed_ownership_or_disclose_the_original_input(self):
        with patch.dict(os.environ):
            del os.environ["AUTOSWARM_CALL_ID"]
            source, _ = handoff.handoff._source(self.records, str(self.workspace))
            self.write_target("dsh", "blocked", "Private", self.owner)
            self.write_target("dsh", "allowed", "Visible", source["agent_id"])
            adapter = Mock()
            adapter.find.return_value = {"threads": [
                {"id": key, "title": "", "workspace": str(self.workspace), "updated_at": None}
                for key in ("allowed", "blocked", "native")
            ], "next_cursor": None}
            with patch.object(autoswarm, "native_handoff_threads", adapter, create=True):
                self.assertEqual([r["id"] for r in self.find("dsh", "")["threads"]], ["allowed", "native"])
                self.write_target("dsh", "adopted", "", source["agent_id"])
                adapter.find.return_value["threads"].append({"id": "adopted", "workspace": str(self.workspace),
                    "title": "Native title", "updated_at": None, "preview": "private output"})
                adopted = self.find("dsh", "Native title")["threads"]
                self.assertEqual([r["id"] for r in adopted], ["adopted"])
                self.assertIn("agent_id", adopted[0])
                self.assertNotIn("preview", adopted[0])
                with self.assertRaises(SwarmError):
                    self.send("dsh", "blocked")
                adapter.require_thread.assert_not_called()
                adapter.find.side_effect = SwarmError("native_history_unavailable", "Missing native executable")
                self.assertEqual([r["id"] for r in self.find("dsh", "Visible")["threads"]], ["allowed"])
                with self.assertRaises(SwarmError):
                    self.find("dsh", "Private")

    def test_queued_message_rejects_a_rebound_native_session_before_prompt_delivery(self):
        agent_id = self.write_target("claude-code", "before", "Release", self.sender)
        with patch("autoswarm.messages.wake_message"):
            sent = self.send("claude-code", "before")
        mail = messages.inspect(self.records, sent["message_id"])["message"]
        task = self.records.require(agent_id)[1]
        with patch("autoswarm.messages.wake_message"):
            self.assertEqual(messages.for_native(self.records, task, "after", [mail]), [])
        result = handoff.status(self.records, sent["receipt_id"], workspace=self.workspace, provider="claude-code")
        self.assertEqual(result["delivery"], {"state": "not_sent", "continued": False, "error_code": "native_session_mismatch"})
        self.assertNotIn("Please review", json.dumps(result))

    def test_runner_exit_after_write_without_native_turn_confirmation_stays_uncertain(self):
        agent_id = self.write_target("dsh", "target-session", "Release", self.sender)
        with patch("autoswarm.messages.wake_message"):
            sent = self.send("dsh")
        mail = messages.inspect(self.records, sent["message_id"])["message"]
        messages.receipt(self.records, mail, "submitted", mechanism="native_resume", call_id=agent_id)
        result = handoff.status(self.records, sent["receipt_id"], workspace=self.workspace, provider="dsh")
        self.assertEqual(result["delivery"], {"state": "unknown"})
        self.assertEqual(self.send("dsh")["message_id"], sent["message_id"])

    def test_idle_dsh_resumes_same_native_session_once_and_finishes_the_agent_message(self):
        self.write_target("dsh", "target-session", "Release", self.sender)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(lambda _: self.send("dsh"), range(2))
        self.assertEqual(first["message_id"], second["message_id"])
        self.until(lambda: self.state("dsh", first) == "completed")
        mail = messages.inspect(self.records, first["message_id"])["message"]
        self.assertEqual((mail["from"], mail["kind"], mail["delivery_mode"]), (self.sender, "project_handoff", "after_turn"))
        records = [json.loads(line) for line in self.trace.read_text().splitlines()]
        self.assertEqual([v["params"]["sessionId"] for v in records if v.get("method") == "session/resume"], ["target-session"])
        prompts = [v["params"]["prompt"][0]["text"] for v in records if v.get("method") == "session/prompt"]
        self.assertEqual(len(prompts), 1)
        self.assertIn('"kind": "project_handoff"', prompts[0])
        with self.assertRaises(SwarmError):
            self.send("dsh", text="Different prompt")
        with self.assertRaises(SwarmError):
            self.state("claude-code", first)
        self.until(lambda: messages.agent(self.records, first["agent_id"]).get("idle"))

    def test_added_providers_continue_only_the_selected_managed_conversation_once(self):
        for provider in sorted(handoff.PROVIDERS - {"dsh", "claude-code"}):
            with self.subTest(provider=provider):
                session = "fixture-session"
                target = self.write_target(provider, session, "Layout", self.sender)
                rows = self.find(provider, "Layout")["threads"]
                self.assertEqual([(row["id"], row["agent_id"]) for row in rows], [(session, target)])
                first = self.send(provider, native=session)
                self.assertEqual(self.send(provider, native=session)["message_id"], first["message_id"])
                self.until(lambda: self.state(provider, first) == "completed")
                result = messages.inspect(self.records, first["message_id"])
                self.assertEqual(result["message"]["native_target"], {"provider": provider, "id": session})
                self.until(lambda: messages.agent(self.records, target).get("idle"))

    def test_external_gui_rows_are_read_only_and_never_start_a_second_writer(self):
        with patch.dict(os.environ):
            del os.environ["AUTOSWARM_CALL_ID"]
            row = {"id": "desktop", "title": "old", "workspace": str(self.workspace), "updated_at": None}
            with patch("autoswarm.native_handoff_threads.find", return_value={"threads": [row], "next_cursor": None}), \
                    patch("autoswarm.native_handoff_threads.dispatch") as dispatch:
                page = self.find("cursor", "old")
                self.assertEqual(page["history_coverage"], "managed_and_native")
                self.assertIs(page["threads"][0]["can_continue"], False)
                with self.assertRaises(SwarmError) as caught:
                    self.send("cursor", native="desktop")
                self.assertEqual(caught.exception.code, "native_thread_read_only")
                dispatch.assert_not_called()

    def test_missing_native_list_is_distinct_from_an_empty_native_search(self):
        with patch.dict(os.environ):
            del os.environ["AUTOSWARM_CALL_ID"]
            with patch("autoswarm.native_handoff_threads.find", side_effect=SwarmError("native_history_unsupported", "unsupported")):
                page = self.find("copilot", "absent")
                self.assertEqual(page, {"threads": [], "next_cursor": None, "history_coverage": "managed_only"})
            with patch("autoswarm.native_handoff_threads.find", side_effect=SwarmError("native_history_unavailable", "unavailable")):
                with self.assertRaises(SwarmError) as error:
                    self.find("copilot", "absent")
                self.assertEqual(error.exception.code, "native_history_unavailable")

    def test_busy_claude_waits_for_boundary_even_if_recipient_polls_messages(self):
        gate = self.root / "allow-turn"
        info = engine.start_call(self.records, "claude-code", f"gate:{gate}\nOriginal task", self.workspace,
                                 native_session_id="running-session", name="reviewer", return_mode="wait")
        try:
            self.until(lambda: self.trace.exists() and '"type": "user"' in self.trace.read_text())
            sent = self.send("claude-code", "running-session")
            self.assertEqual(self.state("claude-code", sent), "queued")
            self.assertEqual(messages.receive(self.records, info["agent_id"]), [])
        finally:
            gate.touch()
        self.until(lambda: self.state("claude-code", sent) == "completed")
        self.until(lambda: messages.agent(self.records, info["agent_id"]).get("idle"))
        writes = [json.loads(line) for line in self.trace.read_text().splitlines()]
        prompts = [v for v in writes if v.get("type") == "user"]
        self.assertEqual([v["session_id"] for v in prompts], ["running-session"] * 2)
        self.assertNotIn("Please review", prompts[0]["message"]["content"])
        self.assertIn("Please review", prompts[1]["message"]["content"])
        self.assertIn('"kind": "project_handoff"', prompts[1]["message"]["content"])
