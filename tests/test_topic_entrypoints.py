"""Exercise the same topic from the Skill CLI and separate MCP connections."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from autoswarm import claude_handoff as mcp, cli, project_consent
from autoswarm.records import Records, SwarmError


class TopicEntrypoints(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.projects = root / "projects"
        self.project = self.projects / "Website"
        self.project.mkdir(parents=True)
        self.records = Records(root / "state")
        env = patch.dict(os.environ, {k: "" for k in (
            "CODEX_THREAD_ID", "CLAUDE_SESSION_ID", "AUTOSWARM_PARENT", "AUTOSWARM_CALL_ID")})
        env.start()
        self.addCleanup(env.stop)

    def origin(self, session):
        return patch.dict(os.environ, {"AUTOSWARM_PARENT": json.dumps(
            {"host": "claude-code", "session_id": session, "workspace": str(self.project)})})

    def command(self, *args):
        return cli.dispatch(cli.parse_args(["handoff", *args]), self.records)

    def test_identical_titles_remain_separate_after_reconnection(self):
        # The MCP connection represents the configured project root, not one active chat.
        connection = mcp.Connection(self.records, [], [self.projects])
        with patch.object(project_consent, "_decision", return_value="allowed") as decide:
            with self.origin("design-chat"):
                first = self.command("topic-begin", "--title", "Navigation", "--request-id", "register")
                self.assertEqual(connection.call("current_topic", {}), first)
            with self.origin("other-chat"):
                second = connection.call("begin_topic", {"title": "Navigation", "request_id": "register"})
                self.assertNotEqual(first["topic_id"], second["topic_id"])
                self.assertEqual(self.command("topic-current"), second)
            self.assertEqual(decide.call_count, 2)
        with self.origin("design-chat"):
            reconnected = mcp.Connection(self.records, [self.project])
            self.assertEqual(reconnected.call("current_topic", {})["topic_id"], first["topic_id"])
        # A shared connection does not acquire a chat identity from its previous caller.
        with self.assertRaises(SwarmError) as caught:
            connection.call("current_topic", {})
        self.assertEqual(caught.exception.code, "topic_identity_unavailable")
        self.assertFalse(connection.discovered)

    def test_inferred_and_selected_projects_respect_connector_scope(self):
        other = self.project.parent / "Other"
        other.mkdir()
        connection = mcp.Connection(self.records, [other])
        with self.origin("chat"), patch.object(project_consent, "_decision") as decide:
            with self.assertRaises(mcp.ToolError):
                connection.call("begin_topic", {"title": "Menu", "request_id": "start"})
            with self.assertRaises(SwarmError) as caught:
                connection.call("begin_topic", {"project": str(other), "title": "Menu", "request_id": "start"})
            self.assertEqual(caught.exception.code, "handoff_workspace_mismatch")
            decide.assert_not_called()

    def test_host_connector_configured_with_parent_only_keeps_exact_child(self):
        with self.origin("chat"):
            connection = mcp.Connection(self.records, [], [self.projects])
            self.assertEqual(connection.projects, [self.project])
            self.assertEqual(connection.roots, [])
            self.assertEqual(connection.topic_project(None), str(self.project))
            with self.assertRaises(mcp.ToolError):
                connection.project(str(self.projects / "Sibling"))

    def test_desktop_denial_for_existing_target_shows_exact_outbound_context(self):
        with self.origin("navigation"):
            with patch.object(project_consent, "_decision", return_value="allowed"):
                topic = self.command("topic-begin", "--title", "Navigation", "--request-id", "start")
            connection = mcp.Connection(self.records, [self.project])
            destination = {"id": "native-design", "workspace": str(self.project), "title": "Menu"}
            with patch("autoswarm.conversation_topics._native_row", return_value=destination), \
                    patch.object(project_consent, "_decision", return_value="allowed"):
                connection.call("link_topic_thread", {"provider": "codex", "thread_id": destination["id"],
                                                      "request_id": "link"})
            with patch.object(project_consent, "_decision", return_value="denied") as decide, \
                    patch("autoswarm.handoff.send") as send:
                with self.assertRaises(SwarmError) as caught:
                    connection.call("route_topic", {"provider": "codex", "prompt": "Review navigation",
                                                    "context": "Keep the existing labels", "request_id": "review"})
                self.assertEqual(caught.exception.code, "consent_denied")
                heading, body = decide.call_args.args
                self.assertEqual(heading, "Send this message to the conversation linked to this topic?")
                for value in (topic["topic_id"], str(self.project), "navigation", "native-design", "Menu",
                              "Review navigation", "Keep the existing labels"):
                    self.assertIn(value, body)
                send.assert_not_called()
            self.assertEqual(self.command("topic-status", "--request-id", "review")["state"], "denied")
