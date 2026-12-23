import hashlib
import json
import subprocess
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import job_radar_db as db
import job_radar_drive as drive
import job_radar_review as review
import job_radar as jr


ROOT_ID = "root-folder-id-123456"
FOLDER_MIME = "application/vnd.google-apps.folder"


def _report(directory):
    database = directory / "source.sqlite3"
    db.initialize(database)
    summary = review.build_report(database)
    (directory / "review.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (directory / "review.md").write_text(review.render_markdown(summary), encoding="utf-8")
    return directory


def _write_pair(directory, summary):
    (directory / "review.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (directory / "review.md").write_text(review.render_markdown(summary), encoding="utf-8")


class FakeDrive:
    def __init__(self):
        self.owner_email = "owner@example.invalid"
        self.permission_rows = [{"id": "owner", "type": "user", "emailAddress": self.owner_email, "role": "owner"}]
        self.items = {ROOT_ID: {"id": ROOT_ID, "name": "Job Radar", "mimeType": FOLDER_MIME,
                                "parents": [], "trashed": False, "shared": False,
                                "owners": [{"emailAddress": self.owner_email, "me": True}]}}
        self.permissions = {}
        self.permission_pages = {}
        self.calls = []
        self.fail_kind = None
        self.change_file_permissions = False

    def __call__(self, operation, params=None, *, body=None, upload_path=None, executable=None):
        op = tuple(operation)
        self.calls.append((op, params, body, upload_path))
        if op == ("drive", "files", "get"):
            return dict(self.items[params["fileId"]])
        if op == ("drive", "permissions", "list"):
            pages = self.permission_pages.get(params["fileId"])
            if pages is not None:
                return pages.get(params.get("pageToken"), {"permissions": []})
            return {"permissions": self.permissions.get(params["fileId"], self.permission_rows)}
        if op == ("drive", "files", "list"):
            parent = params["q"].split("'", 2)[1]
            return {"files": [dict(item) for item in self.items.values() if parent in item.get("parents", []) and not item.get("trashed")]}
        if op == ("drive", "files", "create"):
            name = body["name"]
            if upload_path is not None and self.fail_kind == Path(upload_path).name:
                raise drive.DriveUploadError("synthetic upload interruption")
            file_id = f"id-{len(self.items)}-{name}"
            item = {"id": file_id, "name": name, "mimeType": body["mimeType"], "parents": body["parents"],
                    "trashed": False, "shared": False, "driveId": None,
                    "owners": [{"emailAddress": self.owner_email, "me": True}]}
            if upload_path is not None:
                data = Path(upload_path).read_bytes()
                item.update(appProperties=body["appProperties"], md5Checksum=hashlib.md5(data, usedforsecurity=False).hexdigest(), size=str(len(data)))
            self.items[file_id] = item
            if upload_path is not None and self.change_file_permissions:
                self.permissions[file_id] = [
                    {"id": "owner", "type": "user", "emailAddress": self.owner_email, "role": "owner"},
                    {"id": "outside", "type": "user", "emailAddress": "outside@example.invalid", "role": "writer"},
                ]
            return dict(item)
        raise AssertionError(f"unexpected mocked operation: {op}")


def test_drive_plan_validates_pair_offline_and_has_zero_calls(tmp_path):
    report_dir = _report(tmp_path / "reports")
    plan = drive.plan_upload(report_dir, root_folder_id=ROOT_ID)
    assert plan["network_requests"] == 0
    assert plan["maximum_explicit_gws_invocations"] == 20
    assert plan["planned_files"] == ["review.md", "review.json"]


@pytest.mark.parametrize("kind", ["missing", "inconsistent", "oversized", "symlink", "unsupported"])
def test_report_pair_validation_rejects_unsafe_or_inconsistent_inputs(tmp_path, kind):
    report_dir = _report(tmp_path / "reports")
    if kind == "missing": (report_dir / "review.md").unlink()
    elif kind == "inconsistent": (report_dir / "review.md").write_text("not matching JSON", encoding="utf-8")
    elif kind == "oversized": (report_dir / "review.md").write_bytes(b"x" * (drive.MAX_FILE_BYTES + 1))
    elif kind == "symlink":
        (report_dir / "review.md").unlink()
        (report_dir / "review.md").symlink_to(tmp_path / "elsewhere")
    else:
        data = json.loads((report_dir / "review.json").read_text())
        data["report_format_version"] = 999
        _write_pair(report_dir, data)
    with pytest.raises(drive.DriveUploadError): drive.validate_report_pair(report_dir)


def test_report_pair_rejects_unrecognized_private_json_fields(tmp_path):
    report_dir = _report(tmp_path / "reports")
    data = json.loads((report_dir / "review.json").read_text())
    data["application_notes"] = ["private note"]
    _write_pair(report_dir, data)
    with pytest.raises(drive.DriveUploadError, match="sanitized report schema"):
        drive.validate_report_pair(report_dir)


def test_report_pair_rejects_symlink_directory_and_parent_traversal(tmp_path):
    report_dir = _report(tmp_path / "reports")
    link = tmp_path / "alias"
    link.symlink_to(report_dir, target_is_directory=True)
    with pytest.raises(drive.DriveUploadError, match="symlink"):
        drive.validate_report_pair(link)
    with pytest.raises(drive.DriveUploadError, match="traversal"):
        drive.validate_report_pair(report_dir / ".." / "reports")


def test_drive_call_enforces_allowlist_and_uses_shell_false_bounded_runner():
    seen = {}
    class Result:
        returncode, stdout, stderr = 0, b'{"files":[]}', b""
    def runner(command, **kwargs):
        seen.update(command=command, kwargs=kwargs)
        return Result()
    assert drive.drive_call("drive files list", {"pageSize": 5}, executable="/usr/bin/gws", runner=runner) == {"files": []}
    assert seen["command"][:3] == ["/usr/bin/gws", "drive", "files"]
    assert seen["kwargs"]["shell"] is False and seen["kwargs"]["timeout"] == drive.TIMEOUT
    with pytest.raises(drive.DriveUploadError, match="allowlist"):
        drive.drive_call("drive files delete", {}, executable="/usr/bin/gws", runner=runner)
    for operation in ("drive permissions create", "drive permissions update", "drive permissions delete", "drive files update"):
        with pytest.raises(drive.DriveUploadError, match="allowlist"):
            drive.drive_call(operation, {}, executable="/usr/bin/gws", runner=runner)
    upload_path = Path("/tmp/synthetic-report.md")
    drive.drive_call("drive files create", {"fields": "id"}, body={"name": "review.md"}, upload_path=upload_path,
                     executable="/usr/bin/gws", runner=runner)
    assert "--json" in seen["command"] and "--upload" in seen["command"] and str(upload_path) in seen["command"]
    assert seen["kwargs"]["shell"] is False


def test_drive_call_timeout_and_malformed_json_stop_without_retry():
    def timeout_runner(*args, **kwargs): raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])
    with pytest.raises(drive.DriveUploadError, match="timed out"):
        drive.drive_call("drive files list", {}, executable="gws", runner=timeout_runner)
    class BadResult: returncode, stdout, stderr = 0, b"not-json", b""
    calls = []
    with pytest.raises(drive.DriveUploadError, match="invalid JSON"):
        drive.drive_call("drive files list", {}, executable="gws", runner=lambda *a, **k: calls.append(1) or BadResult())
    assert len(calls) == 1


@pytest.mark.parametrize("stderr,expected", [(b"invalid_grant", "authentication failed"), (b"quota 429", "quota"), (b"storage quota exceeded", "storage limit")])
def test_drive_call_stops_on_auth_quota_and_storage_errors(stderr, expected):
    class Result: returncode, stdout = 1, b"{}"
    Result.stderr = stderr
    with pytest.raises(drive.DriveUploadError, match=expected):
        drive.drive_call("drive files list", {}, executable="gws", runner=lambda *a, **k: Result())


def test_drive_diagnostics_do_not_echo_private_permission_addresses():
    class Result: returncode, stdout, stderr = 1, b"{}", b"403 permission denied for private@example.invalid"
    with pytest.raises(drive.DriveUploadError) as exc:
        drive.drive_call("drive permissions list", {"fileId": ROOT_ID}, executable="gws", runner=lambda *a, **k: Result())
    assert "private@example.invalid" not in str(exc.value)


def test_initial_upload_and_identical_repeat_are_idempotent(tmp_path):
    report_dir = _report(tmp_path / "reports")
    fake = FakeDrive()
    first = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts")
    assert first["status"] == "complete" and first["complete_pair_available"]
    assert {x["status"] for x in first["files"].values()} == {"created"}
    first_ids = {name: value["id"] for name, value in first["files"].items()}
    repeat = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts")
    assert repeat["status"] == "complete"
    assert {x["status"] for x in repeat["files"].values()} == {"skipped"}
    assert {name: value["id"] for name, value in repeat["files"].items()} == first_ids
    assert first["explicit_gws_invocations"] <= 20 and repeat["explicit_gws_invocations"] <= 20


def test_changed_same_day_report_creates_revision_and_preserves_first_pair(tmp_path):
    report_dir = _report(tmp_path / "reports")
    fake = FakeDrive()
    first = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts")
    summary = json.loads((report_dir / "review.json").read_text())
    summary["as_of"] = (datetime.fromisoformat(summary["as_of"]) + timedelta(minutes=1)).isoformat()
    _write_pair(report_dir, summary)
    changed = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts")
    assert changed["status"] == "complete"
    names = {x["name"] for x in fake.items.values()}
    assert {"review.md", "review.json"}.issubset(names)
    assert any(name.startswith("review-r") and name.endswith(".md") for name in names)
    assert any(name.startswith("review-r") and name.endswith(".json") for name in names)
    assert set(first["files"]) == set(changed["files"])


def test_interrupted_pair_resumes_without_duplicate_or_incomplete_receipt(tmp_path):
    report_dir = _report(tmp_path / "reports")
    fake = FakeDrive(); fake.fail_kind = "review.json"
    original_md = (report_dir / "review.md").read_bytes()
    original_json = (report_dir / "review.json").read_bytes()
    first = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts")
    assert first["status"] == "failed" and not first["complete_pair_available"]
    assert first["files"]["review.md"]["status"] == "created"
    assert first["files"]["review.json"]["status"] == "failed"
    changed = json.loads(original_json)
    changed["as_of"] = (datetime.fromisoformat(changed["as_of"]) + timedelta(minutes=1)).isoformat()
    _write_pair(report_dir, changed)
    conflict = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts")
    assert conflict["status"] == "failed" and "incomplete remote report pair" in conflict["error_summary"]
    (report_dir / "review.md").write_bytes(original_md)
    (report_dir / "review.json").write_bytes(original_json)
    fake.fail_kind = None
    resumed = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts")
    assert resumed["status"] == "complete"
    assert resumed["files"]["review.md"]["status"] == "reused"
    assert resumed["files"]["review.json"]["status"] == "created"
    assert len([x for x in fake.items.values() if x.get("name") == "review.md"]) == 1


def test_remote_checksum_conflict_and_shared_destination_stop_without_changes(tmp_path):
    report_dir = _report(tmp_path / "reports")
    fake = FakeDrive()
    first = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts")
    remote = fake.items[first["files"]["review.md"]["id"]]
    remote["md5Checksum"] = "conflict"
    conflict = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts")
    assert conflict["status"] == "failed" and "checksum conflicts" in conflict["error_summary"]
    other = FakeDrive(); other.permissions[ROOT_ID] = [{"id": "anyone", "type": "anyone", "role": "reader"}]
    blocked = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=other, receipt_dir=tmp_path / "blocked-receipts")
    assert blocked["status"] == "failed" and "individual account" in blocked["error_summary"]


TRUSTED = ("owner@example.invalid", "delegate@example.invalid")
PERMITTED = ("owner", "writer")


def _trusted_fake(*, inherited=False):
    fake = FakeDrive()
    fake.items[ROOT_ID]["shared"] = True
    owner = {"id": "owner", "type": "user", "emailAddress": "owner@example.invalid", "role": "owner"}
    delegate = {"id": "delegate", "type": "user", "emailAddress": "delegate@example.invalid", "role": "writer"}
    fake.permissions[ROOT_ID] = [owner, delegate]
    if inherited:
        # Google documents inheritedFrom as shared-drive-only. Ordinary My Drive
        # inheritance can be indicated without that field.
        delegate = {**delegate, "permissionDetails": [{"inherited": True, "permissionType": "file", "role": "writer"}]}
    fake.permission_rows = [owner, delegate]
    return fake


def _existing_destination(fake, report_date):
    parent = ROOT_ID
    for index, name in enumerate(("Daily Reports", report_date[:4], report_date[5:7], report_date)):
        folder_id = f"existing-folder-{index}"
        fake.items[folder_id] = {"id": folder_id, "name": name, "mimeType": FOLDER_MIME, "parents": [parent],
                                 "trashed": False, "shared": False,
                                 "owners": [{"emailAddress": fake.owner_email, "me": True}]}
        parent = folder_id


def test_explicitly_trusted_owner_and_editor_allow_shared_mydrive_and_inherited_access(tmp_path):
    report_dir = _report(tmp_path / "reports")
    fake = _trusted_fake(inherited=True)
    receipt = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts",
                                  trusted_accounts=TRUSTED, permitted_roles=PERMITTED)
    assert receipt["status"] == "complete"
    assert receipt["complete_pair_available"]
    assert receipt["explicit_gws_invocations"] == 20
    assert any(call[0] == ("drive", "permissions", "list") and "emailAddress" in call[1]["fields"] for call in fake.calls)
    permission_checked_ids = {call[1]["fileId"] for call in fake.calls if call[0] == ("drive", "permissions", "list")}
    assert set(fake.items).issubset(permission_checked_ids)


def test_sanitized_live_mixed_role_response_completes_full_upload_workflow(tmp_path):
    report_dir = _report(tmp_path / "reports")
    fixture_path = Path(__file__).parent / "fixtures" / "drive" / "mydrive-mixed-role-permissions.json"
    fake = FakeDrive()
    fake.items[ROOT_ID]["shared"] = True
    fake.permission_rows = json.loads(fixture_path.read_text(encoding="utf-8"))["permissions"]
    receipt = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts",
                                  trusted_accounts=TRUSTED, permitted_roles=PERMITTED)
    assert receipt["status"] == "complete" and receipt["complete_pair_available"]
    checked_ids = {call[1]["fileId"] for call in fake.calls if call[0] == ("drive", "permissions", "list")}
    assert set(fake.items).issubset(checked_ids)
    assert receipt["explicit_gws_invocations"] == 20


@pytest.mark.parametrize("mutation,expected", [
    ("unauthorized-detail-role", "permission detail has an unsupported or unapproved role"),
    ("unknown-account", "outside the trusted allowlist"),
])
def test_mixed_role_response_still_rejects_unapproved_details_and_accounts(tmp_path, mutation, expected):
    report_dir = _report(tmp_path / "reports")
    fixture_path = Path(__file__).parent / "fixtures" / "drive" / "mydrive-mixed-role-permissions.json"
    rows = json.loads(fixture_path.read_text(encoding="utf-8"))["permissions"]
    if mutation == "unauthorized-detail-role":
        rows[0]["permissionDetails"][0]["role"] = "commenter"
    else:
        rows[1]["emailAddress"] = "unknown@example.invalid"
    fake = FakeDrive()
    fake.items[ROOT_ID]["shared"] = True
    fake.permission_rows = deepcopy(rows)
    receipt = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts",
                                  trusted_accounts=TRUSTED, permitted_roles=PERMITTED)
    assert receipt["status"] == "failed" and expected in receipt["error_summary"]
    assert not receipt["complete_pair_available"]


def test_owner_only_mydrive_without_inheritance_metadata_remains_valid(tmp_path):
    report_dir = _report(tmp_path / "reports")
    fake = FakeDrive()
    receipt = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts")
    assert receipt["status"] == "complete" and receipt["complete_pair_available"]


@pytest.mark.parametrize("bad_permission,expected", [
    ({"id": "outside", "type": "user", "emailAddress": "unknown@example.invalid", "role": "writer",
      "permissionDetails": [{"inherited": True, "permissionType": "file", "role": "writer"}]}, "outside the trusted allowlist"),
    ({"id": "delegate", "type": "user", "emailAddress": "delegate@example.invalid", "role": "reader",
      "permissionDetails": [{"inherited": True, "permissionType": "file", "role": "reader"}]}, "unapproved role"),
])
def test_inherited_mydrive_without_source_still_rejects_unauthorized_effective_permission(tmp_path, bad_permission, expected):
    report_dir = _report(tmp_path / "reports")
    fake = _trusted_fake()
    fake.permission_rows = [fake.permission_rows[0], bad_permission]
    receipt = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts",
                                  trusted_accounts=TRUSTED, permitted_roles=PERMITTED)
    assert receipt["status"] == "failed" and expected in receipt["error_summary"]
    assert not receipt["complete_pair_available"]


@pytest.mark.parametrize("detail", [
    "not-an-object",
    {"inherited": "true", "role": "writer"},
    {"permissionType": "file", "role": "writer"},
    {"inherited": True, "role": "writer"},
    {"inherited": True, "inheritedFrom": "", "role": "writer"},
    {"inherited": False, "inheritedFrom": "some-parent", "role": "writer"},
    {"inherited": True, "inheritedFrom": "some-shared-drive-parent", "role": "writer"},
    {"inherited": True, "permissionType": "file", "role": "reader"},
])
def test_malformed_or_contradictory_inheritance_metadata_remains_rejected(tmp_path, detail):
    report_dir = _report(tmp_path / "reports")
    fake = _trusted_fake()
    delegate = {**fake.permission_rows[1], "permissionDetails": [detail]}
    fake.permission_rows = [fake.permission_rows[0], delegate]
    receipt = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts",
                                  trusted_accounts=TRUSTED, permitted_roles=PERMITTED)
    assert receipt["status"] == "failed" and not receipt["complete_pair_available"]


@pytest.mark.parametrize("permissions,trusted,roles,expected", [
    ([{"id": "owner", "type": "user", "emailAddress": "owner@example.invalid", "role": "owner"},
      {"id": "delegate", "type": "user", "emailAddress": "delegate@example.invalid", "role": "writer"}], TRUSTED, ("owner",), "unapproved role"),
    ([{"id": "owner", "type": "user", "emailAddress": "owner@example.invalid", "role": "owner"},
      {"id": "outside", "type": "user", "emailAddress": "unknown@example.invalid", "role": "writer"}], TRUSTED, PERMITTED, "outside the trusted allowlist"),
    ([{"id": "owner", "type": "user", "emailAddress": "owner@example.invalid", "role": "owner"},
      {"id": "outside", "type": "user", "emailAddress": "unknown@example.invalid", "role": "reader"}], TRUSTED, ("owner", "reader"), "outside the trusted allowlist"),
    ([{"id": "owner", "type": "user", "emailAddress": "owner@example.invalid", "role": "owner"},
      {"id": "reader", "type": "user", "emailAddress": "delegate@example.invalid", "role": "reader"}], TRUSTED, PERMITTED, "unapproved role"),
    ([{"id": "owner", "type": "user", "emailAddress": "owner@example.invalid", "role": "owner"},
      {"id": "missing", "type": "user", "role": "writer"}], TRUSTED, PERMITTED, "individual account"),
    ([{"id": "owner", "type": "user", "emailAddress": "owner@example.invalid", "role": "owner"},
      {"id": "domain", "type": "domain", "emailAddress": "example.invalid", "role": "writer"}], TRUSTED, PERMITTED, "individual account"),
    ([{"id": "owner", "type": "user", "emailAddress": "owner@example.invalid", "role": "owner"},
      {"id": "group", "type": "group", "emailAddress": "group@example.invalid", "role": "writer"}], TRUSTED, PERMITTED, "individual account"),
    ([{"id": "owner", "type": "user", "emailAddress": "owner@example.invalid", "role": "owner"},
      {"id": "anyone", "type": "anyone", "role": "reader"}], TRUSTED, PERMITTED, "individual account"),
])
def test_untrusted_accounts_and_unsupported_permission_roles_are_rejected(tmp_path, permissions, trusted, roles, expected):
    report_dir = _report(tmp_path / "reports")
    fake = FakeDrive(); fake.items[ROOT_ID]["shared"] = True; fake.permissions[ROOT_ID] = permissions
    receipt = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts",
                                  trusted_accounts=trusted, permitted_roles=roles)
    assert receipt["status"] == "failed" and expected in receipt["error_summary"]
    assert not receipt["complete_pair_available"]


def test_owner_only_default_rejects_shared_flag_and_permissions_without_explicit_allowlist(tmp_path):
    report_dir = _report(tmp_path / "reports")
    fake = FakeDrive(); fake.items[ROOT_ID]["shared"] = True
    receipt = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts")
    assert receipt["status"] == "failed" and "owner-only mode" in receipt["error_summary"]


def test_shared_drives_are_rejected_even_with_trusted_accounts(tmp_path):
    report_dir = _report(tmp_path / "reports")
    fake = _trusted_fake()
    fake.items[ROOT_ID]["driveId"] = "synthetic-shared-drive"
    receipt = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts",
                                  trusted_accounts=TRUSTED, permitted_roles=PERMITTED)
    assert receipt["status"] == "failed" and "outside private My Drive" in receipt["error_summary"]


def test_authenticated_owner_metadata_is_required_and_must_match_permission_owner(tmp_path):
    report_dir = _report(tmp_path / "reports")
    fake = FakeDrive(); fake.items[ROOT_ID]["owners"] = [{"emailAddress": "other@example.invalid", "me": False}]
    receipt = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts")
    assert receipt["status"] == "failed" and "authenticated GWS user" in receipt["error_summary"]


def test_permission_pages_are_all_checked_and_email_addresses_stay_private(tmp_path):
    report_dir = _report(tmp_path / "reports")
    fake = _trusted_fake()
    _existing_destination(fake, drive.validate_report_pair(report_dir)["date"])
    owner = fake.permissions[ROOT_ID][0]
    delegate = fake.permissions[ROOT_ID][1]
    fake.permission_pages[ROOT_ID] = {None: {"permissions": [owner], "nextPageToken": "second"}, "second": {"permissions": [delegate]}}
    receipt = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts",
                                  trusted_accounts=TRUSTED, permitted_roles=PERMITTED)
    assert receipt["status"] == "complete"
    root_permission_calls = [x for x in fake.calls if x[0] == ("drive", "permissions", "list") and x[1]["fileId"] == ROOT_ID]
    assert len(root_permission_calls) == 2 and root_permission_calls[1][1]["pageToken"] == "second"
    receipt_json = json.dumps(receipt)
    assert "owner@example.invalid" not in receipt_json and "delegate@example.invalid" not in receipt_json


def test_permission_change_during_upload_is_detected_before_pair_completion(tmp_path):
    report_dir = _report(tmp_path / "reports")
    fake = _trusted_fake(); fake.change_file_permissions = True
    receipt = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "receipts",
                                  trusted_accounts=TRUSTED, permitted_roles=PERMITTED)
    assert receipt["status"] == "failed" and not receipt["complete_pair_available"]
    assert "outside the trusted allowlist" in receipt["error_summary"] or "individual account" in receipt["error_summary"]
    assert "outside@example.invalid" not in receipt["error_summary"]
    assert all(email not in json.dumps(receipt) for email in ("owner@example.invalid", "outside@example.invalid"))


def test_request_budget_can_fail_closed_during_permission_verification(tmp_path):
    report_dir = _report(tmp_path / "reports")
    fake = FakeDrive()
    # Root get, root permissions, first child-list and folder creation consume four calls.
    receipt = drive.upload_review(report_dir, root_folder_id=ROOT_ID, max_requests=4, call=fake,
                                  receipt_dir=tmp_path / "receipts")
    assert receipt["status"] == "failed" and receipt["explicit_gws_invocations"] == 4
    assert "budget exhausted" in receipt["error_summary"]


def test_local_drive_config_accepts_generic_trusted_accounts_and_rejects_unsafe_roles(tmp_path):
    config = tmp_path / "drive.toml"
    config.write_text('[drive]\nenabled_by_default = false\nroot_folder_id = "fake-root-folder-123"\ntrusted_accounts = ["owner@example.invalid", "delegate@example.invalid"]\npermitted_roles = ["owner", "writer"]\n', encoding="utf-8")
    value = drive.load_drive_config(config)
    assert value["trusted_accounts"] == list(TRUSTED) and value["permitted_roles"] == list(PERMITTED)
    config.write_text('[drive]\nenabled_by_default = false\ntrusted_accounts = ["owner@example.invalid"]\npermitted_roles = ["owner", "organizer"]\n', encoding="utf-8")
    with pytest.raises(drive.DriveUploadError, match="unsupported role"):
        drive.load_drive_config(config)


def test_ambiguous_folders_and_budget_exhaustion_fail_safely(tmp_path):
    report_dir = _report(tmp_path / "reports")
    fake = FakeDrive()
    one = drive.upload_review(report_dir, root_folder_id=ROOT_ID, max_requests=1, call=fake, receipt_dir=tmp_path / "budget-receipts")
    assert one["status"] == "failed" and one["explicit_gws_invocations"] == 1
    ambiguous = FakeDrive()
    ambiguous.items["daily-duplicate"] = {"id": "daily-duplicate", "name": "Daily Reports", "mimeType": FOLDER_MIME,
                                             "parents": [ROOT_ID], "trashed": False, "shared": False}
    ambiguous.items["daily-duplicate-two"] = {"id": "daily-duplicate-two", "name": "Daily Reports", "mimeType": FOLDER_MIME,
                                                  "parents": [ROOT_ID], "trashed": False, "shared": False}
    # Give the root matching owner permissions so the ambiguity is reached.
    result = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=ambiguous, receipt_dir=tmp_path / "ambiguous-receipts")
    assert result["status"] == "failed" and "ambiguous" in result["error_summary"]


def test_receipt_is_local_sanitized_and_report_files_are_preserved_after_failure(tmp_path):
    report_dir = _report(tmp_path / "reports")
    before = {(report_dir / name).read_bytes() for name in ("review.md", "review.json")}
    fake = FakeDrive(); fake.fail_kind = "review.md"
    receipt = drive.upload_review(report_dir, root_folder_id=ROOT_ID, call=fake, receipt_dir=tmp_path / "ignored-output")
    after = {(report_dir / name).read_bytes() for name in ("review.md", "review.json")}
    saved = json.loads(next((tmp_path / "ignored-output").glob("drive-upload-*.json")).read_text())
    assert before == after and saved == receipt
    assert "credentials" not in json.dumps(receipt).casefold() and "token" not in json.dumps(receipt).casefold()


def test_cli_drive_plan_is_offline_and_upload_requires_live_and_rejects_other_sources(tmp_path, monkeypatch, capsys):
    report_dir = _report(tmp_path / "reports")
    assert jr.main(["--plan-drive-upload", "--report-dir", str(report_dir)]) == 0
    assert '"network_requests": 0' in capsys.readouterr().out
    called = []
    monkeypatch.setattr(drive, "upload_review", lambda *a, **k: called.append((a, k)) or {"status": "complete", "complete_pair_available": True})
    with pytest.raises(SystemExit) as exc:
        jr.main(["--upload-review", "--report-dir", str(report_dir)])
    assert exc.value.code == 2 and not called
    with pytest.raises(SystemExit) as exc:
        jr.main(["--upload-review", "--report-dir", str(report_dir), "--live", "--gmail-only"])
    assert exc.value.code == 2 and not called
    assert jr.main(["--upload-review", "--report-dir", str(report_dir), "--live"]) == 0
    assert len(called) == 1

