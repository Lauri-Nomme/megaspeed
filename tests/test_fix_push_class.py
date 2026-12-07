"""The bundle corrector must prove its effect (prd/101 §1).

A corrector that reads a bundle and writes an identical one is indistinguishable
from a successful one: the operator scps and imports it. These tests pin the
contract row by row:

* an existing ``--out`` is refused before any network work, byte-for-byte
  untouched;
* a run whose classifier changes nothing exits non-zero, prints its reasons and
  removes the output;
* a partial failure writes the artifact but exits non-zero;
* a successful run prints its delta and re-reads the written bundle to assert
  the changed rows are there -- and removes the artifact if they are not.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[1]

MANIFEST = {
    "schema_version": 1,
    "classifier_version": "deterministic-v2",
    "source": "bitbucket-dc",
    "created_at": "2026-12-01T00:00:00",
}


def _tool_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "fix_push_class_tool", REPO / "tools" / "fix_push_class.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _config(root: Path):
    return SimpleNamespace(
        base_url="http://bb.example",
        auth_token="",
        auth_user="",
        auth_password="",
        page_limit=25,
        db_path=root / "demo.duckdb",
        identity_path=root / "identity.json",
    )


def _bundle(path: Path, pr_count: int = 1) -> Path:
    """A minimal but *real* readable bundle: PR objects + pr_pushed events."""
    from ingest.bundle import write_bundle

    events, objects = [], []
    for pr_id in range(1, pr_count + 1):
        pr_object = f"PR:DEMO/demo#{pr_id}"
        rev_object = f"PRREV:DEMO/demo#{pr_id}:1"
        objects.append({
            "object_type": "PR", "object_id": pr_object, "repo": "DEMO/demo",
            "pr_id": pr_id, "ticket_keys": [f"DEMO-{pr_id}"], "attributes": {},
        })
        objects.append({
            "object_type": "PRREV", "object_id": rev_object, "repo": "DEMO/demo",
            "pr_id": pr_id, "attributes": {"push_index": 1},
        })
        events.append({
            "event_key": f"DEMO/demo#{pr_id}:pr_pushed:1",
            "ts": datetime(2026, 12, 1),
            "activity": "pr_pushed",
            "actor": "AbCd",
            "repo": "DEMO/demo",
            "pr_id": pr_id,
            "objects": [pr_object, rev_object],
            "attributes": {"push_index": 1},
            "classifier_version": "deterministic-v2",
            "as_of": datetime(2026, 12, 1),
        })
    write_bundle(path, manifest=MANIFEST, events=events, objects=objects)
    return path


class _Client:
    def __init__(self, *, fail_pr: int | None = None):
        self.fail_pr = fail_pr

    def pull_request(self, project, repo, pr_id):
        if pr_id == self.fail_pr:
            raise RuntimeError("server said no")
        return {}

    def iter_commits(self, project, repo, pr_id):
        return []

    def iter_activities(self, project, repo, pr_id):
        return [{"id": 1, "createdDate": 1}]


def _classifier():
    classifier = mock.Mock()

    def annotate(project, repo, detail, activities):
        activities[0]["megaspeedPatchId"] = {"push_class": "content"}

    def annotate_diff_size(project, repo, detail, commits):
        detail["megaspeedDiffSize"] = {"lines_added": 2, "lines_removed": 1}

    classifier.annotate.side_effect = annotate
    classifier.annotate_diff_size.side_effect = annotate_diff_size
    classifier.report.return_value = {"reasons": {}}
    return classifier


def _run(tool, root: Path, input_bundle: Path, out: Path, *, client=None, classifier=None,
         write=None, extra=()):
    argv = [
        "fix_push_class.py", "--bundle", str(input_bundle), "--out", str(out),
        "--state-dir", str(root / "state"), *extra,
    ]
    patches = [
        mock.patch.object(tool, "load_config", return_value=_config(root)),
        mock.patch.object(tool, "HttpTransport", return_value=object()),
        mock.patch.object(tool, "BitbucketClient", return_value=client or _Client()),
        mock.patch.object(tool.PushClassifier, "for_scrape",
                          return_value=classifier or _classifier()),
        mock.patch.dict(os.environ, {"MEGASPEED_TENANT": ""}),
    ]
    if write is not None:
        patches.append(mock.patch.object(tool, "write_bundle", side_effect=write))
    out_buffer, err_buffer = io.StringIO(), io.StringIO()
    for patch in patches:
        patch.start()
    try:
        with contextlib.redirect_stdout(out_buffer), contextlib.redirect_stderr(err_buffer):
            with mock.patch.object(sys, "argv", argv):
                code = tool.main()
    finally:
        for patch in reversed(patches):
            patch.stop()
    return code, out_buffer.getvalue(), err_buffer.getvalue()


def test_it_refuses_an_existing_out_before_any_work(tmp_path):
    out = tmp_path / "out.tgz"
    out.write_bytes(b"keep me")
    proc = subprocess.run(
        [sys.executable, "tools/fix_push_class.py", "--bundle", "missing.tgz",
         "--out", str(out)],
        cwd=REPO, capture_output=True, text=True,
    )
    assert proc.returncode == 2
    assert "refusing to overwrite" in proc.stderr
    assert out.read_bytes() == b"keep me"


def test_an_in_place_out_is_refused(tmp_path):
    bundle = _bundle(tmp_path / "in.tgz")
    before = bundle.read_bytes()
    proc = subprocess.run(
        [sys.executable, "tools/fix_push_class.py", "--bundle", str(bundle),
         "--out", str(bundle)],
        cwd=REPO, capture_output=True, text=True,
    )
    assert proc.returncode == 2
    assert "read-only" in proc.stderr
    assert bundle.read_bytes() == before


def test_help_lists_the_contract():
    proc = subprocess.run(
        [sys.executable, "tools/fix_push_class.py", "--help"],
        cwd=REPO, capture_output=True, text=True,
    )
    assert proc.returncode == 0
    assert "--bundle" in proc.stdout and "--out" in proc.stdout


def test_a_bundle_that_gains_nothing_is_not_written(tmp_path):
    """A byte-identical output looks exactly like a successful correction."""
    tool = _tool_module()
    out = tmp_path / "out.tgz"
    bundle_file = _bundle(tmp_path / "in.tgz")
    classifier = mock.Mock()
    classifier.report.return_value = {"reasons": {"repo_unavailable": 191}}

    code, stdout, stderr = _run(
        tool, tmp_path, bundle_file, out, classifier=classifier,
    )

    assert code == 3
    assert not out.exists(), "an empty delta must leave no artifact behind"
    assert "labels_applied=0" in stdout
    assert "sizes_measured=0" in stdout
    assert "repo_unavailable=191" in stderr


def test_a_correction_reports_its_delta_and_verifies_the_written_rows(tmp_path):
    tool = _tool_module()
    out = tmp_path / "out.tgz"

    code, stdout, stderr = _run(tool, tmp_path, _bundle(tmp_path / "in.tgz"), out)

    assert code == 0, stderr
    assert "labels_applied=2" in stdout, stdout  # the event + its PRREV object
    assert "sizes_measured=1" in stdout
    assert "verified" in stdout

    from ingest.bundle import read_bundle

    written = read_bundle(out)
    event = next(e for e in written.events if e["activity"] == "pr_pushed")
    assert event["attributes"]["push_class"] == "content"
    revision = next(o for o in written.objects if o["object_type"] == "PRREV")
    assert revision["attributes"]["push_class"] == "content"
    pr = next(o for o in written.objects if o["object_type"] == "PR")
    assert pr["attributes"]["lines_added"] == 2
    assert pr["attributes"]["lines_removed"] == 1


def test_re_running_on_a_corrected_bundle_is_a_no_op_not_a_success(tmp_path):
    """Every row already correct -> delta 0 -> no second artifact."""
    tool = _tool_module()
    out = tmp_path / "out.tgz"
    assert _run(tool, tmp_path, _bundle(tmp_path / "in.tgz"), out)[0] == 0
    second = tmp_path / "out2.tgz"

    code, stdout, stderr = _run(tool, tmp_path, out, second)

    assert code == 3
    assert not second.exists()
    assert "labels_applied=0" in stdout
    assert "nothing was corrected" in stderr


def test_a_partial_failure_writes_the_artifact_and_exits_non_zero(tmp_path):
    tool = _tool_module()
    out = tmp_path / "out.tgz"
    bundle = _bundle(tmp_path / "in.tgz", pr_count=2)

    code, stdout, stderr = _run(
        tool, tmp_path, bundle, out, client=_Client(fail_pr=2),
    )

    assert code == 1
    assert out.exists(), "a partial artifact must be written for inspection"
    assert "labels_applied=2" in stdout
    assert "failures (the artifact was written but is incomplete)" in stderr
    assert "DEMO/demo#2" in stderr


def test_an_artifact_that_lost_a_changed_row_is_removed(tmp_path):
    """'We wrote it' and 'it contains what we measured' are two claims."""
    tool = _tool_module()
    out = tmp_path / "out.tgz"
    bundle = _bundle(tmp_path / "in.tgz")

    def writes_nothing(path, **_):
        from ingest.bundle import write_bundle

        # A readable bundle that nevertheless does not carry the changed row.
        return write_bundle(
            path, manifest=MANIFEST, events=[], objects=[],
        )

    code, stdout, stderr = _run(tool, tmp_path, bundle, out, write=writes_nothing)

    assert code == 4
    assert not out.exists(), "an artifact missing its changed rows must not survive"
    assert "does not contain" in stderr
    assert "push_class" in stderr


def test_the_json_payload_carries_provenance_delta_and_verification(tmp_path):
    tool = _tool_module()
    out = tmp_path / "out.tgz"

    code, stdout, stderr = _run(
        tool, tmp_path, _bundle(tmp_path / "in.tgz"), out, extra=["--json"],
    )

    assert code == 0, stderr
    payload = json.loads(stdout)
    assert payload["status"] == "ok"
    assert payload["delta"] == {
        "labels_applied": 2, "sizes_measured": 1, "sizes_changed": 1,
    }
    assert payload["verified"] is True
    assert payload["meta"]["tenant"] == "demo"
    assert payload["meta"]["state_dir"] == str((tmp_path / "state").resolve())
    assert payload["meta"]["db"] == str((tmp_path / "demo.duckdb").resolve())


def test_the_input_bundle_is_never_modified(tmp_path):
    tool = _tool_module()
    bundle = _bundle(tmp_path / "in.tgz")
    before = bundle.read_bytes()
    out = tmp_path / "out.tgz"

    assert _run(tool, tmp_path, bundle, out)[0] == 0
    assert bundle.read_bytes() == before
