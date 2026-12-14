"""Draft project selection uses isolated temporary state and a mocked native picker."""
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / "plugins/reference-native-test"
spec = importlib.util.spec_from_file_location("manual_project_server", ROOT / "server.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)
scopes = probe.sys.modules["project_scope"]


class ManualProjectTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="reference-project-test-")
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name).resolve()
        self.a, self.b = self.folder / "项目 A", self.folder / "项目 B"
        self.a.mkdir()
        self.b.mkdir()
        self.file_a, self.file_b = self.a / "a.txt", self.b / "b.txt"
        self.file_a.write_text("A reference")
        self.file_b.write_text("B reference")
        self.meta = {"threadId": "draft-A", "plugin_id": "reference-panel"}
        for target, name, value in [
            (probe, "LIST_DIR", self.folder / "state/lists"),
            (probe, "LOG", self.folder / "state/diagnostics/native-panel.jsonl"),
            (probe, "PICKER_LOG", self.folder / "state/diagnostics/file-picker.jsonl"),
            (probe, "PROJECTS", probe.ProjectScopes()),
            (probe, "STORE", probe.ReferenceStore()),
        ]:
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("REFERENCE_PROJECT_ROOT", None)
        lookup = patch.object(scopes, "codex_thread_project", return_value=None)
        self.lookup = lookup.start()
        self.addCleanup(lookup.stop)
        warm = patch.object(probe.PICKER, "warm")
        warm.start()
        self.addCleanup(warm.stop)

    def call(self, name, args=None, meta=None):
        return probe.dispatch("tools/call", {"name": name, "arguments": args or {},
                                             "_meta": self.meta if meta is None else meta})

    def read(self, meta=None):
        result = self.call("read_probe_context", meta=meta)
        self.assertFalse(result.get("isError"), result)
        return result["structuredContent"]

    def seed(self, root, file):
        owner = "project:path:" + str(root)
        probe.STORE.save(owner, [{"path": str(file), "category": "Existing"}], 0)

    def choose(self, root, scope=None, meta=None):
        scope = scope or self.read(meta)
        returned = {"status": "selected", "source": "NSOpenPanel", "paths": [str(root)]}
        with patch.object(probe.PICKER, "select_project", return_value=returned):
            result = self.call("choose_reference_project", {"scopeId": scope["scopeId"]}, meta)
        self.assertFalse(result.get("isError"), result)
        self.assertEqual(result["structuredContent"]["selection"]["status"], "selected")
        return self.read(meta)

    def automatic(self, root):
        self.lookup.return_value = {"root": str(root), "source": "codex-thread"}
        probe.PROJECTS = probe.ProjectScopes()

    def test_new_draft_loads_existing_shelf_without_importing_conversation(self):
        self.seed(self.a, self.file_a)
        probe.STORE.save("draft-A", [{"path": str(self.file_b)}], 0)
        initial = self.read()
        self.assertEqual(initial["projectLookup"], "failed")
        selected = self.choose(self.a, initial)
        self.assertEqual(selected["projectLookup"], "manual")
        self.assertEqual(selected["project"]["source"], "manual-selection")
        self.assertEqual(selected["project"]["root"], str(self.a))
        self.assertEqual([f["path"] for f in selected["references"]], [str(self.file_a)])
        self.assertEqual(selected["references"][0]["category"], "Existing")
        self.assertFalse((probe.LIST_DIR / "thread-projects").exists())
        binding = next((probe.LIST_DIR / "manual-projects").glob("*.json"))
        self.assertEqual(stat.S_IMODE(binding.stat().st_mode), 0o600)
        self.assertEqual(probe.STORE.load("draft-A")[1][0]["path"], str(self.file_b))

    def test_binding_survives_restart_and_is_isolated_by_chat(self):
        self.seed(self.a, self.file_a)
        first = self.choose(self.a)
        probe.PROJECTS = probe.ProjectScopes()
        probe.STORE = probe.ReferenceStore()
        self.assertEqual(self.read()["scopeId"], first["scopeId"])
        other = self.read({"threadId": "draft-B", "plugin_id": "reference-panel"})
        self.assertEqual(other["listScope"], "conversation")
        self.assertEqual(other["references"], [])

    def test_switching_manual_projects_loads_each_without_merging(self):
        self.seed(self.a, self.file_a)
        self.seed(self.b, self.file_b)
        a = self.choose(self.a)
        b = self.choose(self.b, a)
        self.assertEqual([f["path"] for f in b["references"]], [str(self.file_b)])
        again = self.choose(self.a, b)
        self.assertEqual([f["path"] for f in again["references"]], [str(self.file_a)])

    def test_automatic_same_or_different_project_takes_over_without_manual_merge(self):
        for root, expected in [(self.a, self.file_a), (self.b, self.file_b)]:
            with self.subTest(root=root):
                self.lookup.return_value = None
                probe.PROJECTS = probe.ProjectScopes()
                # Separate drafts ensure no automatic relocation was observed.
                self.meta = {"threadId": "draft-" + root.name, "plugin_id": "reference-panel"}
                for folder, file in [(self.a, self.file_a), (self.b, self.file_b)]:
                    if not probe.STORE.path("project:path:" + str(folder)).exists():
                        self.seed(folder, file)
                chosen = self.choose(self.a)
                self.automatic(root)
                auto = self.read()
                self.assertEqual(auto["projectLookup"], "resolved")
                self.assertEqual(auto["project"]["source"], "codex-thread")
                self.assertEqual([f["path"] for f in auto["references"]], [str(expected)])
                if root != self.a:
                    stale = self.call("save_reference_list", {"scopeId": chosen["scopeId"],
                                      "baseRevision": chosen["listRevision"], "references": []})
                    self.assertEqual(stale["structuredContent"]["error"]["code"], "scope-changed")

    def test_manual_scope_supports_save_import_and_preview_with_existing_guards(self):
        selected = self.choose(self.a)
        media = self.a / "clip.mp4"
        media.write_bytes(b"bounded fixture media")
        imported = self.call("import_reference_files", {"scopeId": selected["scopeId"],
                                                        "paths": [str(self.file_a), str(media)]})
        self.assertFalse(imported.get("isError"), imported)
        preview = self.call("prepare_reference_preview", {"path": str(self.file_a)})
        self.assertEqual(preview["_meta"]["referencePreview"]["text"], "A reference")
        media_preview = self.call("prepare_reference_preview", {"path": str(media)})
        lease = media_preview["_meta"]["referencePreview"]["leaseId"]
        chunk = self.call("read_reference_preview_chunk", {"leaseId": lease, "offset": 0})
        self.assertEqual(chunk["_meta"]["referenceChunk"]["byteLength"], media.stat().st_size)
        self.choose(self.b, self.read())
        rejected = self.call("prepare_reference_preview", {"path": str(self.file_a)})
        self.assertEqual(rejected["structuredContent"]["error"]["code"], "not-listed")
        old = self.call("read_reference_preview_chunk", {"leaseId": lease, "offset": 0})
        self.assertTrue(old.get("isError"), old)
        probe.PREVIEWS.close()

    def test_cancel_and_clear_leave_reference_lists_unchanged(self):
        self.seed(self.a, self.file_a)
        selected = self.choose(self.a)
        with patch.object(probe.PICKER, "select_project", return_value={"status": "cancelled"}):
            cancelled = self.call("choose_reference_project", {"scopeId": selected["scopeId"]})
        self.assertEqual(cancelled["structuredContent"]["selection"]["status"], "cancelled")
        self.assertEqual(self.read()["scopeId"], selected["scopeId"])
        clear = self.call("clear_reference_project", {"scopeId": selected["scopeId"]})
        self.assertEqual(clear["structuredContent"], {"cleared": True})
        self.assertEqual(self.read()["listScope"], "conversation")
        stale = self.call("clear_reference_project", {"scopeId": selected["scopeId"]})
        self.assertEqual(stale["structuredContent"]["error"]["code"], "scope-changed")
        self.assertEqual(probe.STORE.load("project:path:" + str(self.a))[1][0]["path"], str(self.file_a))

    def test_invalid_or_stale_selection_cannot_change_scope(self):
        initial = self.read()
        with patch.object(probe.PICKER, "select_project") as picker:
            stale = self.call("choose_reference_project", {"scopeId": "outdated"})
        self.assertEqual(stale["structuredContent"]["error"]["code"], "scope-changed")
        picker.assert_not_called()
        for paths in [[], [str(self.file_a)], [str(self.folder / "missing")],
                      [str(self.a), str(self.b)], ["relative"], [None]]:
            with self.subTest(paths=paths), patch.object(probe.PICKER, "select_project", return_value={
                    "status": "selected", "source": "NSOpenPanel", "paths": paths}):
                invalid = self.call("choose_reference_project", {"scopeId": initial["scopeId"]})
            self.assertEqual(invalid["structuredContent"]["error"]["code"], "invalid-project")
        self.assertEqual(self.read()["scopeId"], initial["scopeId"])

    def test_directory_aliases_are_normalized_without_scanning(self):
        alias = self.folder / "alias"
        alias.symlink_to(self.a, target_is_directory=True)
        selected = self.choose(alias)
        self.assertEqual(selected["project"]["root"], str(self.a))

    def test_selection_rechecks_scope_after_native_picker_returns(self):
        initial = self.read()

        def pick():
            self.automatic(self.b)
            return {"status": "selected", "source": "NSOpenPanel", "paths": [str(self.a)]}

        with patch.object(probe.PICKER, "select_project", side_effect=pick):
            changed = self.call("choose_reference_project", {"scopeId": initial["scopeId"]})
        self.assertEqual(changed["structuredContent"]["error"]["code"], "scope-changed")
        self.assertFalse((probe.LIST_DIR / "manual-projects").exists())
        self.assertEqual(self.read()["project"]["root"], str(self.b))

    def test_no_chat_identity_and_resolved_projects_do_not_open_picker(self):
        anonymous = self.read({})
        with patch.object(probe.PICKER, "select_project") as picker:
            result = self.call("choose_reference_project", {"scopeId": anonymous["scopeId"]}, {})
            self.assertEqual(result["structuredContent"]["error"]["code"], "no-owner")
            self.automatic(self.a)
            automatic = self.read()
            result = self.call("choose_reference_project", {"scopeId": automatic["scopeId"]})
            self.assertEqual(result["structuredContent"]["error"]["code"], "project-resolved")
        picker.assert_not_called()

    def test_tools_are_app_only_and_picker_failures_are_reported(self):
        descriptors = {tool["name"]: tool for tool in probe.TOOLS}
        for name in ("choose_reference_project", "clear_reference_project", "transfer_reference_project"):
            self.assertEqual(descriptors[name]["_meta"]["ui"]["visibility"], ["app"])
            self.assertFalse(descriptors[name]["annotations"]["readOnlyHint"])
        initial = self.read()
        for error in (TimeoutError(), OSError("fixture unavailable")):
            with patch.object(probe.PICKER, "select_project", side_effect=error):
                result = self.call("choose_reference_project", {"scopeId": initial["scopeId"]})
            self.assertEqual(result["structuredContent"]["error"]["code"], "picker")

    def test_project_picker_runs_on_its_executor_and_host_cancel_is_not_blocked(self):
        initial = self.read()
        started, release = threading.Event(), threading.Event()

        def pick():
            started.set()
            self.assertTrue(release.wait(2), "project picker blocked host cancellation")
            return {"status": "cancelled"}

        def requests():
            yield json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "choose_reference_project", "arguments": {"scopeId": initial["scopeId"]},
                "_meta": self.meta}}) + "\n"
            self.assertTrue(started.wait(1))
            yield json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}) + "\n"
            yield json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled",
                              "params": {"requestId": 1}}) + "\n"

        output = io.StringIO()
        with patch.object(probe.PICKER, "select_project", side_effect=pick), \
                patch.object(probe.PICKER, "cancel", side_effect=release.set) as cancel, \
                patch.object(probe.PICKER, "shutdown"):
            probe.serve(requests(), output)
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(rows[0]["id"], 2)
        self.assertTrue(all("result" in row for row in rows))
        cancel.assert_called_once()

    def test_native_project_command_shares_busy_and_cold_start_cancellation_guards(self):
        helper = probe.NativePicker()
        helper.request_lock.acquire()
        try:
            with self.assertRaises(BlockingIOError):
                helper.select_project()
        finally:
            helper.request_lock.release()
        writes = []

        class Process:
            stdin = type("Input", (), {"write": lambda self, text: writes.append(text),
                                       "flush": lambda self: None})()

            def poll(self):
                return None

        def warm():
            helper.process = Process()
            return True

        with patch.object(helper, "_warm", side_effect=warm), \
                patch.object(helper, "_wait_ready", side_effect=lambda *_: helper.cancel()):
            result = helper.select_project()
        self.assertEqual(result["status"], "cancelled")
        self.assertNotIn("select-project\n", writes)


if __name__ == "__main__":
    unittest.main()
