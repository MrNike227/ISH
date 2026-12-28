"""Exercise the real validator and disk transaction with an isolated fake Sandbox executor."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import change_history as history
import workshop_service as service
from code_edits import make_unified_diff
from github_pr import GitHubProposalError, create_draft_pull_request_from_bundle, load_tested_proposal_bundle
from improvement_testing import test_change_bundle as run_in_sandbox


class VerifiedTransactionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.source = base / "source"
        self.updates = base / "Updates"
        (self.source / "tests").mkdir(parents=True)
        env = patch.dict(os.environ, APPDATA=str(base), MOYA_PROJECT_DIR=str(self.source))
        env.start()
        self.addCleanup(env.stop)
        temp = patch("improvement_testing.get_temp_directory", return_value=base)
        temp.start()
        self.addCleanup(temp.stop)
        self.old = {"example.py": "VALUE = 1\r\n", "consumer.py": "value = 1\n",
                    "tests/test_consumer.py": "def test_value(): assert 1\n", "tests/test_example.py": None}
        self.new = {"example.py": "VALUE = 2\n", "consumer.py": "value = 2\n",
                    "tests/test_consumer.py": "def test_value(): assert 2\n",
                    "tests/test_example.py": "raise RuntimeError('must never be run on the host')\n"}
        for path, text in self.old.items():
            if text is not None:
                (self.source / path).write_bytes(text.encode())
        self.patch = make_unified_diff(self.old, self.new)
        self.bundle = self._tested()

    def _tested(self):
        bundle = service.save_bundle(self.updates, self.patch, "Two modules and two tests")

        def fake(project, results, timeout):
            changed = (project / "tests/test_example.py").exists()
            ids = ["test_consumer.Tests.test_value"]
            if changed:
                ids.append("test_example.Tests.test_new")
            return dict(passed=True, sandboxed=True, failures=0, errors=0, tests_exit_code=0,
                        successful_ids=ids, ids_complete=True, tests_run=len(ids),
                        timings=[dict(name=ids[0], code="hash", ns=100)])

        report = run_in_sandbox(bundle, self.source, sandbox_executor=fake)
        self.assertTrue(report["passed"], report)
        return bundle

    def mutate(self, name, **updates):
        path = self.bundle / name
        data = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**data, **updates}), encoding="utf-8")
        return data

    def check_sources(self, files):
        for relative, expected in files.items():
            path = self.source / relative
            if expected is None:
                self.assertFalse(path.exists(), relative)
            else:
                self.assertEqual(path.read_bytes(), expected.encode(), relative)

    def apply(self):
        return service.apply_verified(self.updates, self.patch)

    def test_group_application_undo_and_redo_preserve_bytes_and_new_test_absence(self):
        with patch("subprocess.run", side_effect=AssertionError("host code execution")):
            folder = self.apply()
            self.assertTrue(folder.is_dir())
            self.check_sources(self.new)
            rows = service.inspect_project("История", self.updates, "")
            self.assertEqual(len(rows), 1)
            for name in self.old:
                self.assertIn(name, rows[0].detail)
            restored = history.rollback_change(self.source, rows[0].undo)
            self.check_sources(self.old)
            history.rollback_change(self.source, restored.name)
            self.check_sources(self.new)
        self.assertEqual(len(history.list_changes(self.source)), 3)

    def test_failed_write_restores_every_earlier_file_and_no_applied_record(self):
        replace = history._replace

        def fail_third(path, *args):
            if path.name == "test_consumer.py":
                raise OSError("disk full")
            replace(path, *args)

        with patch("change_history._replace", side_effect=fail_third), self.assertRaisesRegex(RuntimeError, "восстановлена"):
            self.apply()
        self.check_sources(self.old)
        self.assertFalse(history.list_changes(self.source))

    def test_changed_bundle_during_post_write_check_restores_all_targets(self):
        original = service.load_tested_proposal_bundle

        def swap_report(path):
            if (self.source / "tests/test_example.py").exists():
                self.mutate("test_report.json", tests_run=3)
            return original(path)

        with patch("workshop_service.load_tested_proposal_bundle", side_effect=swap_report):
            with self.assertRaisesRegex(RuntimeError, "восстановлена"):
                self.apply()
        self.check_sources(self.old)
        self.assertFalse(history.list_changes(self.source))

    def test_intervening_edit_is_preserved_but_remaining_files_still_roll_back(self):
        original = service.load_tested_proposal_bundle

        def edit(path):
            if (self.source / "tests/test_example.py").exists():
                (self.source / "consumer.py").write_bytes(b"personal = 1")
            return original(path)

        with patch("workshop_service.load_tested_proposal_bundle", side_effect=edit):
            with self.assertRaisesRegex(RuntimeError, "consumer.py"):
                self.apply()
        self.check_sources({**self.old, "consumer.py": "personal = 1"})
        self.assertFalse(history.list_changes(self.source))

    def test_manual_rollback_checks_all_hashes_before_writing(self):
        folder = self.apply()
        target = self.source / "tests/test_example.py"
        target.write_bytes(b"personal = 1")
        with self.assertRaisesRegex(ValueError, "изменился"):
            history.rollback_change(self.source, folder.name)
        self.check_sources({**self.new, "tests/test_example.py": "personal = 1"})
        target.write_bytes(self.new["tests/test_example.py"].encode())
        (folder / "2.bak").write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, "Контрольная сумма"):
            history.rollback_change(self.source, folder.name)
        self.check_sources(self.new)

    def test_unrelated_report_or_missing_checksum_cannot_authorize_multiple_files(self):
        data = self.mutate("test_report.json", patch_sha256="b" * 64)
        with self.assertRaisesRegex(ValueError, "Sandbox"):
            self.apply()
        data.pop("patch_sha256")
        data.pop("checked_hashes")
        (self.bundle / "test_report.json").write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "контрольных сумм"):
            self.apply()
        self.check_sources(self.old)

    def test_same_diff_retested_manually_cannot_override_missing_or_denied_review(self):
        self._tested()
        for key in ("agent", "review"):
            for status in ("pending", "rejected"):
                with self.subTest(key=key, status=status):
                    self.mutate("manifest.json", **{key: {"status": status}})
                    self._tested()
                    with self.assertRaisesRegex(ValueError, "не одобрен"):
                        self.apply()
                    self.check_sources(self.old)
            self.mutate("manifest.json", **{key: {"status": "approved"}})
        self.apply()
        self.check_sources(self.new)

    def test_retested_duplicate_cannot_be_published_after_critic_rejected_the_same_diff(self):
        self.mutate("manifest.json", review={"status": "rejected"})
        duplicate = self._tested()
        request = Mock()
        with self.assertRaisesRegex(GitHubProposalError, "не одобрен"):
            create_draft_pull_request_from_bundle("a/b", "placeholder", "main", duplicate, request=request)
        request.assert_not_called()

    def test_failed_duplicate_with_equal_timestamp_is_not_ignored(self):
        duplicate = self._tested()
        self.mutate("test_report.json", passed=False)
        for bundle in (self.bundle, duplicate):
            os.utime(bundle / "manifest.json", (1000000000, 1000000000))
        with self.assertRaisesRegex(ValueError, "Sandbox"):
            self.apply()
        self.check_sources(self.old)

    def test_review_approval_requires_evidence_for_new_tests_and_startup(self):
        self.mutate("manifest.json", agent={"status": "approved"})
        old = self.mutate("test_report.json", regression={"available": False})
        with self.assertRaisesRegex(GitHubProposalError, "прежних"):
            load_tested_proposal_bundle(self.bundle)
        self.mutate("test_report.json", regression=old["regression"],
                    startup={"available": True, "before_ms": 150, "after_ms": 170})
        with self.assertRaisesRegex(GitHubProposalError, "ускорение"):
            load_tested_proposal_bundle(self.bundle)
        self.check_sources(self.old)

    def test_review_approval_cannot_override_measured_regression(self):
        self.mutate("manifest.json", agent={"status": "approved"})
        self.mutate("test_report.json", performance={"count": 1, "percent": 30})
        with self.assertRaises(GitHubProposalError):
            load_tested_proposal_bundle(self.bundle)
        with self.assertRaises(ValueError):
            self.apply()
        self.check_sources(self.old)

    def test_test_file_appearing_after_review_is_never_overwritten(self):
        (self.source / "tests/test_example.py").write_bytes(b"custom = 1")
        with self.assertRaises(ValueError):
            self.apply()
        self.check_sources({**self.old, "tests/test_example.py": "custom = 1"})

    def test_hard_link_to_source_is_rejected_before_first_write(self):
        other = self.source.parent / "other.py"
        os.link(self.source / "consumer.py", other)
        with self.assertRaisesRegex(ValueError, "ссылка"):
            self.apply()
        self.check_sources(self.old)
        self.assertEqual(other.read_bytes(), self.old["consumer.py"].encode())

    def test_edited_history_cannot_direct_undo_outside_project(self):
        folder = self.apply()
        path = folder.with_suffix(".json")
        data = json.loads(path.read_text(encoding="utf-8"))
        data["files"][-1]["path"] = "../unrelated.py"
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(ValueError):
            history.rollback_change(self.source, folder.name)
        self.check_sources(self.new)
