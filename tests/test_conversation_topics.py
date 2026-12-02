import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from autoswarm import conversation_topics as topics, handoff, messages
from autoswarm.desk import control
from autoswarm.records import Records, SwarmError, read_json, write_json


class ConversationTopicsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        self.records = Records(self.root / "records")
        env = {k: v for k, v in os.environ.items() if not k.startswith("AUTOSWARM_")
               and k not in {"CODEX_THREAD_ID", "CLAUDE_SESSION_ID"}}
        self.addCleanup((clear := patch.dict(os.environ, env, clear=True)).stop)
        clear.start()
        self.host()
        self.confirm = self.mock_patch(topics.project_consent, "confirm")

    def mock_patch(self, target, name, **kwargs):
        p = patch.object(target, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def host(self, native="source", provider="codex", workspace=True):
        os.environ.pop("AUTOSWARM_CALL_ID", None)
        os.environ["AUTOSWARM_PARENT"] = json.dumps({"host": provider, "session_id": native,
                                                      **({"workspace": str(self.workspace)} if workspace else {})})

    def begin(self, title="Design", key="begin"):
        return topics.begin(self.records, self.workspace, title, request_id=key)

    def link(self, target="dest", key="link"):
        return topics.link(self.records, self.workspace, "dsh", target, request_id=key)

    def current(self):
        return topics.current(self.records, self.workspace)

    def code(self, expected, operation):
        with self.assertRaises(SwarmError) as caught:
            operation()
        self.assertEqual(caught.exception.code, expected)

    def row(self, native="dest", workspace=None):
        return {"id": native, "workspace": str(workspace or self.workspace), "title": "Design",
                "preview": "PRIVATE TEST MESSAGE", "updated_at": 1}

    def worker(self, owner, provider="dsh", native="dest", digits="a", *, name="Worker"):
        call = "call_" + digits * 32
        task = {"provider": provider, "agent_id": call, "controller_id": owner, "call_id": call,
                "workspace": str(self.workspace)}
        write_json(self.records.call(call) / "task.json", task)
        write_json(self.records.call(call) / "handle.json", {"native_session_id": native})
        write_json(messages.agent_path(self.records, call) / "agent.json",
                   {"agent_id": call, "call_id": call, "owner_id": owner, "title": name, "name": name})
        return call

    def test_first_approval_exact_origin_and_idempotency(self):
        self.code("topic_not_linked", self.current)
        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(lambda _: self.begin(), range(2))
        self.assertEqual(first, second)
        self.assertEqual(first["origin"], {"provider": "codex", "thread_id": "source", "title": ""})
        self.confirm.assert_called_once_with("begin_topic", project=str(self.workspace), title="Design",
                                             provider="codex", thread_id="source")
        self.code("topic_request_conflict", lambda: self.begin("different"))
        self.code("topic_already_linked", lambda: self.begin("different", "other-request"))

    def test_same_name_or_directory_never_establish_membership(self):
        one = self.begin()
        self.host("another")
        self.code("topic_not_linked", self.current)
        two = self.begin()
        self.assertNotEqual(one["topic_id"], two["topic_id"])
        self.assertCountEqual([v["topic_id"] for v in topics.desk_topics(self.records)],
                              [one["topic_id"], two["topic_id"]])

    def test_no_fallback_to_shared_project_service(self):
        self.begin()
        del os.environ["AUTOSWARM_PARENT"]
        self.code("topic_identity_unavailable", self.current)
        self.code("topic_identity_unavailable", lambda: topics.workspace_for_actor(self.records))
        self.code("topic_identity_unavailable", lambda: self.begin("other"))

    def test_native_id_without_workspace_is_checked_after_consent_and_resolves_later(self):
        self.host(workspace=False)
        self.code("topic_not_linked", lambda: topics.workspace_for_actor(self.records))
        check = self.mock_patch(topics.codex_threads, "require_thread", return_value=self.row("source"))
        self.confirm.side_effect = SwarmError("consent_denied", "declined")
        self.code("consent_denied", self.begin)
        check.assert_not_called()
        self.confirm.side_effect = None
        self.assertEqual(self.begin()["origin"]["title"], "Design")
        self.assertEqual(topics.workspace_for_actor(self.records), str(self.workspace))
        self.assertEqual(self.current()["source_thread_id"], "source")

    def test_exact_target_verification_no_private_text_and_reverse_lookup(self):
        self.begin()
        check = self.mock_patch(topics.native_handoff_threads, "require_thread", return_value=self.row())
        linked = self.link()
        self.confirm.assert_called_with("link_topic", project=str(self.workspace), title="Design",
                                        topic_id=linked["topic_id"], provider="dsh", thread_id="dest")
        self.assertEqual(self.link(), linked)
        check.assert_called_once()
        self.assertNotIn("PRIVATE", topics._registry(self.records).read_text())
        self.host("dest", "dsh")
        self.assertEqual(self.current()["topic_id"], linked["topic_id"])
        self.assertEqual(self.current()["source_provider"], "dsh")

    def test_denial_or_changed_project_during_consent_creates_no_state(self):
        def replace(*_args, **_kwargs):
            self.workspace.rename(self.root / "old")
            self.workspace.mkdir()
        self.confirm.side_effect = replace
        self.code("project_changed", self.begin)
        self.assertFalse(topics._registry(self.records).exists())

    def test_previous_directory_identity_never_adopts_replacement(self):
        self.begin()
        self.workspace.rename(self.root / "old")
        self.workspace.mkdir()
        self.code("topic_workspace_mismatch", self.current)
        self.assertEqual(topics.desk_topics(self.records), [])

    def test_unrelated_caller_cannot_claim_another_topic_endpoint(self):
        source = self.begin()
        self.mock_patch(topics.native_handoff_threads, "require_thread", return_value=self.row())
        self.link()
        self.host("second")
        second = self.begin()
        self.code("topic_binding_conflict", self.link)
        self.assertEqual(len(self.current()["bindings"]), 1)
        self.assertNotEqual(source["topic_id"], second["topic_id"])

    def test_competing_links_to_same_provider_have_only_one_winner(self):
        self.begin()
        self.mock_patch(topics.native_handoff_threads, "require_thread",
                        side_effect=lambda _r, _s, native, **kw: self.row(native))
        def try_link(native):
            try:
                return self.link(native, native)["topic_id"]
            except SwarmError as exc:
                return exc.code
        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(try_link, ["one", "two"]))
        self.assertEqual(outcomes.count("topic_binding_conflict"), 1)
        self.assertEqual(len(self.current()["bindings"]), 2)

    def test_wrong_native_directory_and_denial_never_register_target(self):
        self.begin()
        lookup = self.mock_patch(topics.native_handoff_threads, "require_thread", return_value=self.row(workspace=self.root))
        self.confirm.side_effect = SwarmError("consent_denied", "declined")
        self.code("consent_denied", self.link)
        lookup.assert_not_called()
        self.confirm.side_effect = None
        self.code("topic_workspace_mismatch", self.link)
        self.assertEqual(len(self.current()["bindings"]), 1)

    def test_child_cannot_enumerate_or_link_ungranted_targets(self):
        self.begin()
        owner = handoff._source(self.records, str(self.workspace))[0]["agent_id"]
        worker = self.worker(owner)
        self.link()
        # Link a human-approved native conversation before returning to the child.
        self.mock_patch(topics.native_handoff_threads, "require_thread", return_value=self.row("private"))
        topics.link(self.records, self.workspace, "claude-code", "private", request_id="extra")
        os.environ["AUTOSWARM_CALL_ID"] = worker
        self.assertEqual([e["thread_id"] for e in self.current()["bindings"]], ["source", "dest"])
        self.code("topic_target_unavailable", lambda: topics.link(self.records, self.workspace, "claude-code",
                                                                  "private", request_id="attempt"))

    def test_creation_reservation_survives_restart_and_child_can_immediately_return(self):
        tid = self.begin()["topic_id"]
        owner = handoff._source(self.records, str(self.workspace))[0]["agent_id"]
        call = "call_" + "a" * 32
        with topics.slot_lease(self.records, tid, "dsh"):
            topics.reserve_slot(self.records, tid, "dsh", sender=owner, request_id="r", call_id=call)
        self.worker(owner)
        self.code("topic_binding_pending", self.link)
        self.assertEqual(topics.read_slot(Records(self.records.home), tid, "dsh")["call_id"], call)
        os.environ["AUTOSWARM_CALL_ID"] = call
        self.assertEqual(self.current()["topic_id"], tid)
        self.assertIsNone(topics.read_slot(self.records, tid, "dsh"))
        self.host()
        with topics.slot_lease(self.records, tid, "dsh"):
            complete = topics.bind_created(self.records, self.workspace, tid, "dsh", "dest", title="Design", call_id=call)
        self.assertEqual(len(complete["bindings"]), 2)

    def test_ambiguous_and_unrelated_workers_do_not_claim_pending_slot(self):
        tid = self.begin()["topic_id"]
        owner = handoff._source(self.records, str(self.workspace))[0]["agent_id"]
        reserved = "call_" + "a" * 32
        topics.reserve_slot(self.records, tid, "dsh", sender=owner, request_id="r", call_id=reserved)
        other = self.worker(owner, native="other", digits="b")
        os.environ["AUTOSWARM_CALL_ID"] = other
        self.code("topic_not_linked", self.current)
        self.worker(owner)
        os.environ["AUTOSWARM_CALL_ID"] = reserved
        write_json(self.records.call(reserved) / "result.json", {"native_session_id": "changed"})
        self.code("topic_identity_unavailable", self.current)
        self.assertEqual(topics.read_slot(self.records, tid, "dsh")["call_id"], reserved)

    def test_desk_selection_requires_owned_native_conversation(self):
        controller = control.initialize(self.records)["controller_id"]
        worker = self.worker(controller)
        record = topics.begin_desk(self.records, self.workspace, "Desk title", agent_id=worker, request_id="d")
        self.assertEqual(record["source_thread_id"], "dest")
        self.assertEqual(topics.desk_topics(self.records)[0]["topic_id"], record["topic_id"])
        other = self.worker("main_" + "f" * 32, native="other", digits="b")
        self.code("topic_identity_unavailable", lambda: topics.begin_desk(
            self.records, self.workspace, "X", agent_id=other, request_id="x"))
        os.environ["AUTOSWARM_CALL_ID"] = worker
        self.code("desk_context_conflict", lambda: topics.begin_desk(
            self.records, self.workspace, "X", agent_id=worker, request_id="x"))

    def test_failed_or_unconfirmed_codex_call_cannot_join_a_reserved_topic(self):
        self.host("first", "dsh")
        tid = self.begin()["topic_id"]
        sender = handoff._source(self.records, str(self.workspace))[0]["agent_id"]
        call = self.worker(sender, provider="codex")
        reservation = {"sender": sender, "request_id": "r", "call_id": call, "project_id": "native-project"}
        topics.reserve_slot(self.records, tid, "codex", **reservation)
        os.environ["AUTOSWARM_CALL_ID"] = call
        self.code("topic_binding_conflict", self.current)  # The provider confirmed no such project.
        folder = self.records.call(call)
        task = read_json(folder / "task.json")
        write_json(folder / "task.json", {**task, "project_id": "native-project"})
        self.code("topic_binding_pending", self.current)
        for error in ("native_title_failed", "native_project_mismatch"):
            write_json(folder / "result.json", {"native_session_id": "dest", "outcome": "failed", "error_code": error})
            self.code("topic_binding_conflict", self.current)
        self.assertEqual(topics.read_slot(self.records, tid, "codex"), reservation)
        self.assertEqual(len(topics.desk_topics(self.records)[0]["bindings"]), 1)

    def test_retained_native_id_takeover_cannot_read_topic_or_reuse_its_slot(self):
        self.begin()
        self.mock_patch(topics.native_handoff_threads, "require_thread", return_value=self.row())
        self.link()
        # An unrelated AutoSwarm caller now claims this previously external ID.
        unrelated = "main_" + "f" * 32
        call = self.worker(unrelated)
        os.environ["AUTOSWARM_CALL_ID"] = call
        self.code("topic_identity_unavailable", self.current)
        self.code("topic_identity_unavailable", self.begin)
        self.host()
        self.assertEqual([e["provider"] for e in self.current()["bindings"]], ["codex"])

    def test_completed_reservation_does_not_bind_another_project_or_overwrite_another_owner(self):
        tid = self.begin()["topic_id"]
        sender = handoff._source(self.records, str(self.workspace))[0]["agent_id"]
        call = self.worker(sender)
        topics.reserve_slot(self.records, tid, "dsh", sender=sender, request_id="r", call_id=call)
        # Parent observed the reservation, child finishes first, parent resumes with that observation.
        observed = topics.read_slot(self.records, tid, "dsh")
        os.environ["AUTOSWARM_CALL_ID"] = call
        self.current()
        self.host()
        topics.bind_created(self.records, self.workspace, tid, "dsh", "dest", title="Design", call_id=observed["call_id"])
        topics.release_slot(self.records, tid, "dsh", sender=sender, request_id="r")
        self.assertEqual(len(self.current()["bindings"]), 2)
        self.code("topic_binding_conflict", lambda: topics.bind_created(
            self.records, self.workspace, tid, "dsh", "changed", title="Design", call_id=observed["call_id"]))

    def test_custom_registered_desk_controller_can_select_its_own_chat(self):
        controller = control.initialize(self.records, "main_" + "e" * 32)["controller_id"]
        call = self.worker(controller)
        topic = topics.begin_desk(self.records, self.workspace, "Selected", agent_id=call,
                                  request_id="custom", controller=controller)
        self.assertEqual(topic["origin"]["thread_id"], "dest")

    def test_malformed_registry_never_replaced(self):
        self.begin()
        path = topics._registry(self.records)
        data = read_json(path)
        data["topics"]["broken"] = {}
        write_json(path, data)
        self.code("topic_registry_invalid", self.current)
        self.assertEqual(read_json(path), data)
        original = next(t for t in data["topics"].values() if t)
        unsafe = "../topic_" + "a" * 32
        write_json(path, {"version": 1, "requests": {}, "topics": {unsafe: {**original, "topic_id": unsafe}}})
        self.code("topic_registry_invalid", self.current)

    def test_distinct_native_host_instance_cannot_adopt_known_origin(self):
        self.begin()
        parent = json.loads(os.environ["AUTOSWARM_PARENT"])
        os.environ["AUTOSWARM_PARENT"] = json.dumps({**parent, "host_instance": "unrelated-instance"})
        self.code("topic_identity_unavailable", self.current)
