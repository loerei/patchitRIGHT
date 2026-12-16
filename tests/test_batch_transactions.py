"""Tests for batch patching, transactional rollback, and dry-run cache."""

from pathlib import Path
import os
from unittest.mock import patch

from patchitright_mcp.patch_file import patch_file, batch_patch_files, run_startup_recovery
from patchitright_mcp.dry_run import apply_last_dry_run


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


class TestBoundedParallelPhase2AndCancellation:
    """Integration tests for parallel Phase 2 batching, cache_lock wiring, ordering, and cancellation guards."""

    def test_large_mixed_py_ts_batch_glob_skip_and_monolith_cut_source(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        pkg = tmp_path / "pkg"
        pkg.mkdir()

        # 1. 12-file mixed .py/.ts target_glob with skip_unmatched=True
        py_files = []
        ts_files = []
        for i in range(6):
            pf = pkg / f"mod_{i:02d}.py"
            if i < 4:
                pf.write_text(f"def fn_{i}() -> int:\n    return OLD_VAL + {i}\n", encoding="utf-8")
            else:
                pf.write_text(f"def untouched_{i}() -> int:\n    return {i}\n", encoding="utf-8")
            py_files.append(pf)

            tf = pkg / f"comp_{i:02d}.ts"
            if i < 4:
                tf.write_text(f"export function comp{i}(x: number): number {{\n  return OLD_VAL + x + {i};\n}}\n", encoding="utf-8")
            else:
                tf.write_text(f"export function keep{i}(x: number): number {{\n  return x + {i};\n}}\n", encoding="utf-8")
            ts_files.append(tf)

        glob_res = patch_file(
            target_glob=str(pkg / "*.*"),
            search_content="OLD_VAL",
            replace_content="NEW_VAL",
            skip_unmatched=True,
        )
        assert glob_res["success"] is True
        expected_modified = sorted(
            [os.path.normpath(str(p)) for p in (*py_files[:4], *ts_files[:4])]
        )
        assert [m["target_file"] for m in glob_res["modified_files"]] == expected_modified
        assert len(glob_res["skipped_files"]) == 4
        for i in range(4):
            assert "NEW_VAL" in py_files[i].read_text(encoding="utf-8")
            assert "NEW_VAL" in ts_files[i].read_text(encoding="utf-8")

        # 2. 11-item mixed .py/.ts batch with monolith cut_source split
        monolith = tmp_path / "monolith.ts"
        monolith.write_text(
            "export function keepA(): number {\n  return 1;\n}\n\n"
            "export function extractedB(): number {\n  return 2;\n}\n",
            encoding="utf-8",
        )
        extracted_target = tmp_path / "extracted_b.ts"

        batch_items = [
            {
                "target_file": str(extracted_target),
                "action": "write",
                "source_file": str(monolith),
                "source_symbol": "extractedB",
                "cut_source": True,
            },
        ]
        for i in range(5):
            batch_items.append({
                "target_file": str(py_files[i]),
                "action": "patch",
                "search_content": f"return {'NEW_VAL + ' if i < 4 else ''}{i}",
                "replace_content": f"return {i + 100}",
            })
            batch_items.append({
                "target_file": str(ts_files[i]),
                "action": "patch",
                "search_content": f"return {'NEW_VAL + ' if i < 4 else ''}x + {i};",
                "replace_content": f"return x + {i + 100};",
            })

        mixed_res = patch_file(files=batch_items)
        assert mixed_res["success"] is True
        assert "extractedB" in extracted_target.read_text(encoding="utf-8")
        monolith_after = monolith.read_text(encoding="utf-8")
        assert "keepA" in monolith_after
        assert "extractedB" not in monolith_after
        # Deterministic ordering: extracted_target, then alternating py/ts, then standalone cut monolith
        expected_order = [os.path.normpath(item["target_file"]) for item in batch_items] + [
            os.path.normpath(str(monolith))
        ]
        assert [m["target_file"] for m in mixed_res["modified_files"]] == expected_order

    def test_cache_lock_propagated_across_patch_write_delete_and_none_for_single_file(self, tmp_path, monkeypatch):
        import patchitright_mcp.patch_file as patch_file_mod

        monkeypatch.chdir(tmp_path)
        f_patch = tmp_path / "p.py"
        f_del = tmp_path / "d.py"
        f_write = tmp_path / "w.py"
        f_patch.write_text("a = 1\n", encoding="utf-8")
        f_del.write_text("b = 2\n", encoding="utf-8")

        orig_read_snapshot = patch_file_mod.read_file_snapshot
        seen_locks: list[object] = []

        def _spy_read_snapshot(*args, **kwargs):
            seen_locks.append(kwargs.get("cache_lock"))
            return orig_read_snapshot(*args, **kwargs)

        monkeypatch.setattr(patch_file_mod, "read_file_snapshot", _spy_read_snapshot)

        # (a) Mixed files[] batch covering action="patch", "write", "delete"
        batch_res = patch_file(
            files=[
                {"target_file": str(f_patch), "action": "patch", "search_content": "a = 1", "replace_content": "a = 2"},
                {"target_file": str(f_write), "action": "write", "code_content": "c = 3\n"},
                {"target_file": str(f_del), "action": "delete"},
            ]
        )
        assert batch_res["success"] is True
        assert len(seen_locks) == 3
        assert all(lk is not None for lk in seen_locks)
        assert len({id(lk) for lk in seen_locks}) == 1

        # (b) Single-file patch_file passes cache_lock=None
        seen_locks.clear()
        single_res = patch_file(
            target_file=str(f_patch),
            search_content="a = 2",
            replace_content="a = 3",
        )
        assert single_res["success"] is True
        assert seen_locks == [None]

    def test_deterministic_lowest_file_index_error_when_higher_index_fails_first(self, tmp_path, monkeypatch):
        import threading
        import patchitright_mcp.patch_file as patch_file_mod

        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(os, "cpu_count", lambda: 4)

        files = []
        for i in range(5):
            fp = tmp_path / f"f{i}.py"
            fp.write_text(f"val = {i}\n", encoding="utf-8")
            files.append(fp)

        idx4_failed = threading.Event()
        orig_proc = patch_file_mod._process_single_file_in_memory
        f1_norm = os.path.normpath(str(files[1]))
        f4_norm = os.path.normpath(str(files[4]))

        def _sync_proc(*args, **kwargs):
            tf = kwargs.get("target_file")
            if tf == f4_norm:
                res = orig_proc(*args, **kwargs)
                idx4_failed.set()
                return res
            if tf == f1_norm:
                assert idx4_failed.wait(timeout=5.0) is True
            return orig_proc(*args, **kwargs)

        monkeypatch.setattr(patch_file_mod, "_process_single_file_in_memory", _sync_proc)

        res = patch_file(
            files=[
                {"target_file": str(files[0]), "search_content": "val = 0", "replace_content": "val = 10"},
                {"target_file": str(files[1]), "search_content": "MISSING_1", "replace_content": "val = 11"},
                {"target_file": str(files[2]), "search_content": "val = 2", "replace_content": "val = 12"},
                {"target_file": str(files[3]), "search_content": "val = 3", "replace_content": "val = 13"},
                {"target_file": str(files[4]), "search_content": "MISSING_4", "replace_content": "val = 14"},
            ]
        )

        assert "error" in res
        assert res["file_index"] == 1
        assert res["target_file"] == f1_norm
        # Zero files modified on disk
        for i, fp in enumerate(files):
            assert fp.read_text(encoding="utf-8") == f"val = {i}\n"

    def test_cancelled_batch_with_skip_unmatched_returns_cancelled_not_all_skipped(self, tmp_path, monkeypatch):
        import threading
        import patchitright_mcp.patch_file as patch_file_mod
        from patchitright_mcp.batch_runner import BatchSkipped
        from patchitright_mcp.retry_stash import set_current_cancel_event

        monkeypatch.chdir(tmp_path)
        f1 = tmp_path / "a.py"
        f2 = tmp_path / "b.py"
        f1.write_text("x = 1\n", encoding="utf-8")
        f2.write_text("y = 2\n", encoding="utf-8")

        cancel_event = threading.Event()
        orig_run_batch = patch_file_mod.run_batch_items

        def _cancel_after_batch(*args, **kwargs):
            outcomes = orig_run_batch(*args, **kwargs)
            assert len(outcomes) == 2 and all(isinstance(o, BatchSkipped) for o in outcomes)
            cancel_event.set()
            return outcomes

        monkeypatch.setattr(patch_file_mod, "run_batch_items", _cancel_after_batch)

        try:
            set_current_cancel_event(cancel_event)
            res = patch_file(
                target_files=[str(f1), str(f2)],
                search_content="NON_EXISTENT",
                replace_content="X",
                skip_unmatched=True,
            )
        finally:
            set_current_cancel_event(None)

        assert not res.get("success")
        assert "success" not in res
        assert "error" in res
        assert "Operation cancelled after timeout." in res["error"]
        assert "all files skipped" not in res["error"]

    def test_append_source_mutations_entry_and_per_iteration_cancellation_guards(self, tmp_path, monkeypatch):
        import threading
        import patchitright_mcp.patch_file as patch_file_mod
        from patchitright_mcp.patch_file import write_file
        from patchitright_mcp.retry_stash import set_current_cancel_event

        monkeypatch.chdir(tmp_path)

        # 1. Entry guard via single-file write_file(..., cut_source=True)
        src1 = tmp_path / "src1.py"
        src1.write_text("def a():\n    return 1\n\ndef b():\n    return 2\n", encoding="utf-8")
        dst1 = tmp_path / "dst1.py"

        cancel_entry = threading.Event()
        orig_validate = patch_file_mod.validate_source_mutations

        def _set_before_append(*args, **kwargs):
            err = orig_validate(*args, **kwargs)
            cancel_entry.set()
            return err

        monkeypatch.setattr(patch_file_mod, "validate_source_mutations", _set_before_append)

        with patch.object(
            patch_file_mod,
            "_process_single_file_in_memory",
            wraps=patch_file_mod._process_single_file_in_memory,
        ) as spy_proc:
            try:
                set_current_cancel_event(cancel_entry)
                res_entry = write_file(
                    target_file=str(dst1),
                    source_file=str(src1),
                    source_symbol="a",
                    cut_source=True,
                )
            finally:
                set_current_cancel_event(None)

            assert "Operation cancelled after timeout." in res_entry["error"]
            assert spy_proc.call_count == 0
            assert not dst1.exists()

        # Restore validate_source_mutations for test 2
        monkeypatch.setattr(patch_file_mod, "validate_source_mutations", orig_validate)

        # 2. Per-iteration guard across 2 distinct source_path entries in _append_source_mutations
        src2 = tmp_path / "src2.py"
        src2.write_text("def c():\n    return 3\n\ndef d():\n    return 4\n", encoding="utf-8")
        dst2 = tmp_path / "dst2.py"
        dst3 = tmp_path / "dst3.py"

        cancel_iter = threading.Event()
        orig_proc = patch_file_mod._process_single_file_in_memory
        call_count = 0

        def _cancel_on_first_cut(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            res = orig_proc(*args, **kwargs)
            if call_count == 1:
                cancel_iter.set()
            return res

        monkeypatch.setattr(patch_file_mod, "_process_single_file_in_memory", _cancel_on_first_cut)

        try:
            set_current_cancel_event(cancel_iter)
            res_iter = patch_file(
                files=[
                    {
                        "target_file": str(dst2),
                        "action": "write",
                        "source_file": str(src1),
                        "source_symbol": "a",
                        "cut_source": True,
                    },
                    {
                        "target_file": str(dst3),
                        "action": "write",
                        "source_file": str(src2),
                        "source_symbol": "c",
                        "cut_source": True,
                    },
                ]
            )
        finally:
            set_current_cancel_event(None)

        assert "Operation cancelled after timeout." in res_iter["error"]
        assert call_count == 1
        assert not dst2.exists()
        assert not dst3.exists()

