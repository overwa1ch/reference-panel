"""Per-conversation list store, error mapping and 0.5.0 backend fixes. No GUI is launched."""
import base64
import codecs
import importlib.util
import io
import json
import os
import pathlib
from pathlib import Path
import stat
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / "plugins/reference-native-test"
spec = importlib.util.spec_from_file_location("reference_store_server", ROOT / "server.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)
preview = probe.sys.modules["preview"]


def setUpModule():
    # A host may set a fixed root even when running tests from a terminal.
    environment = patch.dict(os.environ, REFERENCE_PROJECT_ROOT="")
    environment.start()
    unittest.addModuleCleanup(environment.stop)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        for name, value in [("LOG", self.folder / "runs/log.jsonl"), ("LIST_DIR", self.folder / "state/lists")]:
            patcher = patch.object(probe, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.file = self.folder / "参考 视频.mp4"
        self.file.write_bytes(b"fixture")

    def call(self, name, arguments=None, thread="A"):
        return probe.dispatch("tools/call", {"name": name, "arguments": arguments or {}, "_meta": {"threadId": thread}})

    def save(self, references, base, thread="A"):
        return self.call("save_reference_list", {"references": references, "baseRevision": base}, thread)["structuredContent"]["list"]

    def read(self, thread="A"):
        content = self.call("read_probe_context", thread=thread)["structuredContent"]
        return content["listRevision"], content["references"]

    def test_invalid_replacement_never_erases_the_last_good_list(self):
        self.save([{"path": str(self.file)}], 0)
        original = probe.STORE.path("A").read_bytes()
        for bad in (None, [], {}, {"path": "relative.txt"}, {"path": "/bad\x00file"}):
            with self.subTest(bad=bad):
                response = self.call("save_reference_list", {"references": [bad], "baseRevision": 1})
                self.assertEqual(response["structuredContent"]["error"]["code"], "invalid-reference")
                self.assertEqual(probe.STORE.path("A").read_bytes(), original)

    def test_invalid_persisted_state_cannot_be_silently_replaced(self):
        self.save([], 0)
        target = probe.STORE.path("A")
        for revision, entries in [(True, []), (-1, []), (1, [None]), (1, [{"path": "bad"}])]:
            raw = json.dumps({"revision": revision, "references": entries})
            target.write_text(raw)
            result = self.call("save_reference_list", {"references": [], "baseRevision": 1})
            self.assertEqual(result["structuredContent"]["error"]["code"], "store")
            self.assertEqual(target.read_text(), raw)

    def test_legacy_log_skips_malformed_rows_and_preserves_old_entries(self):
        probe.append_record(probe.LOG, {"toolContext": {"requestMeta": {"threadId": "A"}},
                                        "panel": {"references": [{"path": str(self.file)}]}})
        with probe.LOG.open("ab") as out:
            out.write((b'{"padding":"' + b"x" * 16384 + b'"}\n') * 1024)
            out.write(b'[]\n{"toolContext":null}\n{"panel":null}\n{"toolContext":{"requestMeta":[]}}\n')
        self.assertEqual(probe.legacy_references("A")[0]["path"], str(self.file))
        self.assertEqual(probe.legacy_lists(probe.LOG)["A"][0]["path"], str(self.file))
        with patch.object(Path, "open", side_effect=AssertionError("unchanged log scanned again")):
            self.assertEqual(probe.legacy_references("B"), [])
        probe.append_record(probe.LOG, {"toolContext": {"requestMeta": {"threadId": "A"}},
                                        "panel": {"references": []}})
        self.assertEqual(probe.legacy_references("A"), [])

    def test_modern_diagnostics_cannot_seed_missing_lists(self):
        self.call("save_probe_snapshot", {"snapshot": {"schema": 3, "references": [{"path": str(self.file)}]}})
        self.assertEqual(probe.STORE.load("A"), (0, []))
        self.assertEqual(probe.legacy_lists(probe.LOG), {})

    def test_file_action_requires_current_list_membership(self):
        self.save([{"path": str(self.file)}], 0)
        with patch.object(probe.FILE_ACTIONS, "perform") as perform:
            for action in ("open", "reveal", "preview"):
                response = self.call("reference_file_action", {"path": str(self.file), "action": action}, "B")
                self.assertEqual(response["structuredContent"]["error"]["code"], "not-listed")
            perform.assert_not_called()

    def test_save_preserves_categories_when_older_panels_omit_them(self):
        self.save([{"path": str(self.file), "category": "资料"}], 0)
        self.save([{"path": str(self.file)}], 1)
        self.assertEqual(probe.STORE.load("A")[1][0]["category"], "资料")

    def test_lists_survive_any_amount_of_other_activity(self):
        self.assertEqual(self.save([{"path": str(self.file)}], 0)["status"], "saved")
        row = {"toolContext": {"requestMeta": {"threadId": "B"}}, "panel": {"events": ["x" * 7000]}}
        with patch.object(probe.PICKER, "warm"):
            for _ in range(400):  # ~2.8 MiB of diagnostics from another chat
                probe.append_record(probe.LOG, row)
            revision, references = self.read()
        self.assertEqual(revision, 1)
        self.assertEqual([f["path"] for f in references], [str(self.file)])

    def test_stale_or_unread_writes_are_rejected_with_the_current_list(self):
        first = {"path": str(self.file)}
        other = {"path": str(self.folder / "b.pdf")}
        self.save([first, other], 0)
        conflict = self.save([], None)  # a panel whose first read failed
        self.assertEqual(conflict["status"], "conflict")
        self.assertEqual(conflict["revision"], 1)
        self.assertEqual(len(conflict["references"]), 2)
        self.assertEqual(self.save([first], 0)["status"], "conflict")
        self.assertEqual(self.save([first], 1)["status"], "saved")
        with patch.object(probe.PICKER, "warm"):
            revision, references = self.read()
        self.assertEqual((revision, len(references)), (2, 1))

    def test_owner_isolation_file_mode_and_empty_list(self):
        self.save([{"path": str(self.file)}], 0, "A")
        self.save([], 0, "B")
        with patch.object(probe.PICKER, "warm"):
            self.assertEqual(len(self.read("A")[1]), 1)
            self.assertEqual(self.read("B"), (1, []))
        files = sorted(p for p in probe.LIST_DIR.iterdir() if p.suffix == ".json")
        self.assertEqual(len(files), 2)
        self.assertTrue(all("A" not in p.name for p in files), "thread ids are hashed, not used as names")
        self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)
        # A host without a conversation id gets its own shared list.
        self.assertEqual(self.call("save_reference_list", {"references": [], "baseRevision": 0}, None)["structuredContent"]["list"]["status"], "saved")

    def test_more_than_150_references_are_kept_and_previewable(self):
        names = []
        for index in range(220):
            path = self.folder / f"clip-{index:03}.txt"
            path.write_text(str(index))
            names.append({"path": str(path)})
        self.assertEqual(self.save(names, 0)["status"], "saved")
        last = self.call("prepare_reference_preview", {"path": names[-1]["path"]})
        self.assertEqual(last["_meta"]["referencePreview"]["text"], "219")

    def test_restore_rechecks_moved_files(self):
        self.save([{"path": str(self.file), "exists": True, "isFile": True}], 0)
        moved = self.folder / "moved.mp4"
        self.file.rename(moved)
        with patch.object(probe.PICKER, "warm"):
            entry = self.read()[1][0]
        self.assertIs(entry["exists"], False)
        failed = self.call("prepare_reference_preview", {"path": str(self.file)})
        self.assertTrue(failed["isError"])
        self.assertEqual(failed["structuredContent"]["error"]["code"], "missing")
        self.assertIn("已移动或删除", failed["content"][0]["text"])

    def test_diagnostic_snapshots_do_not_touch_the_list(self):
        self.save([{"path": str(self.file)}], 0)
        self.call("save_probe_snapshot", {"snapshot": {"schema": 3, "events": [], "referenceCount": 1}})
        with patch.object(probe.PICKER, "warm"):
            self.assertEqual(self.read()[0], 1)
        # A 0.4.x panel still carries its list in the snapshot.
        self.call("save_probe_snapshot", {"snapshot": {"references": []}})
        with patch.object(probe.PICKER, "warm"):
            self.assertEqual(self.read(), (2, []))

    def test_missing_log_parent_is_not_recreated(self):
        gone = self.folder / "moved-project/repos/x/verification/runs/log.jsonl"
        with self.assertRaises(probe.ToolError):
            probe.append_record(gone, {"a": 1})
        self.assertFalse((self.folder / "moved-project").exists())


class PortabilityTests(unittest.TestCase):
    """Other hosts (no conversation id), other machines (no fixed paths)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        for name, value in [("LOG", self.folder / "state/diagnostics/log.jsonl"), ("LIST_DIR", self.folder / "state/lists"),
                            ("PICKER_LOG", self.folder / "state/diagnostics/file-picker.jsonl"),
                            ("ACTION_LOG", self.folder / "state/diagnostics/file-actions.jsonl"), ("STATE_DIR", self.folder / "state")]:
            patcher = patch.object(probe, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.file = self.folder / "镜头.txt"
        self.file.write_text("镜头一")

    def call(self, name, arguments=None, meta=None):
        return probe.dispatch("tools/call", {"name": name, "arguments": arguments or {}, **({"_meta": meta} if meta is not None else {})})

    def test_hosts_without_conversation_id_share_one_working_list(self):
        with patch.object(probe.PICKER, "warm"):
            first = self.call("read_probe_context")["structuredContent"]
            self.assertEqual((first["listScope"], first["listRevision"]), ("shared", 0))
            saved = self.call("save_reference_list", {"references": [{"path": str(self.file)}], "baseRevision": 0})
            self.assertEqual(saved["structuredContent"]["list"]["status"], "saved")
            again = self.call("read_probe_context", meta={})["structuredContent"]
            self.assertEqual([f["path"] for f in again["references"]], [str(self.file)])
            codex = self.call("read_probe_context", meta={"threadId": "T"})["structuredContent"]
            self.assertEqual((codex["listScope"], codex["references"]), ("conversation", []), "Codex chats keep their own lists")
        shown = self.call("prepare_reference_preview", {"path": str(self.file)})["_meta"]["referencePreview"]
        self.assertEqual(shown["text"], "镜头一")
        with patch.object(probe.PICKER, "drag_paths", return_value={"status": "captured", "paths": [str(self.file)]}):
            capture = probe.capture_drag({})
        drop = probe.resolve_drop({"files": [{"name": self.file.name, "size": self.file.stat().st_size}], "paths": [], "captureId": capture["id"]}, {})
        self.assertEqual(drop["status"], "selected")

    def test_unwritable_records_never_cost_the_users_selection_or_action(self):
        gone = self.folder / "moved-project/verification/runs"
        with patch.object(probe, "PICKER_LOG", gone / "file-picker.jsonl"), patch.object(probe, "ACTION_LOG", gone / "file-actions.jsonl"), \
             patch.object(probe.PICKER, "select", return_value={"status": "selected", "source": "NSOpenPanel", "paths": [str(self.file)]}):
            picked = self.call("choose_reference_files", meta={"threadId": "T"})
            self.assertNotIn("isError", picked)
            self.assertEqual(picked["structuredContent"]["selection"]["files"][0]["path"], str(self.file))
            self.assertFalse(picked["structuredContent"]["pickerRecordSaved"])
            probe.STORE.save("T", picked["structuredContent"]["selection"]["files"], 0)
            with patch.object(probe.subprocess, "run", return_value=probe.subprocess.CompletedProcess([], 0, "", "")):
                action = self.call("reference_file_action", {"action": "reveal", "path": str(self.file)}, {"threadId": "T"})
            self.assertEqual(action["structuredContent"]["fileAction"]["status"], "requested")
        self.assertFalse((self.folder / "moved-project").exists(), "a log path outside the state folder is never rebuilt")

    def test_default_records_live_in_the_state_folder(self):
        state = self.folder / "fresh-state"
        env = {k: v for k, v in os.environ.items() if k != "REFERENCE_PROBE_LOG"}
        env["REFERENCE_STATE_DIR"] = str(state)
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "save_probe_snapshot", "arguments": {"snapshot": {"schema": 3}}}}
        run = subprocess.run(["/usr/bin/python3", str(ROOT / "server.py")], input=json.dumps(request) + "\n", text=True,
                             capture_output=True, timeout=10, env=env, check=True)
        self.assertTrue(json.loads(run.stdout)["result"]["structuredContent"]["saved"])
        log = state / "diagnostics/native-panel.jsonl"
        self.assertTrue(log.is_file())
        self.assertEqual(stat.S_IMODE(log.parent.stat().st_mode), 0o700)

    def test_shipped_plugin_has_no_machine_specific_paths(self):
        config = json.loads((ROOT / "mcp.json").read_text())
        server = config["mcpServers"]["reference-probe"]
        self.assertNotIn("env", server)
        for name in ("mcp.json", "plugin.json", "server.py", "preview.py", "panel.html"):
            self.assertNotIn("/Users/", (ROOT / name).read_text(), name)
        for binary in ("bin/reference-picker", "bin/reference-render"):
            if (ROOT / binary).exists():
                archs = subprocess.run(["/usr/bin/lipo", "-archs", str(ROOT / binary)], capture_output=True, text=True, check=True).stdout.split()
                self.assertEqual(sorted(archs), ["arm64", "x86_64"], binary)

    def test_legacy_lists_are_imported_once(self):
        log = self.folder / "legacy.jsonl"
        rows = [("A", [{"path": "/old/a.mov"}]), ("B", []), ("A", [{"path": "/old/a.mov"}, {"path": "/old/b.pdf"}]), ("C", [{"path": "/old/c.png"}])]
        log.write_text("".join(json.dumps({"toolContext": {"requestMeta": {"threadId": o}}, "panel": {"references": r}}) + "\n" for o, r in rows) + "not json\n")
        probe.STORE.save("C", [{"path": "/kept.png"}], 0)
        report = probe.import_legacy_log(log)
        self.assertEqual(sorted((i["owner"], i["items"]) for i in report["imported"]), [("A", 2), ("B", 0)])
        self.assertEqual(report["alreadyStored"], ["C"])
        self.assertEqual([f["path"] for f in probe.STORE.load("A")[1]], ["/old/a.mov", "/old/b.pdf"])
        self.assertEqual(probe.STORE.load("C")[1][0]["path"], "/kept.png")
        self.assertEqual(probe.import_legacy_log(log)["imported"], [], "a second import changes nothing")


class ProjectSharingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.root = self.folder / 'Project A'
        self.root.mkdir()
        self.file = self.folder / 'reference.txt'
        self.file.write_text('shared reference')
        for name, value in [('LIST_DIR', self.folder / 'state/lists'), ('LOG', self.folder / 'log.jsonl'),
                            ('PROJECTS', probe.ProjectScopes()), ('PREVIEWS', probe.PreviewService(ROOT))]:
            patcher = patch.object(probe, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(probe.PREVIEWS.close)
        picker = patch.object(probe.PICKER, 'warm')
        picker.start()
        self.addCleanup(picker.stop)

    def call(self, name, args=None, thread='A', root=None):
        return probe.dispatch('tools/call', {'name': name, 'arguments': args or {},
                              '_meta': {'threadId': thread, 'projectRoot': str(root or self.root)}})

    def read(self, thread='A', root=None):
        return self.call('read_probe_context', thread=thread, root=root)['structuredContent']

    def save(self, references, context, thread='A', root=None):
        return self.call('save_reference_list', {'references': references, 'baseRevision': context['listRevision'],
                         'scopeId': context['scopeId']}, thread, root)

    def test_same_project_shares_add_and_remove_other_projects_stay_isolated(self):
        initial = self.read()
        self.assertEqual(initial['listScope'], 'project')
        self.assertEqual(initial['project']['root'], str(self.root.resolve()))
        self.assertEqual(self.save([{'path': str(self.file)}], initial)['structuredContent']['list']['status'], 'saved')
        second = self.read('B')
        self.assertEqual(second['scopeId'], initial['scopeId'])
        self.assertEqual(second['references'][0]['path'], str(self.file))
        self.assertEqual(self.read('C', self.folder / 'Project B')['references'], [])
        shown = self.call('prepare_reference_preview', {'path': str(self.file)}, 'B')
        self.assertEqual(shown['_meta']['referencePreview']['text'], 'shared reference')
        self.save([], second, 'B')
        self.assertEqual(self.read()['references'], [])
        self.assertTrue(self.file.exists())

    def test_stale_project_scope_cannot_save_into_a_new_project(self):
        before = self.read()
        failed = self.save([{'path': str(self.file)}], before, root=self.folder / 'Different project')
        self.assertTrue(failed['isError'])
        self.assertEqual(failed['structuredContent']['error']['code'], 'scope-changed')
        self.assertEqual(self.read(root=self.folder / 'Different project')['references'], [])

    def test_unchanged_shelf_poll_does_not_stat_every_reference(self):
        first = self.read()
        self.save([{'path': str(self.file)}], first)
        current = self.read()
        with patch.object(probe, 'with_status', side_effect=AssertionError('must not re-stat unchanged files')):
            result = self.call('read_probe_context', {'knownRevision': current['listRevision'], 'scopeId': current['scopeId']})['structuredContent']
        self.assertTrue(result['unchanged'])
        self.assertNotIn('references', result)

    def test_project_refresh_reads_destination_once(self):
        current = self.read()
        self.save([{"path": str(self.file)}], current)
        owner = probe.PROJECTS.resolve({"projectRoot": str(self.root)})["owner"]
        with patch.object(probe.STORE, "document", wraps=probe.STORE.document) as read:
            self.assertEqual(len(self.read()["references"]), 1)
            self.assertEqual(sum(c.args == (owner,) for c in read.call_args_list), 1)

    def test_old_lists_merge_once_and_do_not_resurrect_removed_references(self):
        other = self.folder / 'other.txt'
        other.write_text('other')
        probe.STORE.save('A', [{'path': str(self.file)}], 0)
        probe.STORE.save('B', [{'path': str(self.file)}, {'path': str(other)}], 0)
        first = self.read()
        second = self.read('B')
        self.assertEqual(len(second['references']), 2)
        self.assertGreater(second['listRevision'], first['listRevision'])
        stale = self.save([], first)['structuredContent']['list']
        self.assertEqual(stale['status'], 'conflict')
        self.save([], second, 'B')
        self.assertEqual(self.read()['references'], [])
        self.assertEqual(self.read('B')['references'], [])
        self.assertEqual(len(probe.STORE.load('A')[1]), 1, 'legacy backup is retained')
        # A fresh backend reads durable migration markers rather than re-importing.
        with patch.object(probe, 'STORE', probe.ReferenceStore()):
            self.assertEqual(self.read()['references'], [])

    def test_project_paths_normalize_symlinks_without_using_process_cwd(self):
        alias = self.folder / 'Alias'
        alias.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(self.read()['scopeId'], self.read('B', alias)['scopeId'])
        resolver = probe.ProjectScopes()
        self.assertEqual(resolver.resolve({'threadId': 'X', 'workspaces': {str(self.root): {}}})['listScope'], 'conversation')
        self.assertEqual(resolver.resolve({'threadId': 'X'})['listScope'], 'conversation')
        self.assertEqual(resolver.resolve({'projectId': 'explicit-project'})['listScope'], 'project')
        with patch.dict(os.environ, {'REFERENCE_PROJECT_ROOT': str(self.root)}):
            self.assertEqual(resolver.resolve({})['scopeId'], self.read()['scopeId'])

    def prepare_transfer(self, target, thread='A'):
        response = self.call('read_probe_context', thread=thread, root=target)
        args = {'scopeId': response['structuredContent']['scopeId'],
                'token': response['_meta']['transferToken'], 'action': 'inspect'}
        plan = self.call('transfer_reference_project', args, thread, target)['structuredContent']['transfer']
        return {**args, 'action': 'confirm', 'sourceRevision': plan['sourceRevision']}

    def transfer(self, target, thread='A'):
        args = self.prepare_transfer(target, thread)
        result = self.call('transfer_reference_project', args, thread, target)
        self.assertNotIn('isError', result)
        return self.read(thread, target)

    def test_switch_keeps_shelves_separate_and_offers_only_this_chat_a_transfer(self):
        probe.STORE.save('A', [{'path': str(self.file)}], 0)
        first = self.read()
        self.save([{'path': '/external/current.txt', 'category': 'Current'}], first)
        target = self.folder / 'Project B'
        src = probe.STORE.path('project:path:' + str(self.root.resolve()))
        original = src.read_bytes()
        with patch.object(probe.STORE, 'relocated_reference', side_effect=AssertionError('must not inspect files')):
            response = self.call('read_probe_context', root=target)
        self.assertEqual(response['structuredContent']['references'], [])
        self.assertNotIn('transferToken', response['structuredContent'])
        self.assertNotIn(str(self.root), json.dumps(response['structuredContent']))
        self.assertNotIn('transferToken', self.call('read_probe_context', thread='B', root=target).get('_meta', {}))
        self.assertEqual(self.read('B', target)['references'], [])
        self.assertFalse((probe.LIST_DIR / (response['structuredContent']['scopeId'] + '.json')).exists())
        with patch.object(probe, 'STORE', probe.ReferenceStore()):
            moved = self.transfer(target)
        self.assertEqual([(item['path'], item['category']) for item in moved['references']],
                         [('/external/current.txt', 'Current')])
        self.assertEqual(src.read_bytes(), original)
        self.assertEqual(self.read('B', target)['references'], moved['references'])

    def test_stale_or_cross_chat_confirmations_cannot_import_paths(self):
        self.save([{'path': str(self.file)}], self.read())
        target = self.folder / 'Project B'
        args = self.prepare_transfer(target)
        for changed, thread in [({'token': 'wrong'}, 'A'), ({}, 'D'), ({'sourceRevision': True}, 'A'),
                                ({'scopeId': 'old'}, 'A'), ({'action': 'unknown'}, 'A')]:
            self.assertTrue(self.call('transfer_reference_project', {**args, **changed}, thread, target)['isError'])
        self.save([{'path': '/external/new'}], self.read('C'), 'C')
        self.assertTrue(self.call('transfer_reference_project', args, root=target)['isError'])
        self.assertEqual(self.read(root=target)['references'], [])
        newer = self.prepare_transfer(target)
        self.read(root=self.folder / 'Third')
        self.read(root=target)
        self.assertTrue(self.call('transfer_reference_project', newer, root=target)['isError'])
        self.assertEqual(self.read(root=target)['references'], [])

    def test_late_legacy_updates_stay_with_original_project_after_switch(self):
        self.read()
        target = self.folder / 'Project B'
        self.read(root=target)
        probe.STORE.save('A', [{'path': str(self.file)}], 0)
        self.assertEqual(self.read(root=target)['references'], [])
        self.assertEqual(self.read()['references'][0]['path'], str(self.file))

    def test_damaged_previous_list_does_not_block_switch(self):
        self.save([{'path': str(self.file)}], self.read())
        source = probe.STORE.path('project:path:' + str(self.root.resolve()))
        source.write_text('{broken')
        target = self.folder / 'Project B'
        self.assertEqual(self.read(root=target)['references'], [])
        self.assertEqual(source.read_text(), '{broken')

    def test_move_merges_existing_destination_and_survives_restart(self):
        target = self.folder / 'Project B'
        initial = self.read()
        self.save([{'path': str(self.file), 'category': 'Source'}, {'path': '/external/movie.mp4', 'category': 'Video'}], initial)
        dest = self.read('B', target)
        self.save([{'path': str(self.file), 'category': 'Destination'}, {'path': '/external/note.txt'}], dest, 'B', target)
        source_path = probe.LIST_DIR / (initial['scopeId'] + '.json')
        original = source_path.read_bytes()
        with patch.object(probe, 'STORE', probe.ReferenceStore()), patch.object(probe, 'PROJECTS', probe.ProjectScopes()):
            self.assertEqual(len(self.read(root=target)['references']), 2)
            moved = self.transfer(target)
            self.assertEqual(len(moved['references']), 3)
            self.assertEqual(moved['references'][0]['category'], 'Destination')
            self.assertEqual(moved['references'][2]['category'], 'Video')
            self.assertEqual(self.read(root=target)['listRevision'], moved['listRevision'])
        self.assertEqual(source_path.read_bytes(), original)

    def test_migration_deduplicates_aliases_without_overwriting_target_category(self):
        self.save([{'path': str(self.file), 'category': 'Source'}], self.read())
        target = self.folder / 'Project B'
        self.save([{'path': str(self.file.resolve()), 'category': 'Kept'}], self.read('B', target), 'B', target)
        moved = self.transfer(target)['references']
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0]['category'], 'Kept')

    def test_removed_references_stay_removed_across_repeated_moves_and_chats(self):
        target = self.folder / 'Project B'
        self.save([{'path': str(self.file)}], self.read())
        # A second chat knows the source project and may move later.
        self.read('B')
        moved = self.transfer(target)
        self.save([], moved, root=target)
        self.read()  # return to the original project
        self.assertEqual(self.transfer(target)['references'], [])
        with patch.object(probe, 'STORE', probe.ReferenceStore()):
            self.assertEqual(self.transfer(target, 'B')['references'], [])
        # An explicit re-add still works.
        self.save([{'path': str(self.file)}], self.read(root=target), root=target)
        self.assertEqual(len(self.read(root=target)['references']), 1)

    def test_switch_does_not_copy_removal_history_to_another_project(self):
        self.save([{'path': str(self.file)}], self.read())
        self.save([], self.read())
        target = self.folder / 'Project B'
        self.assertEqual(self.read(root=target)['references'], [])
        probe.STORE.save('Legacy', [{'path': str(self.file)}], 0)
        self.assertEqual(self.read('Legacy', target)['references'][0]['path'], str(self.file))

    def test_actual_directory_move_relinks_only_exact_relative_files(self):
        video = self.root / 'clips/clip.mp4'
        video.parent.mkdir()
        video.write_bytes(b'video')
        references = [{'path': str(video), 'size': 5, 'category': 'Footage'}, {'path': str(self.file)}]
        self.save(references, self.read())
        target = self.folder / 'Renamed project'
        self.root.rename(target)
        self.assertEqual(self.read(root=target)['references'], [])
        moved = self.transfer(target)['references']
        self.assertEqual(moved[0]['path'], str(target.resolve() / 'clips/clip.mp4'))
        self.assertTrue(moved[0]['exists'])
        self.assertEqual(moved[0]['category'], 'Footage')
        self.assertEqual(moved[1]['path'], str(self.file))
        self.assertEqual((target / 'clips/clip.mp4').read_bytes(), b'video')

    def test_relink_does_not_guess_different_files_or_follow_escaping_symlinks(self):
        target = self.folder / 'Project B'
        target.mkdir()
        (target / 'changed.mp4').write_bytes(b'different size')
        (target / 'link.mp4').symlink_to(self.file)
        refs = [{'path': str(self.root / name), 'size': 5} for name in ('changed.mp4', 'link.mp4', 'missing.mp4')]
        self.save(refs, self.read())
        self.assertEqual(self.read(root=target)['references'], [])
        moved = self.transfer(target)['references']
        self.assertEqual([item['path'] for item in moved], [item['path'] for item in refs])
        self.assertTrue(all(item['exists'] is False for item in moved))

    def test_relinked_path_removal_is_respected_on_later_move(self):
        target = self.folder / 'Project B'
        target.mkdir()
        new_file = target / 'clip.mp4'
        new_file.write_bytes(b'video')
        self.save([{'path': str(self.root / 'clip.mp4'), 'size': 5}], self.read())
        dest = self.read('B', target)
        self.save([{'path': str(new_file)}], dest, 'B', target)
        self.save([], self.read('B', target), 'B', target)
        self.assertEqual(self.transfer(target)['references'], [])

    def test_overflow_preserves_both_lists_and_can_retry(self):
        target = self.folder / 'Project B'
        self.save([{'path': str(self.file)}], self.read())
        self.save([{'path': '/external/other.txt'}], self.read('B', target), 'B', target)
        args = self.prepare_transfer(target)
        original = {p: p.read_bytes() for p in probe.LIST_DIR.rglob('*.json')}
        with patch.object(probe, 'MAX_REFERENCES', 1):
            failed = self.call('transfer_reference_project', args, root=target)
        self.assertEqual(failed['structuredContent']['error']['code'], 'too-many')
        self.assertTrue(all(p.read_bytes() == data for p, data in original.items()))
        self.assertEqual(len(self.transfer(target)['references']), 2)

    def test_crash_after_merge_before_checkpoint_retries_without_duplicates(self):
        self.save([{'path': str(self.file), 'category': 'Video'}], self.read())
        target = self.folder / 'Project B'
        args = self.prepare_transfer(target)
        atomic = probe.STORE.atomic_json
        def interrupted(path, payload):
            if path.parent.name == 'thread-projects':
                raise OSError('simulated crash before checkpoint')
            return atomic(path, payload)
        with patch.object(probe.STORE, 'atomic_json', side_effect=interrupted):
            with self.assertRaisesRegex(OSError, 'simulated crash'):
                self.call('transfer_reference_project', args, root=target)
        with patch.object(probe, 'STORE', probe.ReferenceStore()):
            moved = self.transfer(target)
        self.assertEqual(len(moved['references']), 1)
        self.assertEqual(moved['listRevision'], 1)
        self.assertEqual(moved['references'][0]['category'], 'Video')

    def test_two_backends_merge_different_sources_atomically(self):
        target = self.folder / 'Combined'
        self.save([{'path': str(self.file)}], self.read())
        other_root = self.folder / 'Other'
        self.save([{'path': '/external/other.txt'}], self.read('B', other_root), 'B', other_root)
        barrier = threading.Barrier(2)
        def move(thread):
            store = probe.ReferenceStore()
            scope = probe.ProjectScopes().resolve({'projectRoot': str(target), 'threadId': thread})
            args = self.prepare_transfer(target, thread)
            barrier.wait(timeout=3)
            store.transfer_project(scope, args)
            return store.load(scope['owner'])
        with probe.ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(move, thread) for thread in ('A', 'B')]
            for job in jobs:
                job.result(timeout=5)
        self.assertEqual(len(self.read(root=target)['references']), 2)

    def test_failed_lookup_after_restart_keeps_last_known_project(self):
        self.save([{'path': str(self.file)}], self.read())
        module = probe.sys.modules['project_scope']
        with patch.object(probe, 'PROJECTS', probe.ProjectScopes()), patch.object(module, 'codex_thread_project', return_value=None):
            result = probe.dispatch('tools/call', {'name': 'read_probe_context', '_meta': {'threadId': 'A', 'plugin_id': 'reference-panel'}})['structuredContent']
        self.assertEqual(result['project']['root'], str(self.root.resolve()))
        self.assertEqual(len(result['references']), 1)

    def test_old_backend_directory_cache_cannot_reverse_a_newer_move(self):
        module = probe.sys.modules['project_scope']
        meta = {'threadId': 'A', 'plugin_id': 'reference-panel'}
        old_resolver = probe.ProjectScopes()
        with patch.object(module, 'codex_thread_project', return_value={'root': str(self.root), 'source': 'codex-thread'}):
            scope = old_resolver.resolve(meta)
        probe.STORE.follow_project(scope)
        self.save([{'path': str(self.file)}], self.read())
        target = self.folder / 'Project B'
        moved = self.read(root=target)
        with patch.object(probe, 'PROJECTS', old_resolver):
            result = probe.dispatch('tools/call', {'name': 'read_probe_context', '_meta': meta})['structuredContent']
        self.assertEqual(result['scopeId'], moved['scopeId'])
        self.assertEqual(result['references'], [])

    def test_corrupt_binding_fails_without_replacing_the_original_list(self):
        self.save([{'path': str(self.file)}], self.read())
        path = probe.LIST_DIR / 'thread-projects' / probe.STORE.path('A').name
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        path.write_text('{broken')
        failed = self.call('read_probe_context', root=self.folder / 'Project B')
        self.assertEqual(failed['structuredContent']['error']['code'], 'store')
        owner = probe.PROJECTS.resolve({'projectRoot': str(self.root)})['owner']
        self.assertEqual(len(probe.STORE.load(owner)[1]), 1)

    def test_stdio_move_with_fresh_processes_and_real_persisted_state(self):
        env = {key: value for key, value in os.environ.items() if key not in ('REFERENCE_PROJECT_ROOT', 'REFERENCE_PROBE_LOG')}
        env['REFERENCE_STATE_DIR'] = str(self.folder / 'stdio-state')
        def call(name, root, arguments=None):
            request = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
                'name': name, 'arguments': arguments or {}, '_meta': {'threadId': 'fixture', 'projectRoot': str(root)}}}
            run = subprocess.run([probe.sys.executable, str(ROOT / 'server.py')], input=json.dumps(request) + '\n',
                                 text=True, capture_output=True, check=True, timeout=10, env=env)
            result = json.loads(run.stdout)['result']
            self.assertNotIn('isError', result)
            return result['structuredContent']
        first = call('read_probe_context', self.root)
        call('save_reference_list', self.root, {'references': [{'path': str(self.file), 'category': 'Footage'}],
                                              'baseRevision': first['listRevision'], 'scopeId': first['scopeId']})
        moved = call('read_probe_context', self.folder / 'Project B')
        self.assertEqual(moved['probeContext']['serverVersion'], probe.VERSION)
        self.assertNotEqual(moved['scopeId'], first['scopeId'])
        self.assertEqual(moved['references'], [])
        self.assertEqual(call('read_probe_context', self.root)['references'][0]['category'], 'Footage')

    def test_later_legacy_chats_do_not_bring_back_removed_paths(self):
        other = self.folder / 'other.txt'
        other.write_text('other')
        probe.STORE.save('A', [{'path': str(self.file)}], 0)
        probe.STORE.save('B', [{'path': str(self.file)}, {'path': str(other)}], 0)
        probe.STORE.save('C', [{'path': str(self.file)}], 0)
        first = self.read()
        self.save([], first)
        second = self.read('B')
        self.assertEqual([item['path'] for item in second['references']], [str(other)])
        self.assertEqual([item['path'] for item in self.read('C')['references']], [str(other)])
        # An explicit add/undo remains available after migration filtering.
        second = self.read('B')
        outcome = self.save(second['references'] + [{'path': str(self.file)}], second, 'B')
        self.assertEqual(outcome['structuredContent']['list']['status'], 'saved')
        self.assertEqual(len(self.read()['references']), 2)

    def test_codex_lookup_is_cached_and_keeps_scope_on_transient_failure(self):
        module = probe.sys.modules['project_scope']
        resolver = probe.ProjectScopes()
        meta = {'threadId': 'T', 'plugin_id': 'reference-native-test@test'}
        found = {'root': str(self.root), 'source': 'codex-thread'}
        with patch.object(module, 'codex_thread_project', return_value=found) as lookup:
            a, b = resolver.resolve(meta), resolver.resolve(meta)
            self.assertEqual(a['scopeId'], b['scopeId'])
            self.assertEqual(lookup.call_count, 1)
        resolver.cache['T'] = (0, found)
        with patch.object(module, 'codex_thread_project', side_effect=OSError('unavailable')):
            self.assertEqual(resolver.resolve(meta)['scopeId'], a['scopeId'])
        with patch.object(module, 'codex_thread_project', return_value=None):
            self.assertEqual(resolver.resolve({'threadId': 'Missing', 'plugin_id': 'x'})['listScope'], 'conversation')

    def test_panel_only_thread_metadata_shares_the_project_without_agent_hints(self):
        module = probe.sys.modules['project_scope']
        first = '00000000-0000-4000-8000-000000000001'
        second = '00000000-0000-4000-8000-000000000002'
        third = '00000000-0000-4000-8000-000000000003'
        def lookup(thread):
            return {'root': str(self.root if thread != third else self.folder / 'Another project'), 'source': 'codex-thread'}
        def call(thread, name='read_probe_context', args=None):
            return probe.dispatch('tools/call', {'name': name, 'arguments': args or {},
                                  '_meta': {'threadId': thread, 'thread_id': thread}})
        with patch.object(module, 'codex_thread_project', side_effect=lookup):
            a = call(first)['structuredContent']
            self.assertEqual(a['listScope'], 'project')
            self.assertEqual(a['projectLookup'], 'resolved')
            saved = call(first, 'save_reference_list', {'references': [{'path': str(self.file)}],
                         'baseRevision': a['listRevision'], 'scopeId': a['scopeId']})
            self.assertEqual(saved['structuredContent']['list']['status'], 'saved')
            b = call(second)['structuredContent']
            self.assertEqual(b['scopeId'], a['scopeId'])
            self.assertEqual(b['references'][0]['path'], str(self.file))
            self.assertEqual(call(third)['structuredContent']['references'], [])
        fresh = probe.ProjectScopes()
        with patch.object(module, 'codex_thread_project', return_value=None):
            self.assertEqual(fresh.resolve({'threadId': first})['projectLookup'], 'failed')

    def test_legacy_panel_edits_after_initial_migration_are_not_stranded(self):
        other, newest = self.folder / 'other.txt', self.folder / 'newest.txt'
        other.write_text('other')
        newest.write_text('newest')
        probe.STORE.save('A', [{'path': str(self.file)}], 0)
        self.read()
        probe.STORE.save('A', [{'path': str(self.file)}, {'path': str(other)}], 1)
        merged = self.read()
        self.assertEqual(len(merged['references']), 2)
        self.save([], merged)
        probe.STORE.save('A', [{'path': str(self.file)}, {'path': str(other)}, {'path': str(newest)}], 2)
        self.assertEqual([item['path'] for item in self.read()['references']], [str(newest)])

    def test_071_migration_markers_recover_unmerged_conversation_entries(self):
        other = self.folder / 'after-migration.txt'
        other.write_text('other')
        probe.STORE.save('A', [{'path': str(self.file)}], 0)
        first = self.read()
        owner = probe.PROJECTS.resolve({'projectRoot': str(self.root)})['owner']
        document = probe.STORE.document(owner)
        document.pop('legacyRevisions')  # Existing 0.7.1 state lacks this field.
        probe.STORE.path(owner).write_text(json.dumps(document))
        probe.STORE.save('A', [{'path': str(self.file)}, {'path': str(other)}], 1)
        repaired = self.read()
        self.assertEqual(len(repaired['references']), 2)
        self.assertGreater(repaired['listRevision'], first['listRevision'])
        self.save([], repaired)
        self.assertEqual(self.read()['references'], [])

    def test_media_leases_are_still_private_to_each_conversation(self):
        video = self.folder / 'clip.mp4'
        video.write_bytes(b'fixture')
        self.save([{'path': str(video)}], self.read())
        prepared = self.call('prepare_reference_preview', {'path': str(video)})['_meta']['referencePreview']
        forbidden = self.call('read_reference_preview_chunk', {'leaseId': prepared['leaseId'], 'offset': 0}, 'B')
        self.assertTrue(forbidden['isError'])
        moved = self.call('read_reference_preview_chunk', {'leaseId': prepared['leaseId'], 'offset': 0}, root=self.folder / 'Project B')
        self.assertTrue(moved['isError'])
        allowed = self.call('read_reference_preview_chunk', {'leaseId': prepared['leaseId'], 'offset': 0})
        self.assertEqual(allowed['_meta']['referenceChunk']['byteLength'], 7)

    def test_two_backends_migrate_without_losing_either_list(self):
        other = self.folder / 'another.txt'
        other.write_text('other')
        probe.STORE.save('A', [{'path': str(self.file)}], 0)
        probe.STORE.save('B', [{'path': str(other)}], 0)
        owner = probe.PROJECTS.resolve({'projectRoot': str(self.root)})['owner']
        barrier = threading.Barrier(2)
        def migrate(thread):
            store = probe.ReferenceStore()
            barrier.wait(timeout=3)
            return store.migrate(owner, thread)
        with probe.ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(migrate, thread) for thread in ('A', 'B')]
            for job in jobs:
                job.result(timeout=5)
        revision, references = probe.STORE.load(owner)
        self.assertEqual(revision, 2)
        self.assertEqual({item['path'] for item in references}, {str(self.file), str(other)})

    def test_codex_adapter_requests_only_stored_thread_routing(self):
        executable = self.folder / 'fake-codex'
        requests = self.folder / 'requests.jsonl'
        executable.write_text('#!/usr/bin/env python3\nimport json,sys\n'
                              'for line in sys.stdin:\n'
                              ' m=json.loads(line)\n'
                              ' with open(' + repr(str(requests)) + ',"a") as f:f.write(json.dumps(m)+"\\n")\n'
                              ' if "id" not in m:continue\n'
                              ' result={"thread":{"cwd":' + json.dumps(str(self.root)) + '}} if m["method"]=="thread/read" else {}\n'
                              ' print(json.dumps({"id":m["id"],"result":result}),flush=True)\n')
        executable.chmod(0o755)
        with patch.dict(os.environ, {'CODEX_BIN': str(executable)}):
            found = probe.sys.modules['project_scope'].codex_thread_project('fixture')
        self.assertEqual(found['root'], str(self.root.resolve()))
        calls = [json.loads(line) for line in requests.read_text().splitlines()]
        self.assertEqual([item['method'] for item in calls], ['initialize', 'initialized', 'thread/read'])
        self.assertEqual(calls[-1]['params'], {'threadId': 'fixture', 'includeTurns': False})


class BackendFixTests(unittest.TestCase):
    def test_too_many_files_has_a_chinese_message(self):
        with tempfile.TemporaryDirectory() as temp:
            paths = []
            for index in range(151):
                path = Path(temp) / f"{index}.txt"
                path.write_text("x")
                paths.append(str(path))
            with patch.object(probe.PICKER, "select", return_value={"status": "selected", "source": "NSOpenPanel", "paths": paths}):
                result = probe.choose_files()
            self.assertEqual(result["status"], "error")
            self.assertIn("一次最多添加 150 个文件", result["message"])
            drop = probe.resolve_drop({"files": [{"name": "x", "size": 1}] * 151, "paths": []}, {"threadId": "A"})
            self.assertIn("150", drop["message"])

    def test_packages_can_be_picked_revealed_and_explain_preview(self):
        with tempfile.TemporaryDirectory() as temp:
            package = Path(temp) / "Deck.key"
            package.mkdir()
            with patch.object(probe.PICKER, "select", return_value={"status": "selected", "source": "NSOpenPanel", "paths": [str(package)]}):
                result = probe.choose_files()
            self.assertTrue(result["allPathsExist"])
            self.assertTrue(result["files"][0]["isPackage"])
            with patch.object(probe.subprocess, "run", return_value=probe.subprocess.CompletedProcess([], 0, "", "")) as run:
                probe.FileActions().perform("reveal", str(package))
            self.assertEqual(run.call_args.args[0], ["/usr/bin/open", "-R", str(package)])
            # Quick Look previews a package too, so it must not report "missing".
            with patch.object(probe.subprocess, "Popen") as popen:
                popen.return_value.wait.return_value = 0
                outcome = probe.FileActions().perform("preview", str(package))
            self.assertEqual(outcome["status"], "requested")
            self.assertEqual(outcome["handler"], "quick-look")
            shown = preview.PreviewService(ROOT).prepare(str(package), "A")
            self.assertEqual((shown["kind"], shown["reason"]), ("unsupported", "package"))

    def test_a_missing_file_still_reports_missing(self):
        with tempfile.TemporaryDirectory() as temp:
            gone = Path(temp) / "gone.txt"
            with self.assertRaises(probe.ToolError) as caught:
                probe.FileActions().perform("preview", str(gone))
            self.assertEqual(caught.exception.code, "missing")

    def test_text_encodings_and_cut_characters(self):
        cases = [("中文笔记".encode("gb18030"), "gb18030"), (codecs.BOM_UTF16_LE + "中文".encode("utf-16-le"), "utf-16-le"),
                 (codecs.BOM_UTF32_LE + "中文".encode("utf-32-le"), "utf-32-le"), ("中文".encode("utf-8"), "utf-8")]
        for data, encoding in cases:
            text, detected = preview.decode_text(data, False)
            self.assertEqual(detected, encoding)
            self.assertIn("中文", text)
        cut = ("参" * 3).encode("utf-8")[:-1]
        self.assertEqual(preview.decode_text(cut, True), ("参参", "utf-8"))
        with tempfile.TemporaryDirectory() as temp:
            subtitles = Path(temp) / "片段.srt"
            subtitles.write_bytes("1\n00:00:01,000 --> 00:00:02,000\n镜头一\n".encode("gb18030"))
            shown = preview.PreviewService(ROOT).prepare(str(subtitles), "A")
            self.assertEqual(shown["kind"], "text")
            self.assertIn("镜头一", shown["text"])

    def test_documents_are_converted_locally_to_text(self):
        with tempfile.TemporaryDirectory() as temp:
            source, document = Path(temp) / "brief.txt", Path(temp) / "需求.docx"
            source.write_text("分镜需求：三个镜头")
            subprocess.run(["/usr/bin/textutil", "-convert", "docx", str(source), "-output", str(document)], check=True)
            shown = preview.PreviewService(ROOT).prepare(str(document), "A")
            self.assertEqual(shown["kind"], "text")
            self.assertTrue(shown["document"])
            self.assertIn("分镜需求", shown["text"])

    def test_unplayable_video_and_icloud_placeholder_skip_transfer(self):
        with tempfile.TemporaryDirectory() as temp:
            clip = Path(temp) / "camera.MTS"
            clip.write_bytes(b"\x47" * 188)
            shown = preview.PreviewService(ROOT).prepare(str(clip), "A")
            self.assertEqual((shown["kind"], shown["reason"]), ("unsupported", "codec"))
            self.assertNotIn("leaseId", shown)
            video = Path(temp) / "evicted.mp4"
            video.write_bytes(b"x")
            real = os.stat(video)
            evicted = type("Info", (), {name: getattr(real, name) for name in dir(real) if name.startswith("st_")})
            evicted.st_flags = preview.SF_DATALESS
            with patch.object(Path, "stat", return_value=evicted):
                shown = preview.PreviewService(ROOT).prepare(str(video), "A")
            self.assertEqual(shown["reason"], "icloud")

    def test_unreadable_renderer_and_page_errors_are_chinese(self):
        with tempfile.TemporaryDirectory() as temp:
            pdf = Path(temp) / "x.pdf"
            pdf.write_bytes(b"not a pdf")
            service = preview.PreviewService(ROOT)
            with self.assertRaisesRegex(preview.ToolError, "无法读取此 PDF"):
                service.prepare(str(pdf), "A")
            missing = preview.PreviewService(Path(temp))
            with self.assertRaisesRegex(preview.ToolError, "渲染器未安装"):
                missing.prepare(str(pdf), "A")


class ThumbnailTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.cache = self.folder / "thumbs"
        self.service = preview.Thumbnails(ROOT, lambda: self.cache)
        self.note = self.folder / "镜头笔记.txt"
        self.note.write_text("镜头一：推近\n镜头二：横移")

    def test_invalid_thumbnail_index_is_a_cache_miss(self):
        key = self.service.key(str(self.note), self.note.stat())
        self.cache.mkdir()
        for data in ([], None, {"status": "ok", "mime": "image/jpeg", "file": str(self.note)},
                     {"status": "ok", "mime": "image/jpeg", "file": []}):
            (self.cache / (key + ".json")).write_text(json.dumps(data))
            self.assertIsNone(self.service._cached(key))

    def test_concurrent_thumbnail_misses_render_once(self):
        path = str(self.note)
        # A second worker published the same result while this worker waited.
        with patch.object(self.service, "_cached", side_effect=[None, {"status": "none", "duration": 5}]), \
             patch.object(self.service, "_generate", return_value={}) as render:
            items = self.service.get([path])
        render.assert_not_called()
        self.assertEqual(items[path]["duration"], 5)

    def test_quick_look_thumbnail_is_cached_and_reused(self):
        first = self.service.get([str(self.note)])[str(self.note)]
        self.assertEqual(first["status"], "ok")
        self.assertEqual(first["mime"], "image/jpeg")
        self.assertTrue(base64.b64decode(first["data"]).startswith(b"\xff\xd8"))
        self.assertEqual(stat.S_IMODE(next(self.cache.glob("*.jpg")).stat().st_mode), 0o600)
        with patch.object(preview.subprocess, "run", side_effect=AssertionError("cache must be reused")):
            again = self.service.get([str(self.note)])[str(self.note)]
        self.assertEqual(again["data"], first["data"])
        os.utime(self.note, ns=(1, 1))  # a changed file gets a new thumbnail
        with patch.object(preview.subprocess, "run", side_effect=OSError("renderer gone")):
            self.assertEqual(self.service.get([str(self.note)])[str(self.note)]["status"], "none")

    def test_missing_renderer_caches_nothing_and_skips_icloud(self):
        broken = preview.Thumbnails(self.folder / "no-plugin", lambda: self.cache)
        self.assertEqual(broken.get([str(self.note)])[str(self.note)], {"status": "none"})
        self.assertFalse(any(self.cache.glob("*.json")))
        self.assertEqual(self.service.get(["/does/not/exist.mov"])["/does/not/exist.mov"]["status"], "missing")
        real = os.stat(self.note)
        evicted = type("Info", (), {name: getattr(real, name) for name in dir(real) if name.startswith("st_")})
        evicted.st_flags = preview.SF_DATALESS
        with patch.object(preview.os, "stat", return_value=evicted), \
             patch.object(preview.subprocess, "run", side_effect=AssertionError("must not download")):
            self.assertEqual(self.service.get([str(self.note)])[str(self.note)]["status"], "icloud")

    def test_a_poisoned_cache_entry_is_regenerated_not_fatal(self):
        key = preview.Thumbnails.key(str(self.note), os.stat(self.note))
        self.cache.mkdir(parents=True, exist_ok=True)
        for broken in ({"status": "ok", "file": 123}, {"status": "ok", "file": None},
                       {"status": "ok"}, [1, 2], "not-a-dict"):
            with self.subTest(meta=broken):
                (self.cache / (key + ".json")).write_text(json.dumps(broken), encoding="utf-8")
                item = self.service.get([str(self.note)])[str(self.note)]
                self.assertIn(item["status"], ("ok", "none"))

    def test_pruning_survives_a_concurrent_backend_deleting_an_entry(self):
        self.cache.mkdir(parents=True, exist_ok=True)
        for name in ("a" * 64, "b" * 64):
            (self.cache / (name + ".json")).write_text("{}", encoding="utf-8")
        real_glob = pathlib.Path.glob

        def racing_glob(self, pattern):
            found = list(real_glob(self, pattern))
            if pattern == "*.json":  # another backend prunes the same cache
                for path in found:
                    path.unlink(missing_ok=True)
            return found

        with patch.object(pathlib.Path, "glob", racing_glob), patch.object(preview, "THUMB_CACHE_LIMIT", 1):
            preview.Thumbnails._prune(self.cache)  # must not raise

    def test_cache_is_bounded(self):
        notes = []
        for index in range(4):
            path = self.folder / f"{index}.txt"
            path.write_text(str(index))
            notes.append(str(path))
        with patch.object(preview, "THUMB_CACHE_LIMIT", 2):
            self.service.get(notes)
        self.assertEqual(len(list(self.cache.glob("*.json"))), 2)

    def test_the_thumbnail_budget_covers_the_renderer_worst_case(self):
        # The renderer waits up to 8 s per file and does them one after
        # another, so a batch must be allowed that much time.
        for count in (1, 6, 12):
            budget = preview.thumb_timeout(count)
            self.assertGreaterEqual(budget, preview.THUMB_FILE_SECONDS * count)
            self.assertGreaterEqual(budget, preview.THUMB_STARTUP_SECONDS)
        # The old budget capped at 60 s, which a 12-file batch can exceed.
        self.assertGreaterEqual(preview.thumb_timeout(12), 12 * 8)
        self.assertGreater(preview.thumb_timeout(12), 60)

    def test_tool_only_serves_files_in_this_chats_list(self):
        with patch.object(probe, "LIST_DIR", self.folder / "lists"), patch.object(probe, "LOG", self.folder / "log"), \
             patch.object(probe, "THUMBNAILS", self.service):
            call = lambda arguments, thread="A": probe.dispatch("tools/call", {"name": "read_reference_thumbnails", "arguments": arguments, "_meta": {"threadId": thread}})
            probe.dispatch("tools/call", {"name": "save_reference_list", "arguments": {"references": [{"path": str(self.note)}], "baseRevision": 0}, "_meta": {"threadId": "A"}})
            secret = str(self.folder / "other.txt")
            items = call({"paths": [str(self.note), secret]})["_meta"]["referenceThumbnails"]
            self.assertEqual(items[str(self.note)]["status"], "ok")
            self.assertEqual(items[secret], {"status": "not-listed"})
            self.assertEqual(call({"paths": [str(self.note)]}, "B")["_meta"]["referenceThumbnails"][str(self.note)]["status"], "not-listed")
            with self.assertRaises(ValueError):
                call({"paths": [str(self.note)] * 13})


class PickerLifecycleTests(unittest.TestCase):
    def test_cancel_during_cold_start_prevents_the_dialog(self):
        helper = probe.NativePicker()
        writes = []

        class Process:
            returncode = None
            stdin = type("In", (), {"write": lambda self, text: writes.append(text), "flush": lambda self: None})()

            def poll(self):
                return None

        def warm():
            helper.process = Process()
            return True

        def wait_ready(process, ready):
            helper.cancel()  # the user clicks 取消选择 while AppKit starts

        with patch.object(helper, "_warm", side_effect=warm), patch.object(helper, "_wait_ready", side_effect=wait_ready):
            result = helper.request("select", 1)
        self.assertEqual(result["status"], "cancelled")
        self.assertNotIn("select\n", writes)

    def test_helper_that_exits_before_ready_fails_at_once(self):
        helper = probe.NativePicker()
        process = subprocess.Popen(["/usr/bin/false"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.stdout.close)  # No background reader in this fixture.
        process.wait()
        helper.process = process
        with self.assertRaisesRegex(OSError, "退出码 1"):
            helper._wait_ready(process, threading.Event())

    def test_missing_binary_message_is_chinese(self):
        helper = probe.NativePicker()
        with patch.object(probe, "ROOT", Path("/does-not-exist")):
            self.assertFalse(helper.warm())
        self.assertIn("本机选择器未安装", helper.error)


class ProtocolTests(unittest.TestCase):
    def serve(self, lines):
        output = io.StringIO()
        with patch.object(probe.PICKER, "shutdown"):
            probe.serve(iter(lines), output)
        return [json.loads(line) for line in output.getvalue().splitlines()]

    def test_malformed_calls_do_not_stop_stdio(self):
        requests = [{"jsonrpc": "2.0", "method": "tools/call", "id": i, "params": params}
                    for i, params in enumerate(([1], {"name": []}, {"name": "choose_reference_files", "arguments": []},
                                                {"name": "choose_reference_files", "_meta": 5}))]
        requests.append({"jsonrpc": "2.0", "method": "ping", "id": 10})
        with patch.object(probe.PICKER, "select", side_effect=AssertionError("must not open picker")):
            replies = {row["id"]: row for row in self.serve(map(json.dumps, requests))}
        self.assertEqual(replies[10]["result"], {})
        self.assertEqual([replies[i]["error"]["code"] for i in range(4)], [-32602] * 4)

    def test_slow_save_does_not_hold_up_ping(self):
        started, release = threading.Event(), threading.Event()
        original = probe.dispatch

        def dispatch(method, params):
            if method == "tools/call":
                started.set()
                if not release.wait(2):
                    raise AssertionError("ping blocked by saving")
                return {}
            release.set()
            return original(method, params)

        def lines():
            yield json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "save_reference_list"}})
            self.assertTrue(started.wait(1))
            yield json.dumps({"jsonrpc": "2.0", "id": 8, "method": "ping"})

        with patch.object(probe, "dispatch", side_effect=dispatch):
            rows = self.serve(lines())
        self.assertEqual({r["id"]: r["result"] for r in rows}, {7: {}, 8: {}})

    def test_second_picker_fails_fast_without_queuing_or_cancelling_first(self):
        started, release = threading.Event(), threading.Event()

        def pick():
            started.set()
            release.wait(2)
            return {"status": "cancelled", "files": []}

        def lines():
            for identifier in (7, 8):
                yield json.dumps({"jsonrpc": "2.0", "id": identifier, "method": "tools/call",
                                  "params": {"name": "choose_reference_files"}})
                self.assertTrue(started.wait(1))
            yield json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 8}})
            release.set()

        with tempfile.TemporaryDirectory() as folder, patch.object(probe, "PICKER_LOG", Path(folder)/"pick"), \
             patch.object(probe, "choose_files", side_effect=pick) as picker, patch.object(probe.PICKER, "cancel") as cancel:
            rows = {r["id"]: r for r in self.serve(lines())}
        picker.assert_called_once()
        cancel.assert_not_called()
        self.assertEqual(rows[8]["result"]["structuredContent"]["error"]["code"], "busy")

    def test_blank_lines_parse_errors_and_unknown_methods(self):
        rows = self.serve(["\n", "{bad json\n", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "nope"}) + "\n",
                           json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "nope"}}) + "\n"])
        self.assertEqual([row["error"]["code"] for row in rows], [-32700, -32601, -32601])

    def test_host_cancellation_closes_an_open_picker(self):
        started = threading.Event()
        release = threading.Event()

        def choose():
            started.set()
            release.wait(2)
            return {"status": "cancelled", "source": "NSOpenPanel", "files": []}

        def lines():
            yield json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "choose_reference_files"}}) + "\n"
            self.assertTrue(started.wait(1))
            yield json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 7}}) + "\n"

        with tempfile.TemporaryDirectory() as temp, patch.object(probe, "PICKER_LOG", Path(temp) / "picker.jsonl"), \
             patch.object(probe, "choose_files", side_effect=choose), patch.object(probe.PICKER, "cancel", side_effect=release.set) as cancel:
            self.serve(lines())
        cancel.assert_called_once()


class RecoveryTests(unittest.TestCase):
    """A damaged record must cost one record, not the whole shelf."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.state = self.folder / "state"
        self.log = self.folder / "probe.jsonl"
        patcher = patch.object(probe, "LIST_DIR", self.state / "lists")
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(probe, "LOG", self.log)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_one_bad_category_does_not_lose_the_others(self):
        self.log.write_text(json.dumps({"toolContext": {"requestMeta": {"threadId": "A"}},
                                        "panel": {"references": [{"path": "/a.txt", "category": "z" * 100},
                                                                 {"path": "/b.txt"}]}}) + "\n", encoding="utf-8")
        lists = probe.legacy_lists(self.log)
        self.assertEqual([item["path"] for item in lists["A"]], ["/a.txt", "/b.txt"])
        self.assertNotIn("category", lists["A"][0])

    def test_a_write_with_a_bad_category_is_still_refused(self):
        with self.assertRaises(probe.ToolError):
            probe.STORE.save("A", [{"path": "/a.txt", "category": "z" * 100}], 0)

    def test_a_long_legacy_list_is_not_cut_short_in_the_log(self):
        references = [{"path": f"/Users/someone/proj{i}/clip.mp4", "name": "clip.mp4"} for i in range(300)]
        probe.dispatch("tools/call", {"name": "save_probe_snapshot", "arguments": {
            "snapshot": {"schema": 2, "references": references}}, "_meta": {"threadId": "A"}})
        recovered = probe.legacy_lists(self.log)["A"]
        self.assertEqual(len(recovered), 300)
        self.assertEqual(recovered[-1]["path"], references[-1]["path"])

    def test_other_snapshot_lists_stay_bounded(self):
        # Only the reference list may be long; the rest of a snapshot is noise.
        snapshot = {"schema": 2, "events": [{"n": i} for i in range(300)],
                    "references": [{"path": "/a.txt"}]}
        cleaned = probe.scrub_snapshot(snapshot)
        self.assertEqual(len(cleaned["events"]), 150)
        self.assertEqual(len(cleaned["references"]), 1)

    def test_the_slow_tools_include_the_list_save(self):
        # A list save takes the cross-process lock; it must not run inline.
        self.assertIn("save_reference_list", probe.SLOW_TOOLS)

    def test_a_legacy_snapshot_reports_a_conflict_instead_of_claiming_success(self):
        probe.STORE.save("A", [{"path": "/other.txt"}], 0)
        # Another backend moves the list on between the read and the write.
        original_load = probe.ReferenceStore.load

        def racing_load(self, owner):
            revision, references = original_load(self, owner)
            if owner == "A":
                probe.STORE.save("A", [{"path": "/newer.txt"}], revision)
            return revision, references

        with patch.object(probe.ReferenceStore, "load", racing_load):
            answer = probe.dispatch("tools/call", {"name": "save_probe_snapshot", "arguments": {
                "snapshot": {"schema": 2, "references": [{"path": "/legacy.txt"}]}}, "_meta": {"threadId": "A"}})
        self.assertEqual(answer["structuredContent"]["listStatus"], "conflict")
        self.assertEqual([item["path"] for item in probe.STORE.load("A")[1]], ["/newer.txt"])

    def test_commit_before_claim_checkpoint_stays_in_first_project(self):
        store = probe.ReferenceStore()
        store.save("thread-1", [{"path": "/legacy.txt"}], 0)
        write = store.atomic_json
        def interrupted(path, data):
            if data.get("completed") is True:
                raise OSError("disk full")
            write(path, data)
        with patch.object(store, "atomic_json", side_effect=interrupted):
            with self.assertRaises(OSError):
                store.migrate("project:id:first", "thread-1")
        self.assertEqual(store.migrate("project:id:second", "thread-1")[1], [])
        self.assertEqual(store.load("project:id:first")[1][0]["path"], "/legacy.txt")

    def test_a_failed_migration_does_not_strand_the_legacy_list(self):
        legacy = self.folder / "legacy.txt"
        legacy.write_text("x")
        probe.STORE.save("thread-1", [{"path": str(legacy)}], 0)
        first = self.folder / "one"
        second = self.folder / "two"
        first.mkdir()
        second.mkdir()
        store = probe.ReferenceStore()
        owner_one = "project:" + str(first)
        owner_two = "project:" + str(second)
        with patch.object(probe.ReferenceStore, "write", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                store.migrate(owner_one, "thread-1")
        # The chat moved on: the legacy list must still reach the new project.
        revision, references = store.migrate(owner_two, "thread-1")
        self.assertEqual([item["path"] for item in references], [str(legacy)])
        # A completed claim still keeps the list in its first project.
        owner_three = "project:" + str(self.folder / "three")
        (self.folder / "three").mkdir()
        self.assertEqual(store.migrate(owner_three, "thread-1")[1], [])


if __name__ == "__main__":
    unittest.main()
