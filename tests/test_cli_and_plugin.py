"""Tests of the journal summary CLI, the pytest plugin's run metadata, and the
small certificate authority."""

from __future__ import annotations

import importlib.metadata
import sqlite3
import ssl
import sys
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest
from cryptography import x509

from tiny_test_harness import ExpectationFailed, Journal
from tiny_test_harness import __main__ as cli
from tiny_test_harness.pki import CertificateAuthority, common_name, load_csr
from tiny_test_harness.pytest_plugin import git_revision, run_metadata


def run_cli(monkeypatch, capsys, *args: str) -> str:
    monkeypatch.setattr(sys, "argv", ["tiny_test_harness", *args])
    cli.main()
    return capsys.readouterr().out


@pytest.fixture
def filled(tmp_path):
    """A journal with a passed, a failed and an unfinished test, and records
    outside any test."""
    path = tmp_path / "runs.db"
    journal = Journal(path)
    journal.set_metadata(label="no bug", dut="gateway", bugs=["x"], branch="main")
    journal.append("lifecycle", "broker.started", channel="broker")
    journal.start_test("t::passes")
    journal.append("message", "http.request", channel="api", attributes={"target": "/a"})
    journal.finish_test("passed")
    journal.start_test("t::fails")
    journal.finish_test("failed", "AssertionError: wrong\nsecond line")
    journal.start_test("t::never_finishes")
    journal.close()
    return path


def test_cli_shows_the_latest_run(monkeypatch, capsys, filled):
    out = run_cli(monkeypatch, capsys, str(filled))
    assert "1 failed, 1 passed, 1 unfinished" in out
    assert "INCOMPLETE" not in out  # the run itself closed cleanly
    assert "label=no bug, dut=gateway, bugs=['x'], branch=main" in out
    assert "t::fails: FAILED\n  AssertionError: wrong" in out
    assert "http.request" in out and "(outside tests)" in out


def test_cli_filters_by_outcome(monkeypatch, capsys, filled):
    out = run_cli(monkeypatch, capsys, str(filled), "--outcome", "unfinished")
    assert "t::never_finishes: UNFINISHED" in out
    assert "t::passes" not in out and "(outside tests)" not in out


def test_cli_reports_a_missing_file_and_an_empty_database(monkeypatch, capsys, tmp_path):
    with pytest.raises(SystemExit, match="no such file"):
        run_cli(monkeypatch, capsys, str(tmp_path / "missing.db"))
    Journal(tmp_path / "empty.db").close()
    with closing(sqlite3.connect(tmp_path / "empty.db")) as db, db:
        db.execute("DELETE FROM runs")
    with pytest.raises(SystemExit, match="no runs found"):
        run_cli(monkeypatch, capsys, str(tmp_path / "empty.db"))


@pytest.fixture(autouse=True)
def no_commit_from_the_environment(monkeypatch):
    monkeypatch.delenv("TTH_COMMIT", raising=False)
    monkeypatch.delenv("TTH_BRANCH", raising=False)


def test_git_revision_reads_branches_detached_heads_and_packed_refs(tmp_path):
    git = tmp_path / ".git"
    assert git_revision(tmp_path) == {}  # not a repository
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("0123abc\n")
    assert git_revision(tmp_path) == {"commit": "0123abc"}
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    (git / "refs" / "heads" / "main").write_text("feedbeef\n")
    assert git_revision(tmp_path) == {"branch": "main", "commit": "feedbeef"}
    (git / "HEAD").write_text("ref: refs/heads/packed\n")
    (git / "packed-refs").write_text("# pack-refs\ncafe0001 refs/heads/other\ncafe0002 refs/heads/packed\n")
    assert git_revision(tmp_path) == {"branch": "packed", "commit": "cafe0002"}
    (git / "HEAD").write_text("ref: refs/heads/unborn\n")
    assert git_revision(tmp_path) == {"branch": "unborn"}


def test_git_revision_finds_the_repository_above_a_subfolder(tmp_path):
    (tmp_path / ".git" / "refs" / "heads").mkdir(parents=True)
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (tmp_path / ".git" / "refs" / "heads" / "main").write_text("feedbeef\n")
    subfolder = tmp_path / "tests" / "system"
    subfolder.mkdir(parents=True)
    assert git_revision(subfolder) == {"branch": "main", "commit": "feedbeef"}


@pytest.mark.parametrize("absolute", [True, False])
def test_git_revision_reads_a_worktree(tmp_path, absolute):
    main, tree = tmp_path / "main" / ".git", tmp_path / "tree"
    own = main / "worktrees" / "tree"
    own.mkdir(parents=True)
    tree.mkdir()
    (tree / ".git").write_text(f"gitdir: {own if absolute else '../main/.git/worktrees/tree'}\n")
    (own / "commondir").write_text("../..\n")
    (main / "HEAD").write_text("ref: refs/heads/main\n")
    (main / "packed-refs").write_text("cafe0001 refs/heads/main\ncafe0002 refs/heads/fix\n")
    (own / "HEAD").write_text("ref: refs/heads/fix\n")
    assert git_revision(tree) == {"branch": "fix", "commit": "cafe0002"}
    (main / "refs" / "heads").mkdir(parents=True)
    (main / "refs" / "heads" / "fix").write_text("feedbeef\n")
    assert git_revision(tree) == {"branch": "fix", "commit": "feedbeef"}
    (own / "HEAD").write_text("0123abc\n")
    assert git_revision(tree) == {"commit": "0123abc"}


def test_git_revision_of_a_worktree_without_its_repository_is_unknown(tmp_path):
    (tmp_path / ".git").write_text("gitdir: /not/mounted/.git/worktrees/tree\n")
    assert git_revision(tmp_path) == {}


def test_the_environment_gives_the_commit_and_the_branch(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("0123abc\n")
    monkeypatch.setenv("TTH_BRANCH", "fix")
    assert git_revision(tmp_path) == {"branch": "fix", "commit": "0123abc"}
    monkeypatch.setenv("TTH_COMMIT", "feedbeef")
    assert git_revision(tmp_path) == {"branch": "fix", "commit": "feedbeef"}
    monkeypatch.setenv("TTH_BRANCH", "")  # set but empty, as by a detached checkout
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    assert git_revision(tmp_path) == {"commit": "feedbeef"}


def test_run_metadata_has_the_versions_used():
    fields = run_metadata(Path(__file__).parent)
    assert fields["packages"]["h11"] == importlib.metadata.version("h11")
    assert fields["packages"]["paho-mqtt"] == importlib.metadata.version("paho-mqtt")
    assert fields["openssl"] == ssl.OPENSSL_VERSION


def test_run_metadata_includes_the_label_and_says_what_is_unknown(monkeypatch, tmp_path):
    monkeypatch.setenv("TTH_LABEL", "late-renewal")

    def missing(name):
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", missing)
    fields = run_metadata(tmp_path)
    assert fields["label"] == "late-renewal"
    assert fields["python"]
    unknown = {"harness_version", "branch", "commit", "dut", "dut_version", "dut_config"}
    assert {name for name, value in fields.items() if value is None} == unknown
    assert set(fields["packages"].values()) == {None}


def test_a_run_whose_records_could_not_be_stored_does_not_pass(pytester, monkeypatch, tmp_path):
    monkeypatch.setenv("TTH_JOURNAL", str(tmp_path / "run.db"))
    pytester.makeconftest('pytest_plugins = ["tiny_test_harness.pytest_plugin"]')
    pytester.makepyfile(
        """
        def test_background_failure(run_journal):
            run_journal.fail(RuntimeError("disk full"))
        """
    )
    result = pytester.runpytest_subprocess()
    assert result.ret == pytest.ExitCode.INTERNAL_ERROR
    result.stdout.fnmatch_lines(["*tiny-test-harness: harness failed: RuntimeError('disk full')*"])


def test_issue_creates_a_key_and_a_client_certificate():
    ca = CertificateAuthority("Unit CA")
    issued = ca.issue("device-9", valid_for=timedelta(minutes=5))
    assert issued.key_pem.startswith(b"-----BEGIN PRIVATE KEY-----")
    assert common_name(issued.certificate.subject) == "device-9"
    assert common_name(x509.Name([])) is None


def test_load_csr_rejects_garbage_and_bad_signatures():
    with pytest.raises(ExpectationFailed, match="not a PEM certificate request"):
        load_csr(b"hello")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "x")]))
        .sign(key, hashes.SHA256())
    )
    der = bytearray(csr.public_bytes(serialization.Encoding.DER))
    der[-1] ^= 0x01  # break the signature
    tampered = x509.load_der_x509_csr(bytes(der)).public_bytes(serialization.Encoding.PEM)
    with pytest.raises(ExpectationFailed, match="signature is not valid"):
        load_csr(tampered)
