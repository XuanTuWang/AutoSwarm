"""Exercise the daily MCP boundary with isolated records and simulated macOS dialogs."""
import io
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack, contextmanager, redirect_stderr
from unittest.mock import patch

import daily_consent
import daily_handoff
from daily_handoff import DailyConnection, Records, confirm_read, project_actions, project_consent, upstream


PRIVATE = "synthetic-private-marker"


def completion(raw, *, returncode=0):
    return subprocess.CompletedProcess([], returncode, raw, PRIVATE.encode())


@contextmanager
def connection(home, project, host="claude-code"):
    native = {}
    sender = "synthetic-" + host

    def launch(records, provider, prompt, workspace, *, _reserved_call_id, **kwargs):
        native[_reserved_call_id] = {
            "controller_id": sender, "provider": provider, "workspace": workspace,
            "state": "running", "native_session_id": None,
        }

    with ExitStack() as stack:
        binding = json.dumps({"host": host, "workspace": str(project), "session_id": PRIVATE})
        stack.enter_context(patch.dict(os.environ, {
            "AUTOSWARM_HOME": str(home), "AUTOSWARM_PARENT": binding,
        }, clear=True))
        stack.enter_context(patch.object(sys, "platform", "darwin"))
        stack.enter_context(patch.object(subprocess, "run", side_effect=AssertionError("unexpected subprocess")))
        dialog = stack.enter_context(patch.object(daily_consent, "run_dialog", return_value=completion(b"1001\n")))
        stack.enter_context(patch.object(upstream.project_consent, "_decision"))
        daily_consent.install()
        stack.enter_context(patch.object(project_actions, "command_for", return_value=["stub"]))
        stack.enter_context(patch.object(upstream.handoff, "_source", return_value=({"agent_id": sender}, host)))
        stack.enter_context(patch.object(upstream.handoff, "recover", return_value=None))
        start = stack.enter_context(patch.object(project_actions.engine, "start_call", side_effect=launch))
        stack.enter_context(patch.object(
            project_actions.engine, "inspect_call", side_effect=lambda records, call_id: native[call_id]))
        client = DailyConnection(Records(home), [project])
        client.reply({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                      "params": {"protocolVersion": "2025-06-18"}})
        client.reply({"jsonrpc": "2.0", "method": "notifications/initialized"})
        yield client, dialog, start


def call(client, name, args):
    reply = client.reply({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                          "params": {"name": name, "arguments": args}})
    result = reply["result"]
    return json.loads(result["content"][0]["text"])


def create_args(project, provider="codex", key="r"):
    return {"project": str(project), "provider": provider, "title": PRIVATE + "-title",
            "prompt": PRIVATE + "-prompt", "request_id": PRIVATE + "-" + key}


def hold_dialog(home, project):
    """Independent connector process. Its simulated dialog closes on parent input."""
    with connection(home, project, "codex") as (client, dialog, _):
        def hold(heading, details):
            print("opening", flush=True)
            with selectors.DefaultSelector() as selector:
                selector.register(sys.stdin, selectors.EVENT_READ)
                if not selector.select(timeout=5):
                    raise RuntimeError("second connector blocked instead of returning busy")
            if sys.stdin.readline() != "release\n":
                raise RuntimeError("parent exited")
            return completion(b"1001\n")

        dialog.side_effect = hold
        result = call(client, "create_thread", create_args(project, "dsh", "child"))
        print(json.dumps({"state": result.get("state"), "dialogs": dialog.call_count}), flush=True)


class DailyConsentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.home = root / "home"
        self.home.mkdir(mode=0o700)
        self.project = root / (PRIVATE + "-project")
        self.project.mkdir()

    def events(self):
        file = self.home / "consent-diagnostics.jsonl"
        self.assertEqual(file.stat().st_mode & 0o077, 0)
        raw = file.read_text()
        self.assertNotIn(PRIVATE, raw)
        self.assertNotIn(str(self.home.parent), raw)
        return [json.loads(row) for row in raw.splitlines()]

    def receipts(self):
        return list((self.home / "project-actions").glob("*/*.json"))

    def test_create_allow_once_with_both_target_providers(self):
        with connection(self.home, self.project) as (client, dialog, start):
            for provider in ("codex", "claude-code"):
                with self.subTest(provider=provider):
                    args = create_args(self.project, provider, provider)
                    reply = call(client, "create_thread", args)
                    self.assertEqual(reply["state"], "pending")
                    self.assertEqual(reply["provider"], provider)
                    self.assertEqual(start.call_args.args[2], args["prompt"])
                    self.assertIn(args["prompt"], dialog.call_args.args[1])
            self.assertEqual(dialog.call_count, 2)
            self.assertEqual(start.call_count, 2)
        self.assertEqual(len(self.receipts()), 2)
        events = self.events()
        for provider in ("codex", "claude-code"):
            entries = [entry for entry in events if entry["provider"] == provider]
            self.assertEqual([e["event"] for e in entries],
                             ["request_started", "dialog_opening", "dialog_result", "request_finished"])
            self.assertTrue(all(e["tool"] == "create_thread" for e in entries))
            self.assertEqual(len({e["trace"] for e in entries}), 1)
            self.assertEqual(str(entries[2]["raw_return"]), "1001")
            self.assertEqual(entries[2]["decision"], "allowed")
            self.assertGreaterEqual(entries[2]["elapsed_ms"], 0)

    def test_cancel_interrupt_timeout_and_launcher_failure_do_not_dispatch(self):
        cases = [
            (completion(b"1000\n"), 1000, "cancel_button", r"declined|cancel"),
            (completion(b"-1000\n"), -1000, "modal_interrupted", r"interrupted|unavailable"),
            (completion(b"-1001\n"), -1001, "modal_interrupted", r"interrupted|unavailable"),
            (completion(b"0\n"), 0, "modal_interrupted", r"interrupted|unavailable"),
            (completion(b"9999\n"), 9999, "unexpected_modal_code", r"interrupted|unavailable|recogniz"),
            (completion(PRIVATE.encode()), None, "invalid_dialog_output", r"invalid|unavailable|recogniz"),
            (completion(b"1001\n", returncode=1), 1001, "dialog_process_error", r"unavailable|fail"),
            (subprocess.TimeoutExpired(["stub"], 120, output=PRIVATE.encode()), None, "dialog_expired", r"expired|timed out"),
            (OSError(PRIVATE), None, "dialog_launch_error", r"unavailable|fail"),
        ]
        with connection(self.home, self.project) as (client, dialog, start):
            for i, (outcome, raw, reason, expected) in enumerate(cases):
                with self.subTest(i=i):
                    dialog.side_effect = [outcome]
                    reply = call(client, "create_thread", create_args(self.project, key=str(i)))
                    self.assertRegex(reply["error"].lower(), expected)
                    self.assertNotIn(PRIVATE, reply["error"])
                    last = self.events()
                    self.assertEqual(last[-2]["event"], "dialog_result")
                    self.assertEqual(last[-2]["reason"], reason)
                    self.assertEqual(last[-2]["raw_return"], raw)
                    self.assertGreaterEqual(last[-2]["dialog_ms"], 0)
                    self.assertEqual(last[-1]["event"], "request_finished")
            self.assertEqual(dialog.call_count, len(cases))
            start.assert_not_called()
        self.assertEqual(self.receipts(), [])

    def test_changed_project_after_allow(self):
        def replace_directory(heading, details):
            self.project.rename(self.project.with_name("original"))
            self.project.mkdir()
            return completion(b"1001\n")

        with connection(self.home, self.project) as (client, dialog, start):
            dialog.side_effect = replace_directory
            reply = call(client, "create_thread", create_args(self.project))
            self.assertIn("changed", reply["error"].lower())
            start.assert_not_called()
        self.assertEqual(self.receipts(), [])
        self.assertEqual(self.events()[-2]["decision"], "allowed")
        self.assertIn("changed", self.events()[-1]["reason"])

    def test_modal_checkpoints_diagnose_a_timeout_without_granting_approval(self):
        before = b"AUTOSWARM_BEFORE_MODAL\n"
        after = b"AUTOSWARM_AFTER_MODAL 1001\n"
        with connection(self.home, self.project) as (client, dialog, start):
            for stderr, stage, expected_raw in [(before, "before_modal", None),
                                                (before + after, "after_modal", 1001)]:
                with self.subTest(stage=stage):
                    dialog.side_effect = [subprocess.TimeoutExpired("stub", 120, stderr=stderr + PRIVATE.encode())]
                    reply = call(client, "create_thread", create_args(self.project))
                    self.assertIn("expired", reply["error"].lower())
                    result = self.events()[-2]
                    self.assertEqual((result["stage"], result["raw_return"]), (stage, expected_raw))
            dialog.side_effect = [subprocess.CompletedProcess([], 0, b"1001\n", b"AUTOSWARM_AFTER_MODAL 1000\n")]
            reply = call(client, "create_thread", create_args(self.project))
            self.assertIn("invalid", reply["error"].lower())
            start.assert_not_called()
        self.assertEqual(self.receipts(), [])

    def test_invalid_provider_is_rejected_before_dialog_and_redacted(self):
        with connection(self.home, self.project) as (client, dialog, start):
            reply = call(client, "create_thread", create_args(self.project, PRIVATE))
            self.assertIn("error", reply)
            dialog.assert_not_called()
            start.assert_not_called()
        events = self.events()
        self.assertEqual([e["event"] for e in events], ["request_started", "request_finished"])

    def test_retry_status_and_conflicting_input(self):
        args = create_args(self.project)
        status = {k: args[k] for k in ("request_id", "project", "provider")}
        with connection(self.home, self.project) as (client, dialog, start):
            first = call(client, "create_thread", args)
            self.assertEqual(first["state"], "pending")
            same = call(client, "create_thread", args)
            self.assertEqual(first["call_id"], same["call_id"])
            self.assertIn("different", call(client, "create_thread", {**args, "prompt": "changed"})["error"])
            dialog.return_value = completion(b"1000\n")
            self.assertRegex(call(client, "new_thread_status", status)["error"].lower(), r"declined|cancel")
            dialog.return_value = completion(b"1001\n")
            self.assertEqual(call(client, "new_thread_status", status)["call_id"], first["call_id"])
            self.assertEqual(dialog.call_count, 5)
            start.assert_called_once()
        self.assertEqual(len(self.receipts()), 1)
        self.assertEqual([e["tool"] for e in self.events() if e["event"] == "dialog_result"],
                         ["create_thread"] * 3 + ["new_thread_status"] * 2)

    def test_status_timeout_and_unwritable_audit_target(self):
        args = create_args(self.project)
        status = {key: args[key] for key in ("project", "provider", "request_id")}
        with connection(self.home, self.project) as (client, dialog, start):
            first = call(client, "create_thread", args)
            dialog.side_effect = subprocess.TimeoutExpired(["stub"], 120)
            expired = call(client, "new_thread_status", status)
            self.assertIn("expired", expired["error"].lower())
            result = self.events()[-2]
            self.assertEqual((result["tool"], result["reason"], result["raw_return"]),
                             ("new_thread_status", "dialog_expired", None))

            # An unusable log path must neither alter its target nor change the approved read.
            log = self.home / "consent-diagnostics.jsonl"
            protected = self.home / (PRIVATE + "-do-not-write")
            protected.write_text("untouched")
            log.rename(self.home / "prior-events.jsonl")
            log.symlink_to(protected)
            dialog.side_effect = None
            errors = io.StringIO()
            with redirect_stderr(errors):
                accepted = call(client, "new_thread_status", status)
            self.assertEqual(accepted["call_id"], first["call_id"])
            self.assertEqual(protected.read_text(), "untouched")
            self.assertIn("diagnostic", errors.getvalue().lower())
            self.assertNotIn(PRIVATE, errors.getvalue())
            self.assertNotIn(str(self.home), errors.getvalue())
            self.assertEqual(dialog.call_count, 3)
            start.assert_called_once()

    def test_two_hosts_competing_for_confirmation(self):
        argv = [sys.executable, "-B", str(Path(__file__).resolve()), "hold", str(self.home), str(self.project)]
        with subprocess.Popen(argv, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(child.stdout, selectors.EVENT_READ)
                    self.assertTrue(selector.select(timeout=10), "simulated dialog failed to open")
                self.assertEqual(child.stdout.readline().strip(), "opening")
                with connection(self.home, self.project) as (client, dialog, start):
                    before = time.monotonic()
                    second = call(client, "create_thread", create_args(self.project, "claude-code", "other"))
                    self.assertLess(time.monotonic() - before, 2)
                    self.assertIn("another autoswarm confirmation", second["error"].lower())
                    dialog.assert_not_called()
                    start.assert_not_called()
            finally:
                try:
                    rest, _ = child.communicate("release\n", timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.communicate()
                    raise
            self.assertEqual(child.returncode, 0)
            self.assertEqual(json.loads(rest), {"state": "pending", "dialogs": 1})
        self.assertEqual(len(self.receipts()), 1)
        events = self.events()
        self.assertEqual(sum(e["event"] == "dialog_opening" for e in events), 1)
        with connection(self.home, self.project) as (client, dialog, _):
            recovered = call(client, "create_thread", create_args(self.project, "claude-code", "other"))
            self.assertEqual(recovered["state"], "pending")
            dialog.assert_called_once()

    def test_receipt_and_native_permission_have_separate_decisions(self):
        args = {"project": str(self.project), "provider": "codex", "receipt_id": "r"}
        item = {"call_id": "call_abc", "request_id": "approval_abc", "kind": "approval_required",
                "scopes": ["once"], "native_request": {"command": "example", "reason": "contain \u202e"}}
        pending = {"receipt_id": "r", "destination": "fork", "thread_id": "child", "title": "验收",
                   "delivery": {"state": "needs_approval"}, "approvals": [item]}
        self.assertEqual(daily_consent.describe("Allow this native permission request once?", json.dumps({
            **args, "thread_id": "child", "request_id": item["request_id"], "title": "验收",
            "prompt": json.dumps(item["native_request"], ensure_ascii=False),
        }))["verb"], "本次允许原生权限请求")
        with connection(self.home, self.project) as (client, dialog, _), \
                patch.object(upstream.handoff, "status", return_value=pending) as status, \
                patch.object(daily_handoff.approvals, "decide") as decide:
            dialog.return_value = completion(b"1000\n")
            self.assertIn("error", call(client, "handoff_status", args))
            status.assert_not_called()
            for click, decision in ((b"1000\n", "deny"), (b"1001\n", "allow")):
                with self.subTest(decision=decision):
                    dialog.reset_mock()
                    dialog.side_effect = [completion(b"1001\n"), completion(click)]
                    call(client, "handoff_status", args)
                    self.assertTrue(all(c.kwargs.get("source_host") == "claude-code" for c in status.call_args_list))
                    self.assertEqual([c.args[0] for c in dialog.call_args_list],
                                     ["Read this AutoSwarm receipt?", "Allow this native permission request once?"])
                    self.assertEqual(json.loads(json.loads(dialog.call_args.args[1])["prompt"]), item["native_request"])
                    decide.assert_called_with(client.records, "call_abc", "approval_abc", decision, actor="user", scope="once")
            decide.reset_mock()
            status.side_effect = [pending, {**pending, "approvals": []}]
            dialog.side_effect = [completion(b"1001\n"), completion(b"1001\n")]
            call(client, "handoff_status", args)
            decide.assert_not_called()
            status.side_effect = None
            status.return_value = {**pending, "approvals": [{**item, "kind": "interaction_required"}]}
            dialog.reset_mock()
            dialog.side_effect = [completion(b"1001\n")]
            self.assertEqual(call(client, "handoff_status", args)["approvals"][0]["kind"], "interaction_required")
            dialog.assert_called_once()
            decide.assert_not_called()


    def test_empty_codex_elicitation_requires_a_separate_user_click(self):
        from autoswarm.interactions import validate
        args = {"project": str(self.project), "provider": "codex", "receipt_id": "r"}
        # The bundled Codex sends flat form params (including its server and thread context).
        native = {"method": "mcpServer/elicitation/request", "mode": "form", "message": "Allow this tool once?",
                  "requestedSchema": {"type": "object", "properties": {}}, "serverName": "example",
                  "threadId": "child", "turnId": "turn", "environmentId": None, "_meta": {}}
        pending = {"call_id": "call_abc", "request_id": "approval_abc", "kind": "interaction_required",
                   "response_format": "elicitation", "user_required": True, "native_request": native}
        receipt = {"receipt_id": "r", "destination": "side", "thread_id": "child", "title": "复核",
                   "delivery": {"state": "needs_approval"}, "approvals": [pending]}
        with connection(self.home, self.project) as (client, dialog, _), \
                patch.object(upstream.handoff, "status", return_value=receipt) as status, \
                patch.object(daily_handoff.approvals, "answer") as answer, patch.object(daily_handoff.approvals, "decide") as decide:
            for click, response in ((b"1001\n", {"action": "accept", "content": {}}), (b"1000\n", {"action": "decline"})):
                with self.subTest(response=response):
                    dialog.reset_mock()
                    answer.reset_mock()
                    dialog.side_effect = [completion(b"1001\n"), completion(click)]
                    call(client, "handoff_status", args)
                    self.assertEqual([c.args[0] for c in dialog.call_args_list],
                                     ["Read this AutoSwarm receipt?", "Allow this native permission request once?"])
                    self.assertEqual(json.loads(json.loads(dialog.call_args.args[1])["prompt"]), native)
                    answer.assert_called_once_with(client.records, "call_abc", "approval_abc", response, actor="user")
                    validate(pending, answer.call_args.args[3])
            answer.reset_mock()
            # A dismissed dialog and a request replaced while the dialog is open both leave the request unanswered.
            dialog.side_effect = [completion(b"1001\n"), completion(b"-1001\n")]
            self.assertEqual(call(client, "handoff_status", args)["approval_dialog"], "unavailable")
            status.side_effect = [receipt, {**receipt, "approvals": []}]
            dialog.side_effect = [completion(b"1001\n"), completion(b"1001\n")]
            call(client, "handoff_status", args)
            answer.assert_not_called()
            decide.assert_not_called()

    def test_questions_url_forms_and_schema_constraints_stay_in_the_receipt(self):
        args = {"project": str(self.project), "provider": "codex", "receipt_id": "r"}
        base = {"mode": "form", "message": "Permission?", "method": "mcpServer/elicitation/request",
                "requestedSchema": {"type": "object", "properties": {}}}
        forms = [dict(mode="url", url="https://example.invalid"), dict(url="https://example.invalid"),
                 dict(mode="openai/userVerification"), dict(method="item/tool/requestUserInput"),
                 dict(questions=[{"id": "q"}]), dict(requestedSchema=None), dict(requestedSchema={})]
        for constraint in ({"properties": {"choice": {"type": "string"}}}, {"required": ["choice"]},
                           {"minProperties": 1}, {"allOf": [{"required": ["choice"]}]}, {"$ref": "#/schema"}):
            forms.append({"requestedSchema": {**base["requestedSchema"], **constraint}})
        with connection(self.home, self.project) as (client, dialog, _), \
                patch.object(upstream.handoff, "status") as status, patch.object(daily_handoff.approvals, "answer") as answer:
            for change in forms:
                with self.subTest(change=change):
                    pending = {"kind": "interaction_required", "response_format": "elicitation", "call_id": "call_abc",
                               "request_id": "approval_abc", "native_request": {**base, **change}, "user_required": True}
                    status.return_value = {"receipt_id": "r", "thread_id": "child", "destination": "fork",
                                           "delivery": {"state": "needs_approval"}, "approvals": [pending]}
                    dialog.reset_mock()
                    result = call(client, "handoff_status", args)
                    self.assertEqual(result["approvals"], [pending])
                    dialog.assert_called_once()
                    answer.assert_not_called()


class RelayDescriptionTests(unittest.TestCase):
    def setUp(self):
        self.project = Path.home() / "Demo" / "产品学习"
        self.path = "~/Demo/产品学习"
        self.prompt = '第一行\n\nMessage to send:\nProvider: "not a field"\n第二行\t。'

    def capture(self, confirm, *args, **kwargs):
        with patch.object(project_consent, "_decision", return_value="allowed") as decision:
            confirm(*args, **kwargs)
        decision.assert_called_once()
        return decision.call_args.args

    def assert_complete(self, view, details):
        # Read the independently generated details, so newly emitted fields cannot silently disappear.
        if details.startswith("{"):
            values = list(json.loads(details).values())
        else:
            fields, separator, prompt = details.partition("\n\nMessage to send:\n")
            values = [json.loads(line.split(": ", 1)[1]) for line in fields.split("\n")]
            if separator:
                values.append(prompt)
        visible = [view["headline"], *view["facts"], view["message"] or ""]
        if view["to"]:
            visible.append(view["to"]["key"])
        for value in values:
            if value.startswith(str(Path.home()) + "/"):
                value = "~" + value[len(str(Path.home())):]
            self.assertTrue(any(value in item for item in visible), f"Missing approval value {value!r}")

    def assert_description(self, request, verb, headline, facts, message, target):
        view = daily_consent.describe(*request)
        self.assertEqual(view, {"verb": verb, "headline": headline, "facts": facts,
                                "message": message, "to": target})
        self.assert_complete(view, request[1])

    def test_upstream_descriptions(self):
        codex = {"key": "codex", "name": "Codex"}
        dsh = {"key": "dsh", "name": "DSH"}
        paths = [self.path]
        cases = [
            ("find", {"title": "搜索词", "project_id": "project-1"},
             "查找会话", "产品学习", paths + ["「搜索词」　project-1"], None, codex),
            ("find", {"roots": ("/first", "/second"), "conversation_title": "原会话"},
             "查找会话", "产品学习", paths + ["/first/　/second/　「原会话」"], None, codex),
            ("list_projects", {"project": [self.project, self.project.parent / "其他"],
                               "roots": (str(Path.home() / "Sites"),), "title": "筛选"},
             "列出项目", "3 个项目", paths + ["~/Demo/其他", "~/Sites/", "「筛选」"], None, codex),
            ("list_projects", {"project": [], "roots": (str(Path.home() / "Sites"),), "provider": None},
             "列出项目", "Sites", ["~/Sites/"], None, None),
            ("create_project", {"parent": self.project.parent},
             "新建项目", "产品学习", paths + ["~/Demo"], None, codex),
            ("create_project", {"parent": self.project.parent, "provider": "dsh"},
             "新建项目", "产品学习", paths + ["~/Demo"], None, dsh),
            ("create_thread", {"title": "新对话", "project_id": "project-1", "prompt": self.prompt},
             "新建对话并发送", "新对话", paths + ["project-1"], self.prompt, codex),
            ("create_thread", {"prompt": "", "provider": "custom"},
             "新建对话并发送", "产品学习", paths, "", {"key": "custom", "name": "custom"}),
            ("continue_thread", {"title": "续接", "thread_id": "conv-2", "project_id": "project-1",
                                 "prompt": self.prompt},
             "续接对话并发送", "续接", paths + ["conv-2　project-1"], self.prompt, codex),
            ("continue_thread", {"title": "", "thread_id": "conv-2", "prompt": self.prompt},
             "续接对话并发送", "产品学习", paths + ["conv-2"], self.prompt, codex),
            ("withdraw_handoff", {"receipt_id": "r"}, "撤回待发送的交接", "产品学习", paths + ["r"], None, codex),
        ]
        for action, verb, message in (("begin_topic", "开启话题", None), ("link_topic", "关联到话题", None),
                                      ("create_topic_thread", "新建话题对话并发送", self.prompt),
                                      ("send_topic", "发到话题对话", self.prompt)):
            fields = {"title": "主题", "topic_id": "topic-3", "thread_id": "conv-2",
                      "source_thread_id": "source-1", "conversation_title": "旧标题",
                      "source_provider": "claude-code", "prompt": message}
            cases.append((action, fields, verb, "主题", paths + ["topic-3　conv-2　source-1　「旧标题」　claude-code"],
                          message, codex))
        self.assertEqual({case[0] for case in cases}, set(project_consent._ACTIONS))
        for action, fields, verb, headline, facts, message, target in cases:
            with self.subTest(action=action, headline=headline, target=target):
                fields = {"project": self.project, "provider": "codex", **fields}
                request = self.capture(project_consent.confirm, action, **fields)
                self.assert_description(request, verb, headline, facts, message, target)

    def test_list_summary_keeps_every_location_available_for_review(self):
        projects = [Path.home() / name for name in ("Alpha", "Bravo", "Charlie", "Delta")]
        request = self.capture(project_consent.confirm, "list_projects", project=projects,
                               roots=(str(Path.home() / "Echo"),))
        view = daily_consent.describe(*request)
        self.assertEqual(view["verb"], "列出项目")
        self.assertEqual(view["headline"], "5 个项目")
        self.assertEqual(view["facts"], ["~/Alpha", "~/Bravo", "~/Charlie", "另 2 个　~/Delta　~/Echo/"])
        self.assertIsNone(view["message"])
        self.assertIsNone(view["to"])
        self.assert_complete(view, request[1])

    def test_route_facts_precede_path_and_ids(self):
        fields = {"project": self.project, "provider": "codex", "title": "验收", "thread_id": "t", "prompt": self.prompt,
                  "writer": "ChatGPT App", "destination": "Attached conversation; independent fork if attachment is unavailable"}
        request = self.capture(project_consent.confirm, "continue_thread", **fields)
        self.assertEqual(daily_consent.describe(*request)["facts"],
                         ["写入：附属对话（无法附属时新建独立对话）　当前占用：ChatGPT App", self.path, "t"])

    def test_daily_json_descriptions(self):
        project = str(self.project)
        dsh = {"key": "dsh", "name": "DSH"}
        claude = {"key": "claude-code", "name": "Claude"}
        review = "Review or complete this earlier AutoSwarm request?"
        cases = [
            ("List authorized projects?", {"root": project, "provider": "claude-code", "name": "筛选"},
             "列出项目", "产品学习", [self.path + "/", "「筛选」"], None, claude),
            ("List authorized projects?", {}, "列出项目", "已授权的项目", [], None, None),
            (review, {"project": project, "provider": "dsh", "title": "重试", "request_id": "req-1",
                      "project_id": "project-3", "thread_id": "conv-2", "prompt": self.prompt, "cursor": "page-4"},
             "处理先前请求", "重试", [self.path, "req-1　conv-2　project-3　page-4"], self.prompt, dsh),
            (review, {"parent": project, "name": "子目录", "request_id": "req-1"},
             "处理先前请求", "子目录", [self.path, "req-1"], None, None),
            (review, {"parent": project}, "处理先前请求", "产品学习", [self.path], None, None),
            ("Read this AutoSwarm receipt?", {"project": project, "receipt_id": "receipt-2", "request_id": "req-1"},
             "查看回执", "产品学习", [self.path, "receipt-2　req-1"], None, None),
        ]
        for heading, fields, verb, headline, facts, message, target in cases:
            with self.subTest(heading=heading, headline=headline):
                self.assert_description(self.capture(confirm_read, heading, fields),
                                        verb, headline, facts, message, target)

    def test_unrecognized_input_falls_back_to_complete_details(self):
        find = "Find conversations in this project?"
        daily = "List authorized projects?"
        valid = 'Project: "/example"\nProvider: "codex"'
        cases = [("New heading?", valid), (find, valid + "\nmalformed"), (find, valid + '\nFuture: "value"'),
                 (find, valid + '\nTitle:   "value"'), (find, valid + '\nTitle: "value"\r'),
                 (find, valid + "\nTitle: 42"), (daily, '{"provider":"codex","new":"value"}'),
                 (daily, '{"name":42}'), (daily, '["one"]'), (daily, '{"name":'),
                 (daily, '{"name":"first","name":"second"}')]
        for heading, details in cases:
            with self.subTest(details=details):
                self.assertEqual(daily_consent.describe(heading, details),
                                 {"verb": "", "headline": heading, "facts": [],
                                  "message": details.replace("\r", "⟨U+000D⟩"), "to": None})
        with patch.object(daily_consent, "_path", side_effect=RuntimeError("failed to translate")):
            self.assertEqual(daily_consent.describe(find, valid),
                             {"verb": "", "headline": find, "facts": [], "message": valid, "to": None})

    def test_hidden_characters_in_fields_and_raw_fallback(self):
        title = "前\u202e\u200b\x07\n\t后"
        request = self.capture(project_consent.confirm, "create_thread", project=self.project, title=title,
                               project_id="p\u2028\u2029", prompt="一\n\t二\u202e\r", provider="新\u200b宿主")
        view = daily_consent.describe(*request)
        self.assertEqual(view["headline"], "前⟨U+202E⟩⟨U+200B⟩⟨U+0007⟩⟨U+000A⟩⟨U+0009⟩后")
        self.assertEqual(view["facts"], [self.path, "p⟨U+2028⟩⟨U+2029⟩"])
        self.assertEqual(view["message"], "一\n\t二⟨U+202E⟩⟨U+000D⟩")
        self.assertEqual(view["to"], {"key": "新\u200b宿主", "name": "新⟨U+200B⟩宿主"})
        fallback = daily_consent.describe("未知\u200b", "第一行\n\t第二行\u202e")
        self.assertEqual(fallback["headline"], "未知⟨U+200B⟩")
        self.assertEqual(fallback["message"], "第一行\n\t第二行⟨U+202E⟩")

    def test_run_dialog_serializes_v2_and_preserves_legacy_input(self):
        request = self.capture(project_consent.confirm, "continue_thread", project=self.project,
                               provider="codex", title="接入验收", thread_id="conv-2", prompt=self.prompt)
        result = completion(b"1001\n")
        with patch.dict(os.environ, {"AUTOSWARM_PARENT": '{"host":"claude-code"}'}), \
                patch.object(subprocess, "run", return_value=result) as run:
            before = time.time()
            self.assertIs(daily_consent.run_dialog(*request), result)
            after = time.time()
        run.assert_called_once()
        command, = run.call_args.args
        dialog = Path(__file__).with_name("daily_dialog.js")
        self.assertEqual(command, ["/usr/bin/osascript", "-l", "JavaScript", str(dialog)])
        self.assertEqual(run.call_args.kwargs["timeout"], 120)
        self.assertTrue(run.call_args.kwargs["capture_output"])
        payload = json.loads(run.call_args.kwargs["input"])
        deadline = payload.pop("deadline")
        self.assertLessEqual(before + 120, deadline)
        self.assertLessEqual(deadline, after + 120)
        self.assertEqual(payload, {"version": 2, "heading": request[0], "details": request[1], "timeout": 120,
                                   "from": {"key": "claude-code", "name": "Claude"},
                                   "to": {"key": "codex", "name": "Codex"}, "verb": "续接对话并发送",
                                   "headline": "接入验收", "facts": [self.path, "conv-2"], "message": self.prompt})


class RelayRequesterTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        daily_consent.note_client(None)
        daily_consent._host_agent.cache_clear()
        self.addCleanup(daily_consent.note_client, None)
        self.addCleanup(daily_consent._host_agent.cache_clear)

    @staticmethod
    def ps_output(command, output, options):
        if not (options.get("text") or options.get("encoding") or options.get("universal_newlines")):
            output = output.encode()
        return subprocess.CompletedProcess(command, 0, output, None)

    def test_host_agent_process_chains_and_cache(self):
        cases = [
            ("/Applications/Claude.app/Contents/Helpers/disclaimer", "claude-code", "Claude"),
            ("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex", "codex", "Codex"),
            ("/Applications/Codex.app/Contents/Helpers/helper", "codex", "Codex"),
            ("/Applications/DSH Desktop.app/Contents/MacOS/helper", "dsh", "DSH"),
            ("/opt/bin/codex", "codex", "Codex"), ("/opt/bin/claude", "claude-code", "Claude"),
            ("/opt/bin/dsh", "dsh", "DSH"), ("/opt/bin/not-codex", None, None),
        ]
        for executable, key, name in cases:
            with self.subTest(executable=executable):
                daily_consent._host_agent.cache_clear()

                def ps(command, **options):
                    self.assertEqual(command[1:-1], ["-o", "ppid=,comm=", "-p"])
                    output = {"30": "  20 /M-dM-:M-'/python\n", "20": f"  1 {executable}\n"}[command[-1]]
                    return self.ps_output(command, output, options)

                with patch.object(os, "getppid", return_value=30), patch.object(subprocess, "run", side_effect=ps) as run:
                    expected = {"key": key, "name": name} if key else None
                    self.assertEqual(daily_consent.requester(), expected)
                    self.assertEqual(daily_consent.requester(), expected)
                    self.assertEqual(run.call_count, 2)

    def test_host_agent_stops_at_limit_and_handles_ps_error(self):
        def ps(command, **options):
            return self.ps_output(command, f"{int(command[-1]) - 1} /opt/helper\n", options)

        with patch.object(os, "getppid", return_value=40), patch.object(subprocess, "run", side_effect=ps) as run:
            self.assertIsNone(daily_consent._host_agent())
            self.assertEqual(run.call_count, 15)
        daily_consent._host_agent.cache_clear()
        with patch.object(os, "getppid", return_value=40), patch.object(subprocess, "run", side_effect=OSError):
            self.assertIsNone(daily_consent._host_agent())

    def test_mcp_display_name_cannot_claim_a_receipt_host(self):
        with patch.object(daily_consent, "_host_agent", return_value=None):
            daily_consent.note_client({"name": "Claude"})
            self.assertEqual(daily_consent.requester()["key"], "claude-code")
            self.assertIsNone(daily_consent.requester_host())

    def test_requester_priority_and_client_names(self):
        def ps(command, **options):
            return self.ps_output(command, "  1 /opt/bin/codex\n", options)

        daily_consent.note_client({"name": "DeepSeek Desktop"})
        with patch.object(os, "getppid", return_value=40), patch.object(subprocess, "run", side_effect=ps) as run:
            with patch.dict(os.environ, {"AUTOSWARM_PARENT": '{"host":"claude-code"}'}):
                self.assertEqual(daily_consent.requester(), {"key": "claude-code", "name": "Claude"})
                run.assert_not_called()
            self.assertEqual(daily_consent.requester(), {"key": "codex", "name": "Codex"})
        with patch.object(daily_consent, "_host_agent", return_value=None):
            for client, key, name in [("Claude Desktop", "claude-code", "Claude"), ("Codex CLI", "codex", "Codex"),
                                      ("ChatGPT Agent", "codex", "Codex"), ("DSH client", "dsh", "DSH"),
                                      ("DeepSeek", "dsh", "DSH"), ("unknown", None, None),
                                      ("x" * 100 + "Claude", None, None), (None, None, None)]:
                with self.subTest(client=client):
                    daily_consent.note_client({"name": client, "version": "Codex"})
                    self.assertEqual(daily_consent.requester(), {"key": key, "name": name} if key else None)

    def test_initialize_records_client_without_spawning(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(subprocess, "run") as run:
            root = Path(tmp).resolve()
            for client in ({"name": "DSH Desktop", "version": "1"}, None):
                with self.subTest(client=client), patch.object(
                        daily_consent, "note_client", wraps=daily_consent.note_client) as note:
                    connection = DailyConnection(Records(root), [root])
                    params = {"protocolVersion": "2025-06-18"}
                    if client:
                        params["clientInfo"] = client
                    response = connection.reply({"jsonrpc": "2.0", "method": "initialize", "id": 1, "params": params})
                    self.assertIn("result", response)
                    note.assert_called_once_with(client)
                    with patch.object(daily_consent, "_host_agent", return_value=None):
                        self.assertEqual(daily_consent.requester(), {"key": "dsh", "name": "DSH"} if client else None)
            run.assert_not_called()


if __name__ == "__main__":
    if sys.argv[1:2] == ["hold"]:
        hold_dialog(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        unittest.main()
