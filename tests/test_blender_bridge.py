import io
import json
import os
import subprocess
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import blender_bridge as bridge


class BlenderBridgeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.allowed = self.base / "allowed"
        self.other = self.base / "other"
        self.outside = self.base / "allowed-neighbor"
        for directory in (self.allowed, self.other, self.outside):
            directory.mkdir()
        setting = os.pathsep.join(map(str, (self.allowed, self.other)))
        environment = patch.dict(os.environ, {"BLENDER_BRIDGE_ALLOWED_DIRS": setting})
        environment.start()
        self.addCleanup(environment.stop)

    def test_allowlisted_roots_and_default_workspace(self):
        for root in (self.allowed, self.other):
            target = str(root / "part.BLEND")
            self.assertEqual(bridge._validate_payload("snapshot", {"path": target}), {"path": target})
        with patch.dict(os.environ), patch.object(bridge, "_state_dir", return_value=str(self.base)):
            os.environ.pop("BLENDER_BRIDGE_ALLOWED_DIRS")
            workspace = self.base / "workspace"
            workspace.mkdir()
            self.assertEqual(bridge._validate_path(str(workspace / "live.blend"), ".blend"),
                             str(workspace / "live.blend"))
            with self.assertRaises(bridge.RequestError):
                bridge._validate_path(str(self.allowed / "live.blend"), ".blend")

    def test_relative_empty_and_parent_traversal_are_rejected(self):
        for target in ("", "local.blend", self.allowed / ".." / self.outside.name / "outside.blend",
                       self.allowed / ".." / self.allowed.name / "inside.blend",
                       self.outside / "outside.blend"):
            with self.subTest(target=target), self.assertRaises(bridge.RequestError):
                bridge._validate_payload("snapshot", {"path": str(target)})

    def test_directory_link_cannot_escape_allowlist(self):
        link = self.allowed / "link"
        try:
            link.symlink_to(self.outside, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", link, self.outside],
                           check=True, capture_output=True)
        with self.assertRaises(bridge.RequestError):
            bridge._validate_path(str(link / "absent.blend"), ".blend")

    def test_extensions_are_limited_by_operation(self):
        target = self.allowed / "output.blend"
        target.touch()
        for operation, payload in (
            ("snapshot", {"path": str(target.with_suffix(".py"))}),
            ("snapshot", {"path": str(target.with_suffix(".glb"))}),
            ("load", {"path": str(target.with_suffix(".glb"))}),
            ("load", {"path": str(target), "backup": str(target.with_suffix(".glb"))}),
            ("load", {"path": str(target), "backup": str(self.outside / "backup.blend")}),
            ("export", {"path": str(target)}),
        ):
            with self.subTest(operation=operation, payload=payload), self.assertRaises(bridge.RequestError):
                bridge._validate_payload(operation, payload)
        self.assertEqual(bridge._validate_path(str(target.with_suffix(".glb")), ".glb"),
                         str(target.with_suffix(".glb")))

    def handler(self, token="known-token", length="0", body=b""):
        handler = bridge._Handler.__new__(bridge._Handler)
        handler.path = "/snapshot"
        handler.headers = Message()
        if token is not None:
            handler.headers["X-Bridge-Token"] = token
        if length is not None:
            handler.headers["Content-Length"] = length
        handler.rfile = io.BytesIO(body)
        handler.server = SimpleNamespace(token="known-token")
        handler._send = Mock()
        return handler

    def test_auth_rejects_wrong_and_missing_tokens_before_dispatch(self):
        with patch.object(bridge, "_submit") as submit:
            for token in ("wrong-token", None, ""):
                with self.subTest(token=token):
                    handler = self.handler(token)
                    handler.do_POST()
                    self.assertEqual(handler._send.call_args.args[0], 401)
                    self.assertEqual(handler.rfile.tell(), 0)
            submit.assert_not_called()
        with patch.object(bridge.hmac, "compare_digest", wraps=bridge.hmac.compare_digest) as compare:
            self.assertTrue(bridge._valid_token("known-token", "known-token"))
            compare.assert_called_once()

    def test_invalid_content_length_rejected_before_read(self):
        with patch.object(bridge, "_submit") as submit:
            for length, status in ((None, 400), ("-1", 400), ("NaN", 400), ("65537", 413), ("9" * 4400, 413)):
                with self.subTest(length=length):
                    handler = self.handler(length=length, body=b"ignore")
                    handler.do_POST()
                    self.assertEqual(handler._send.call_args.args[0], status)
                    self.assertEqual(handler.rfile.tell(), 0)
            submit.assert_not_called()
        self.assertEqual(bridge._content_length("65536"), 65_536)

    def test_handler_validates_path_before_dispatch(self):
        body = json.dumps({"path": str(self.allowed / "wrong.py")}).encode()
        handler = self.handler(length=str(len(body)), body=body)
        with patch.object(bridge, "_submit") as submit:
            handler.do_POST()
            self.assertEqual(handler._send.call_args.args[0], 400)
            submit.assert_not_called()

    def test_load_saves_backup_then_opens_with_scripts_disabled(self):
        target = self.allowed / "output.blend"
        backup = self.other / "backup.blend"
        target.touch()
        with patch.object(bridge, "bpy") as bpy:
            bpy.data.filepath = str(target)
            bpy.data.objects = []
            bpy.ops.wm.save_as_mainfile.return_value = {"FINISHED"}
            bpy.ops.wm.open_mainfile.return_value = {"FINISHED"}
            status, body = bridge._execute("load", {"path": str(target), "backup": str(backup)})
            self.assertEqual(status, 200)
            self.assertEqual(body["data"]["backup"], str(backup))
            self.assertEqual([call[0] for call in bpy.ops.wm.mock_calls], ["save_as_mainfile", "open_mainfile"])
            bpy.ops.wm.save_as_mainfile.assert_called_once_with(filepath=str(backup), copy=True)
            bpy.ops.wm.open_mainfile.assert_called_once_with(filepath=str(target), use_scripts=False)

    def test_backup_failure_prevents_loading_and_hides_internal_error(self):
        target = self.allowed / "output.blend"
        target.touch()
        with patch.object(bridge, "bpy") as bpy:
            bpy.ops.wm.save_as_mainfile.side_effect = RuntimeError("private Blender details")
            status, body = bridge._execute("load", {"path": str(target), "backup": str(self.other / "backup.blend")})
            self.assertEqual(status, 500)
            self.assertEqual(body, {"ok": False, "error": "Blender could not complete the operation"})
            bpy.ops.wm.open_mainfile.assert_not_called()
