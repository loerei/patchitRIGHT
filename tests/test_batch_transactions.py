"""Tests for batch patching, transactional rollback, and dry-run cache."""

from pathlib import Path
import os
import json
import pytest
from unittest.mock import patch

from patchitright_mcp.patch_file import patch_file, batch_patch_files, run_startup_recovery
from patchitright_mcp.engine import PatchEngine
from patchitright_mcp.dry_run import apply_last_dry_run
from patchitright_mcp.run_cache import get_cache


class TestBatchTransactions:

    def test_batch_patch_success(self, tmp_path, monkeypatch):
        """batch_patch_files must successfully apply multiple diffs atomically."""
        monkeypatch.chdir(tmp_path)
        file_a = tmp_path / "a.py"
        file_b = tmp_path / "b.py"
        file_a.write_text("hello a\n")
        file_b.write_text("hello b\n")

        patches = [
            {"target_file": str(tmp_path / 'a.py'), "patch_content": "@@ -1,1 +1,1 @@\n-hello a\n+world a\n"},
            {"target_file": str(tmp_path / 'b.py'), "patch_content": "@@ -1,1 +1,1 @@\n-hello b\n+world b\n"}
        ]

        res = batch_patch_files(patches=patches, dry_run=False)
        assert "success" in res
        assert res["success"] is True

        assert file_a.read_text() == "world a\n"
        assert file_b.read_text() == "world b\n"


    def test_batch_patch_rollback_on_failure(self, tmp_path, monkeypatch):
        """batch_patch_files must rollback all changes if any single patch validation fails."""
        monkeypatch.chdir(tmp_path)
        file_a = tmp_path / "a.py"
        file_b = tmp_path / "b.py"
        file_a.write_text("hello a\n")
        file_b.write_text("hello b\n")

        patches = [
            {"target_file": str(tmp_path / 'a.py'), "patch_content": "@@ -1,1 +1,1 @@\n-hello a\n+world a\n"},
            # File B has wrong context, which triggers validation failure
            {"target_file": str(tmp_path / 'b.py'), "patch_content": "@@ -1,1 +1,1 @@\n-wrong context\n+world b\n"}
        ]

        res = batch_patch_files(patches=patches, dry_run=False)
        assert "error" in res
        assert f"Validation failed for file {tmp_path / 'b.py'}" in res["error"]

        # Atomic rollback check: verify BOTH files remain untouched
        assert file_a.read_text() == "hello a\n"
        assert file_b.read_text() == "hello b\n"


    def test_batch_patch_auto_recovery(self, tmp_path, monkeypatch):
        """run_startup_recovery must restore target files from .bak if target is unchanged since backup."""
        monkeypatch.chdir(tmp_path)
        file_a = tmp_path / "a.py"
        file_a.write_text("broken content\n")

        # Create a backup file representing the safe old content in the nested backup path
        bak_file = tmp_path / ".patchitRIGHT" / "backups" / "relative" / "a.py"
        bak_file.parent.mkdir(parents=True, exist_ok=True)
        bak_file.write_text("safe content\n")

        # Set modification time of target older or equal to bak to simulate crash state
        import os
        import time
        t = time.time() - 10
        os.utime(file_a, (t, t))
        os.utime(bak_file, (t + 2, t + 2))

        run_startup_recovery(tmp_path)

        assert file_a.read_text() == "safe content\n"
        assert not (tmp_path / ".patchitRIGHT").exists()


    def test_batch_patch_optimistic_locking_conflict(self, tmp_path, monkeypatch):
        """batch_patch_files aborts on real mid-validation disk edit and preserves the concurrent edit."""
        from patchitright_mcp.validators import ValidationService

        monkeypatch.chdir(tmp_path)
        file_a = tmp_path / "a.py"
        file_a.write_text("x = 'v1'\n")

        patches = [
            {"target_file": str(tmp_path / 'a.py'), "search_content": "x = 'v1'", "replace_content": "x = 'patched'"}
        ]

        real_validate = ValidationService.validate_file

        def _mutating_validate(self, filename, content, original_content=None):
            file_a.write_text("x = 'v2'\n")
            return real_validate(self, filename, content, original_content)

        monkeypatch.setattr(ValidationService, "validate_file", _mutating_validate)

        res = batch_patch_files(patches=patches, dry_run=False)
        assert "error" in res
        assert "Optimistic Locking Conflict" in res["error"]
        assert file_a.read_text() == "x = 'v2'\n"


    def test_batch_patch_auto_recovery_skipped_if_newer(self, tmp_path, monkeypatch):
        """run_startup_recovery must NOT restore if target file was modified after the backup."""
        monkeypatch.chdir(tmp_path)
        file_a = tmp_path / "a.py"
        file_a.write_text("user manual edits\n")

        bak_file = tmp_path / ".patchitRIGHT" / "backups" / "relative" / "a.py"
        bak_file.parent.mkdir(parents=True, exist_ok=True)
        bak_file.write_text("safe content\n")

        import os
        import time
        t = time.time()
        # Target file has newer modified time than bak
        os.utime(bak_file, (t - 10, t - 10))
        os.utime(file_a, (t, t))

        run_startup_recovery(tmp_path)

        # Should NOT overwrite, and should delete bak to prevent getting stuck
        assert file_a.read_text() == "user manual edits\n"
        assert not (tmp_path / ".patchitRIGHT").exists()


    def test_body_scope_in_replacements_array(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        app_file = tmp_path / "app.js"
        app_file.write_text("function foo() {\n  return 1;\n}\nfunction bar() {\n  return 2;\n}\n")

        res = patch_file(
            target_file=str(tmp_path / 'app.js'),
            replacements=[
                {"symbol_name": "foo", "symbol_scope": "body", "replace_content": "  return 100;"},
                {"symbol_name": "bar", "symbol_scope": "body", "replace_content": "  return 200;"},
            ],
            dry_run=False,
        )
        assert res.get("success") is True
        expected = "function foo() {\n  return 100;\n}\nfunction bar() {\n  return 200;\n}\n"
        assert app_file.read_text() == expected


    def test_output_schema_multi_file_and_apply_dry_run(self, tmp_path, monkeypatch):
        """batch_patch_files and apply_last_dry_run must return standardized modified_files schema."""
        monkeypatch.chdir(tmp_path)
        f1 = tmp_path / "f1.py"
        f2 = tmp_path / "f2.py"
        f1.write_text("a = 1\n")
        f2.write_text("b = 2\n")

        res_dry = patch_file(
            files=[
                {"target_file": str(tmp_path / 'f1.py'), "search_content": "a = 1", "replace_content": "a = 10"},
                {"target_file": str(tmp_path / 'f2.py'), "search_content": "b = 2", "replace_content": "b = 20"},
            ],
            dry_run=True
        )

        assert res_dry["target_file"] == str(tmp_path / "f1.py")
        assert "diff_content" not in res_dry
        assert res_dry["modified_files"] is not None
        assert len(res_dry["modified_files"]) == 2
        assert res_dry["modified_files"][0]["target_file"] == str(tmp_path / "f1.py")
        assert res_dry["modified_files"][1]["target_file"] == str(tmp_path / "f2.py")

        # Test apply_last_dry_run
        run_id = res_dry["run_id"]
        res_apply = patch_file(
            target_file=None, # or call apply_last_dry_run directly
            files=None
        )
        from patchitright_mcp.patch_file import apply_last_dry_run
        res_applied = apply_last_dry_run(run_id)
        assert res_applied["success"] is True
        assert res_applied["target_file"] == str(tmp_path / "f1.py")
        assert res_applied["modified_files"] is not None
        assert f1.read_text() == "a = 10\n"
        assert f2.read_text() == "b = 20\n"


    def test_multi_file_duplicate_target_rejection(self, tmp_path, monkeypatch):
        """patch_file must reject duplicate target_file paths in files array."""
        monkeypatch.chdir(tmp_path)
        f1 = tmp_path / "file1.py"
        f1.write_text("hello\n")

        res = patch_file(
            files=[
                {"target_file": str(tmp_path / 'file1.py'), "search_content": "hello", "replace_content": "world 1"},
                {"target_file": str(tmp_path / './file1.py'), "search_content": "world 1", "replace_content": "world 2"},
            ]
        )

        assert "error" in res
        assert "Duplicate resolved target_file paths" in res["error"]


    def test_multi_file_batch_patch_file(self, tmp_path, monkeypatch):
        """patch_file with files array must atomically patch multiple files."""
        monkeypatch.chdir(tmp_path)
        f1 = tmp_path / "file1.py"
        f2 = tmp_path / "file2.py"
        f1.write_text("hello 1\n")
        f2.write_text("hello 2\n")

        res = patch_file(
            files=[
                {"target_file": str(tmp_path / 'file1.py'), "search_content": "hello 1", "replace_content": "world 1"},
                {"target_file": str(tmp_path / 'file2.py'), "search_content": "hello 2", "replace_content": "world 2"},
            ],
            dry_run=False
        )

        assert res.get("success") is True
        assert f1.read_text() == "world 1\n"
        assert f2.read_text() == "world 2\n"


    def test_multi_file_conflicting_args_rejection(self, tmp_path, monkeypatch):
        """patch_file must reject calls providing both files array and top-level single-file args."""
        monkeypatch.chdir(tmp_path)
        f1 = tmp_path / "file1.py"
        f1.write_text("hello\n")

        res = patch_file(
            target_file=str(tmp_path / 'file1.py'),
            files=[{"target_file": str(tmp_path / 'file1.py'), "search_content": "hello", "replace_content": "world"}]
        )

        assert "error" in res
        assert "Cannot provide both 'files' array and top-level single-file edit parameters" in res["error"]


    def test_missing_marker_startup_recovery(self, tmp_path, monkeypatch):
        """run_startup_recovery must unlink target paths associated with .missing backup markers."""
        monkeypatch.chdir(tmp_path)
        backup_dir = tmp_path / ".patchitRIGHT" / "backups"
        backup_dir.mkdir(parents=True)

        new_file = tmp_path / "new_created.txt"
        new_file.write_text("should be deleted on recovery\n")

        # Create matching .missing backup marker with recent timestamp
        marker = backup_dir / "new_created.txt.missing"
        marker.write_text("")

        run_startup_recovery(workspace_root=tmp_path)

        assert not new_file.exists()
        assert not marker.exists()



class TestDryRunReturnsRunId:

    def test_patch_file_dry_run_returns_run_id(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        f = tmp_path / "app.py"
        f.write_text("line 1\nline 2\nline 3\n")

        res = patch_file(
            target_file=str(tmp_path / 'app.py'),
            search_content="line 2",
            replace_content="modified line 2",
            dry_run=True,
        )

        assert res["success"] is True
        assert res["dryRun"] is True
        assert "run_id" in res
        assert isinstance(res["run_id"], str)
        assert len(res["run_id"]) > 0
        assert "expires_in" in res
        assert isinstance(res["expires_in"], int)
        assert res["expires_in"] > 0


    def test_batch_patch_files_dry_run_returns_run_id(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        f1 = tmp_path / "a.py"
        f2 = tmp_path / "b.py"
        f1.write_text("hello\nworld\n")
        f2.write_text("foo\nbar\n")

        diff_a = (
            "--- a/a.py\n+++ b/a.py\n"
            "@@ -1,1 +1,1 @@\n-hello\n+HELLO\n"
        )
        diff_b = (
            "--- a/b.py\n+++ b/b.py\n"
            "@@ -1,1 +1,1 @@\n-foo\n+FOO\n"
        )

        res = batch_patch_files(
            patches=[
                {"target_file": str(tmp_path / 'a.py'), "patch_content": diff_a},
                {"target_file": str(tmp_path / 'b.py'), "patch_content": diff_b},
            ],
            dry_run=True,
        )

        assert res["success"] is True
        assert res["dryRun"] is True
        assert "run_id" in res
        assert "expires_in" in res


    def test_patch_file_non_dry_run_has_no_run_id(self, tmp_path, monkeypatch):
        """run_id must NOT appear when actually applying (no cache pollution)."""
        monkeypatch.chdir(tmp_path)
        f = tmp_path / "app.py"
        f.write_text("line 1\nline 2\nline 3\n")

        res = patch_file(
            target_file=str(tmp_path / 'app.py'),
            search_content="line 2",
            replace_content="modified line 2",
            dry_run=False,
        )

        assert res["success"] is True
        assert "run_id" not in res



class TestApplyLastDryRun:

    def test_applies_cached_patch_and_returns_success(self, tmp_path, monkeypatch):
        """Cycle 5 — apply_last_dry_run(run_id) writes the patched file."""
        monkeypatch.chdir(tmp_path)
        f = tmp_path / "app.py"
        original = "line 1\nline 2\nline 3\n"
        f.write_text(original)

        dry_res = patch_file(
            target_file=str(tmp_path / 'app.py'),
            search_content="line 2",
            replace_content="modified line 2",
            dry_run=True,
        )
        run_id = dry_res["run_id"]

        apply_res = apply_last_dry_run(run_id=run_id)

        assert apply_res["success"] is True
        assert "dryRun" not in apply_res
        assert apply_res["run_id"] == run_id
        assert f.read_text() == "line 1\nmodified line 2\nline 3\n"


    def test_fails_on_unknown_run_id(self, tmp_path, monkeypatch):
        """Cycle 6 — apply_last_dry_run fails with clear error for unknown run_id."""
        monkeypatch.chdir(tmp_path)
        res = apply_last_dry_run(run_id="totally-fake-id")
        assert "error" in res
        assert "run_id" in res["error"].lower() or "not found" in res["error"].lower() or "unknown" in res["error"].lower() or "expired" in res["error"].lower()


    def test_fails_if_file_changed_after_dry_run(self, tmp_path, monkeypatch):
        """Cycle 7 — apply_last_dry_run rejects apply if file changed since dry-run."""
        monkeypatch.chdir(tmp_path)
        f = tmp_path / "app.py"
        f.write_text("line 1\nline 2\nline 3\n")

        dry_res = patch_file(
            target_file=str(tmp_path / 'app.py'),
            search_content="line 2",
            replace_content="modified line 2",
            dry_run=True,
        )
        run_id = dry_res["run_id"]

        # Mutate the file after the dry-run
        f.write_text("line 1\nSOMETHING CHANGED\nline 3\n")

        apply_res = apply_last_dry_run(run_id=run_id)
        assert "error" in apply_res
        assert "modified" in apply_res["error"].lower() or "changed" in apply_res["error"].lower() or "conflict" in apply_res["error"].lower() or "hash" in apply_res["error"].lower()
        # File must NOT be overwritten with the stale patch
        assert f.read_text() == "line 1\nSOMETHING CHANGED\nline 3\n"


    def test_applies_batch_patch_for_all_files(self, tmp_path, monkeypatch):
        """Cycle 8 — apply_last_dry_run works for batch (multiple files)."""
        monkeypatch.chdir(tmp_path)
        f1 = tmp_path / "a.py"
        f2 = tmp_path / "b.py"
        f1.write_text("hello\nworld\n")
        f2.write_text("foo\nbar\n")

        diff_a = (
            "--- a/a.py\n+++ b/a.py\n"
            "@@ -1,1 +1,1 @@\n-hello\n+HELLO\n"
        )
        diff_b = (
            "--- a/b.py\n+++ b/b.py\n"
            "@@ -1,1 +1,1 @@\n-foo\n+FOO\n"
        )

        dry_res = batch_patch_files(
            patches=[
                {"target_file": str(tmp_path / 'a.py'), "patch_content": diff_a},
                {"target_file": str(tmp_path / 'b.py'), "patch_content": diff_b},
            ],
            dry_run=True,
        )
        run_id = dry_res["run_id"]

        apply_res = apply_last_dry_run(run_id=run_id)
        assert apply_res["success"] is True
        assert f1.read_text() == "HELLO\nworld\n"
        assert f2.read_text() == "FOO\nbar\n"


    def test_line_ending_normalization(self, tmp_path, monkeypatch):
        """Line endings must be normalized internally, and original line endings preserved."""
        monkeypatch.chdir(tmp_path)
        app_file = tmp_path / "app.py"
        # File with CRLF
        app_file.write_bytes(b"line 1\r\nline 2\r\nline 3\r\n")

        # Patch with LF
        res = patch_file(
            target_file=str(tmp_path / 'app.py'),
            search_content="line 2\n",
            replace_content="modified line 2\n",
            dry_run=False
        )
        assert res["success"] is True
        # Original CRLF line ending should be preserved
        assert app_file.read_bytes() == b"line 1\r\nmodified line 2\r\nline 3\r\n"


    def test_python_ast_syntax_check(self, tmp_path, monkeypatch):
        """Python AST check should reject syntactically invalid Python code."""
        monkeypatch.chdir(tmp_path)
        app_file = tmp_path / "app.py"
        app_file.write_text("def func():\n    pass\n")

        # Patch that introduces a syntax error
        res = patch_file(
            target_file=str(tmp_path / 'app.py'),
            search_content="    pass",
            replace_content="    pass\n    if :",
            dry_run=False
        )
        assert "error" in res
        assert "Syntax Error" in res["error"]
        # Original content should be untouched
        assert app_file.read_text() == "def func():\n    pass\n"


    def test_multi_patch_replacements(self, tmp_path, monkeypatch):
        """Multi-patch replacements should apply bottom-up to prevent line drift."""
        monkeypatch.chdir(tmp_path)
        app_file = tmp_path / "app.py"
        app_file.write_text("line 1\nline 2\nline 3\nline 4\n")

        # Edit line 4 and line 2 in one call
        res = patch_file(
            target_file=str(tmp_path / 'app.py'),
            replacements=[
                {"search_content": "line 2", "replace_content": "new line 2\nand extra 2", "start_line": 2, "end_line": 2},
                {"search_content": "line 4", "replace_content": "new line 4\nand extra 4", "start_line": 4, "end_line": 4},
            ],
            dry_run=False
        )
        assert res["success"] is True
        assert app_file.read_text() == "line 1\nnew line 2\nand extra 2\nline 3\nnew line 4\nand extra 4\n"


    def test_multi_patch_intermediate_syntax_invalid(self, tmp_path, monkeypatch):
        """Multi-patch replacements should succeed even if intermediate states are invalid, provided final is valid."""
        monkeypatch.chdir(tmp_path)
        app_file = tmp_path / "app.py"
        app_file.write_text("x = 1\ny = 2\n")

        res = patch_file(
            target_file=str(tmp_path / 'app.py'),
            replacements=[
                {"search_content": "x = 1", "replace_content": "def func():\n    x = 1", "start_line": 1, "end_line": 1},
                {"search_content": "y = 2", "replace_content": "    y = 2", "start_line": 2, "end_line": 2},
            ],
            dry_run=False
        )
        assert res["success"] is True
        assert app_file.read_text() == "def func():\n    x = 1\n    y = 2\n"


    def test_ruff_linter_warnings(self, tmp_path, monkeypatch):
        """Ruff/Linter warnings should be returned in message for Python files."""
        monkeypatch.chdir(tmp_path)
        app_file = tmp_path / "app.py"
        app_file.write_text("def func():\n    pass\n")

        # Patch that introduces an unused import (F401)
        res = patch_file(
            target_file=str(tmp_path / 'app.py'),
            search_content="    pass",
            replace_content="    import os\n    pass",
            dry_run=False
        )
        assert res["success"] is True
        assert "warnings" in res
        assert any("F401" in w for w in res["warnings"])


    def test_mixed_action_batch_atomic_commit_and_rollback(self, tmp_path, monkeypatch):
        """files[] supports mixed action='write'|'patch'|'delete' atomically with rollback on failure."""
        monkeypatch.chdir(tmp_path)
        keep_file = tmp_path / "keep.py"
        keep_file.write_text("x = 1\n")
        obsolete_file = tmp_path / "obsolete.py"
        obsolete_file.write_text("OLD = True\n")

        # Fail late in batch (syntax error in keep.py patch) -> created/deleted files must stay untouched
        fail_res = patch_file(
            files=[
                {"target_file": str(tmp_path / 'obsolete.py'), "action": "delete"},
                {"target_file": str(tmp_path / 'fresh.py'), "action": "write", "code_content": "NEW = 1\n"},
                {"target_file": str(tmp_path / 'keep.py'), "action": "patch", "search_content": "x = 1", "replace_content": "if :"},
            ]
        )
        assert "error" in fail_res
        assert obsolete_file.exists()
        assert not (tmp_path / "fresh.py").exists()
        assert keep_file.read_text() == "x = 1\n"

        # Valid mixed batch via dry_run + apply_last_dry_run
        from patchitright_mcp.patch_file import apply_last_dry_run

        dry_res = patch_file(
            files=[
                {"target_file": str(tmp_path / 'obsolete.py'), "action": "delete"},
                {"target_file": str(tmp_path / 'fresh.py'), "action": "write", "code_content": "NEW = 1\n"},
                {"target_file": str(tmp_path / 'keep.py'), "action": "patch", "search_content": "x = 1", "replace_content": "x = 2"},
            ],
            dry_run=True,
        )
        assert dry_res["success"] is True
        assert obsolete_file.exists()
        assert not (tmp_path / "fresh.py").exists()

        applied = apply_last_dry_run(dry_res["run_id"])
        assert applied["success"] is True
        assert not obsolete_file.exists()
        assert (tmp_path / "fresh.py").read_text() == "NEW = 1\n"
        assert keep_file.read_text() == "x = 2\n"


class TestNestedCanonicalBackupRecovery:

    def test_interrupted_commit_nested_recovery_all_entrypoints(self, tmp_path, monkeypatch):
        """Interrupted commits via patch_file, write_file, and apply_last_dry_run anchor backups to workspace root."""
        from patchitright_mcp.patch_file import write_file
        from patchitright_mcp.transaction import FileTransaction

        monkeypatch.chdir(tmp_path)
        comp_dir = tmp_path / "src" / "components"
        comp_dir.mkdir(parents=True)
        btn = comp_dir / "Button.tsx"
        card = comp_dir / "Card.tsx"
        btn.write_text("export const Button = () => 1;\n")
        card.write_text("export const Card = () => 1;\n")

        def _raise_oserror(self, modifications):
            # Simulate partial corruption before crash
            for p in modifications:
                p.write_text("// corrupted mid-commit\n")
            raise OSError("Simulated crash during commit")

        # 1. patch_file on single nested file
        with monkeypatch.context() as m:
            m.setattr(FileTransaction, "commit", _raise_oserror)
            res = patch_file(
                target_file=str(tmp_path / 'src/components/Button.tsx'),
                search_content="() => 1",
                replace_content="() => 2",
            )
            assert "error" in res

        assert (tmp_path / ".patchitRIGHT" / "backups" / "relative" / "src" / "components" / "Button.tsx").exists()
        assert not (comp_dir / ".patchitRIGHT").exists()
        run_startup_recovery()
        assert btn.read_text() == "export const Button = () => 1;\n"
        assert not (tmp_path / ".patchitRIGHT").exists()

        # 2. patch_file batch on multiple files in the same nested subdirectory
        with monkeypatch.context() as m:
            m.setattr(FileTransaction, "commit", _raise_oserror)
            res = patch_file(
                files=[
                    {
                        "target_file": str(tmp_path / 'src/components/Button.tsx'),
                        "search_content": "() => 1",
                        "replace_content": "() => 2",
                    },
                    {
                        "target_file": str(tmp_path / 'src/components/Card.tsx'),
                        "search_content": "() => 1",
                        "replace_content": "() => 2",
                    },
                ]
            )
            assert "error" in res

        assert (tmp_path / ".patchitRIGHT" / "backups" / "relative" / "src" / "components" / "Button.tsx").exists()
        assert (tmp_path / ".patchitRIGHT" / "backups" / "relative" / "src" / "components" / "Card.tsx").exists()
        assert not (comp_dir / ".patchitRIGHT").exists()
        run_startup_recovery()
        assert btn.read_text() == "export const Button = () => 1;\n"
        assert card.read_text() == "export const Card = () => 1;\n"
        assert not (tmp_path / ".patchitRIGHT").exists()

        # 3. write_file on nested path
        with monkeypatch.context() as m:
            m.setattr(FileTransaction, "commit", _raise_oserror)
            res = write_file(
                target_file=str(tmp_path / 'src/components/Button.tsx'),
                content="export const Button = () => 3;\n",
                overwrite=True,
            )
            assert "error" in res

        assert (tmp_path / ".patchitRIGHT" / "backups" / "relative" / "src" / "components" / "Button.tsx").exists()
        assert not (comp_dir / ".patchitRIGHT").exists()
        run_startup_recovery()
        assert btn.read_text() == "export const Button = () => 1;\n"
        assert not (tmp_path / ".patchitRIGHT").exists()

        # 4. apply_last_dry_run on nested path
        dry_res = patch_file(
            target_file=str(tmp_path / 'src/components/Button.tsx'),
            search_content="() => 1",
            replace_content="() => 4",
            dry_run=True,
        )
        assert dry_res["success"] is True
        with monkeypatch.context() as m:
            m.setattr(FileTransaction, "commit", _raise_oserror)
            res = apply_last_dry_run(dry_res["run_id"])
            assert "error" in res

        assert (tmp_path / ".patchitRIGHT" / "backups" / "relative" / "src" / "components" / "Button.tsx").exists()
        assert not (comp_dir / ".patchitRIGHT").exists()
        run_startup_recovery()
        assert btn.read_text() == "export const Button = () => 1;\n"
        assert not (tmp_path / ".patchitRIGHT").exists()


class TestSnapshotOptimisticLocking:

    def test_write_file_concurrent_creation_and_overwrite_conflicts(self, tmp_path, monkeypatch):
        """write_file aborts on mid-validation concurrent creation/overwrite and preserves external edits."""
        from patchitright_mcp.patch_file import write_file
        from patchitright_mcp.validators import ValidationService

        monkeypatch.chdir(tmp_path)
        real_validate = ValidationService.validate_file

        # 1. Concurrent creation of previously missing file
        new_file = tmp_path / "new.py"

        def _create_mid_validate(self, filename, content, original_content=None):
            new_file.write_text("# concurrently created\n")
            return real_validate(self, filename, content, original_content)

        with monkeypatch.context() as m:
            m.setattr(ValidationService, "validate_file", _create_mid_validate)
            res = write_file(target_file=str(tmp_path / 'new.py'), code_content="x = 1\n")

        assert "error" in res
        assert "Optimistic Locking Conflict" in res["error"]
        assert new_file.read_text() == "# concurrently created\n"

        # 2. Concurrent overwrite of existing file
        existing_file = tmp_path / "existing.py"
        existing_file.write_text("a = 1\n")

        def _edit_mid_validate(self, filename, content, original_content=None):
            existing_file.write_text("a = 999\n")
            return real_validate(self, filename, content, original_content)

        with monkeypatch.context() as m:
            m.setattr(ValidationService, "validate_file", _edit_mid_validate)
            res = write_file(target_file=str(tmp_path / 'existing.py'), code_content="a = 2\n", allow_overwrite=True)

        assert "error" in res
        assert "Optimistic Locking Conflict" in res["error"]
        assert existing_file.read_text() == "a = 999\n"

    def test_source_file_concurrent_edit_conflicts(self, tmp_path, monkeypatch):
        """Concurrent edits to source_file after slicing abort cut_source and delete_source without overwriting."""
        from patchitright_mcp.patch_file import write_file
        from patchitright_mcp.validators import ValidationService

        monkeypatch.chdir(tmp_path)
        real_validate = ValidationService.validate_file

        # 1. cut_source=True
        src = tmp_path / "src_cut.py"
        src.write_text("def keep():\n    return 1\n\ndef move_me():\n    return 2\n")
        target = tmp_path / "dest_cut.py"

        def _mutate_src_cut(self, filename, content, original_content=None):
            if Path(filename).name == "dest_cut.py":
                src.write_text("# external edit to src_cut\n")
            return real_validate(self, filename, content, original_content)

        with monkeypatch.context() as m:
            m.setattr(ValidationService, "validate_file", _mutate_src_cut)
            res = write_file(
                target_file=str(tmp_path / 'dest_cut.py'),
                source_file=str(tmp_path / 'src_cut.py'),
                source_start_line=4,
                source_end_line=5,
                cut_source=True,
            )

        assert "error" in res
        assert "Optimistic Locking Conflict" in res["error"]
        assert src.read_text() == "# external edit to src_cut\n"
        assert not target.exists()

        # 2. delete_source=True
        src_del = tmp_path / "src_del.py"
        src_del.write_text("x = 1\n")
        dest_del = tmp_path / "dest_del.py"

        def _mutate_src_del(self, filename, content, original_content=None):
            src_del.write_text("x = 42\n")
            return real_validate(self, filename, content, original_content)

        with monkeypatch.context() as m:
            m.setattr(ValidationService, "validate_file", _mutate_src_del)
            res = write_file(
                target_file=str(tmp_path / 'dest_del.py'),
                source_file=str(tmp_path / 'src_del.py'),
                delete_source=True,
            )

        assert "error" in res
        assert "Optimistic Locking Conflict" in res["error"]
        assert src_del.read_text() == "x = 42\n"
        assert not dest_del.exists()

    def test_apply_last_dry_run_toctou_between_hash_check_and_register_file(self, tmp_path, monkeypatch):
        """Concurrent disk edit after _verify_dry_run_hashes and before register_file aborts apply_last_dry_run."""
        from patchitright_mcp.transaction import FileTransaction

        monkeypatch.chdir(tmp_path)
        f = tmp_path / "app.py"
        f.write_text("v = 'v1'\n")

        dry_res = patch_file(
            target_file=str(tmp_path / 'app.py'),
            search_content="v = 'v1'",
            replace_content="v = 'patched'",
            dry_run=True,
        )
        assert dry_res["success"] is True

        real_register = FileTransaction.register_file

        def _mutate_before_register(self, target_path, *args, **kwargs):
            f.write_text("v = 'v2'\n")
            return real_register(self, target_path, *args, **kwargs)

        monkeypatch.setattr(FileTransaction, "register_file", _mutate_before_register)

        res = apply_last_dry_run(dry_res["run_id"])
        assert "error" in res
        assert "Optimistic Locking Conflict" in res["error"]
        assert f.read_text() == "v = 'v2'\n"

    def test_execute_file_plan_write_backups_and_cleanup_invariants(self, tmp_path, monkeypatch):
        """execute_file_plan skips write_backups & cleanup on pre-commit paths and cleans up on write_backups OSError."""
        from patchitright_mcp.transaction import FileTransaction
        from patchitright_mcp.tx_executor import execute_file_plan

        monkeypatch.chdir(tmp_path)
        sentinel = tmp_path / ".patchitRIGHT" / "deferred_sentinel"
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text("owned by deferred commit")

        target = tmp_path / "a.py"
        target.write_bytes(b"x = 1\n")

        def _make_tx(original_bytes: bytes):
            tx = FileTransaction(tmp_path)
            tx.register_file(target, original_bytes=original_bytes)
            pf = {
                "target_file": str(tmp_path / 'a.py'),
                "target_path": target,
                "patched_content": "x = 2\n",
                "file_content": "x = 1\n",
                "file_exists": True,
                "action": "patch",
                "is_binary": False,
                "occurrences": 1,
                "warnings": [],
                "suggestion": "",
                "engine": None,
            }
            return tx, [pf], {str(target): "x = 1\n"}, {target: "x = 2\n"}

        # 1. dry_run=True -> write_backups NOT called, sentinel preserved
        tx, pfs, origs, mods = _make_tx(b"x = 1\n")
        with patch.object(FileTransaction, "write_backups", side_effect=AssertionError("must not call")) as mock_wb:
            res = execute_file_plan(pfs, tx, origs, mods, dry_run=True)
            assert res["success"] is True
            mock_wb.assert_not_called()
        assert sentinel.exists()

        # 2. Optimistic locking conflict -> write_backups NOT called, sentinel preserved
        tx, pfs, origs, mods = _make_tx(b"stale\n")
        with patch.object(FileTransaction, "write_backups", side_effect=AssertionError("must not call")) as mock_wb:
            res = execute_file_plan(pfs, tx, origs, mods, dry_run=False)
            assert "Optimistic Locking Conflict" in res["error"]
            mock_wb.assert_not_called()
        assert sentinel.exists()

        # 3. Cancelled before write_backups -> write_backups NOT called, sentinel preserved
        tx, pfs, origs, mods = _make_tx(b"x = 1\n")
        with (
            patch("patchitright_mcp.tx_executor.is_current_op_cancelled", return_value=True),
            patch.object(FileTransaction, "write_backups", side_effect=AssertionError("must not call")) as mock_wb,
        ):
            res = execute_file_plan(pfs, tx, origs, mods, dry_run=False)
            assert "cancelled" in res["error"].lower()
            mock_wb.assert_not_called()
        assert sentinel.exists()

        # 4. write_backups raises OSError -> error returned and cleanup() called
        tx, pfs, origs, mods = _make_tx(b"x = 1\n")
        with patch.object(FileTransaction, "write_backups", side_effect=OSError("ENOSPC")):
            res = execute_file_plan(pfs, tx, origs, mods, dry_run=False)
            assert "Failed to prepare transaction backups" in res["error"]
        assert not sentinel.exists()

