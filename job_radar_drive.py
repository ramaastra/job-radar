"""Explicit, bounded uploads of sanitized daily review report pairs via GWS."""
from __future__ import annotations

import hashlib
import copy
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import tomllib
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import job_radar_review as review

DEFAULT_CONFIG = Path(__file__).resolve().parent / "config" / "drive.toml"
LOCAL_CONFIG = Path(__file__).resolve().parent / "config" / "drive.local.toml"
MAX_REQUESTS = 20
MAX_FILE_BYTES = 2 * 1024 * 1024
TIMEOUT = 60
MAX_OUTPUT = 4 * 1024 * 1024
RECEIPT_DIR = Path(__file__).resolve().parent / "output" / "drive-upload-receipts"
FIELDS = "files(id,name,mimeType,parents,trashed,shared,driveId,owners(emailAddress,me,permissionId),appProperties,md5Checksum,size),nextPageToken"
ITEM_FIELDS = "id,name,mimeType,parents,trashed,shared,driveId,owners(emailAddress,me,permissionId),appProperties,md5Checksum,size"
ALLOWED = {
    ("drive", "files", "get"),
    ("drive", "files", "list"),
    ("drive", "files", "create"),
    ("drive", "permissions", "list"),
}
TOP_KEYS = {"report_format_version", "as_of", "timezone", "window_days", "baseline_classification_counts",
            "eligible_actionable_records", "shown_records", "omitted_actionable_records", "filtered_records",
            "omitted_by_category", "entries", "omitted_entries", "other_verification_records_not_actionable",
            "unknown_relevance_records_not_actionable", "backlog_summary", "backlog_entries", "follow_up_counts",
            "follow_ups", "preparing_applications", "latest_discovery_run", "url_export_counts", "recent_overview"}
ENTRY_KEYS = {"vacancy_id", "category", "title", "employer", "location", "location_evidence", "source", "url",
              "review_status", "application_status", "last_observation_mode", "last_change_type", "next_follow_up_at",
              "last_seen_at", "first_seen_at", "posting_date", "description_excerpt", "description_truncated",
              "required_technologies", "preferred_technologies", "qualification_requirements_status", "experience_requirement",
              "seniority", "employment_type", "work_arrangement", "geographic_eligibility", "salary", "classification_reasons",
              "verification_requirements", "relevance_score", "information_confidence", "manual_search_hint", "availability_note"}
OMITTED_KEYS = {"vacancy_id", "category", "title", "employer", "location", "source", "url", "manual_search_hint"}
OVERVIEW_KEYS = {"vacancy_id", "category", "title", "employer", "location", "url", "manual_search_hint"}
FOLLOWUP_KEYS = {"application_id", "vacancy_id", "status", "next_follow_up_at", "bucket", "title", "employer"}
PREPARING_KEYS = {"application_id", "vacancy_id", "status", "title", "employer", "next_follow_up_at"}
LATEST_KEYS = {"run_id", "started_at", "completed_at", "mode", "status", "records_observed", "requests", "request_budgets", "collection_error_count", "source_statuses"}


class DriveUploadError(RuntimeError):
    """Sanitized local, GWS, or remote-state error."""


def load_drive_config(path=DEFAULT_CONFIG):
    try:
        with Path(path).open("rb") as stream:
            data = tomllib.load(stream).get("drive")
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise DriveUploadError(f"Cannot read Drive configuration ({type(exc).__name__})") from exc
    if Path(path).resolve() == DEFAULT_CONFIG.resolve() and LOCAL_CONFIG.exists():
        try:
            with LOCAL_CONFIG.open("rb") as stream:
                local = tomllib.load(stream).get("drive")
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise DriveUploadError(f"Cannot read local Drive configuration ({type(exc).__name__})") from exc
        if not isinstance(local, dict):
            raise DriveUploadError("Local Drive configuration must define a [drive] table")
        data = {**(data or {}), **local}
    if not isinstance(data, dict) or data.get("enabled_by_default") is not False:
        raise DriveUploadError("Drive configuration must keep uploads disabled by default")
    root = data.get("root_folder_id", "")
    if not isinstance(root, str) or (root and not re.fullmatch(r"[A-Za-z0-9_-]{10,200}", root)):
        raise DriveUploadError("Configured Drive root folder ID is invalid")
    budget = data.get("max_requests", MAX_REQUESTS)
    if type(budget) is not int or not 1 <= budget <= MAX_REQUESTS:
        raise DriveUploadError(f"Drive request budget must be between 1 and {MAX_REQUESTS}")
    trusted = data.get("trusted_accounts", [])
    roles = data.get("permitted_roles", ["owner"])
    if not isinstance(trusted, list) or any(not isinstance(x, str) or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", x) for x in trusted):
        raise DriveUploadError("Drive trusted_accounts must be a list of individual account email addresses")
    trusted = [x.casefold() for x in trusted]
    if len(set(trusted)) != len(trusted):
        raise DriveUploadError("Drive trusted_accounts may not contain duplicate accounts")
    if not isinstance(roles, list) or not roles or any(not isinstance(x, str) or x not in {"owner", "writer", "reader", "commenter"} for x in roles):
        raise DriveUploadError("Drive permitted_roles contains an unsupported role")
    roles = list(dict.fromkeys(roles))
    if "owner" not in roles or (not trusted and roles != ["owner"]):
        raise DriveUploadError("Owner-only mode requires only the owner role; trusted-account mode must allow the owner")
    if trusted and len(trusted) < 2:
        raise DriveUploadError("Trusted-account mode requires the owner and at least one additional trusted account")
    return {"enabled_by_default": False, "root_folder_id": root, "max_requests": budget,
            "trusted_accounts": trusted, "permitted_roles": roles}


def _check_path(path):
    raw = Path(path).expanduser()
    if ".." in raw.parts:
        raise DriveUploadError("Report directory path may not contain parent traversal")
    absolute = Path(os.path.abspath(raw))
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current = current / part
        try:
            info = current.lstat()
        except OSError as exc:
            raise DriveUploadError("Report directory or required report file is unavailable") from exc
        if stat.S_ISLNK(info.st_mode):
            raise DriveUploadError("Report directory and files may not be symlinks")
    if not absolute.is_dir():
        raise DriveUploadError("Report directory must be a regular directory")
    paths = {name: absolute / name for name in ("review.md", "review.json")}
    contents = {}
    for name, file_path in paths.items():
        try:
            info = file_path.lstat()
        except OSError as exc:
            raise DriveUploadError(f"Required report file is missing: {name}") from exc
        if not stat.S_ISREG(info.st_mode):
            raise DriveUploadError(f"Report file must be regular and non-symlink: {name}")
        if info.st_size > MAX_FILE_BYTES:
            raise DriveUploadError(f"Report file exceeds the 2 MiB limit: {name}")
        try:
            contents[name] = file_path.read_bytes()
        except OSError as exc:
            raise DriveUploadError(f"Cannot read report file: {name}") from exc
        if len(contents[name]) > MAX_FILE_BYTES:
            raise DriveUploadError(f"Report file exceeds the 2 MiB limit: {name}")
    return absolute, paths, contents


def validate_report_pair(report_dir):
    directory, paths, contents = _check_path(report_dir)
    try:
        model = json.loads(contents["review.json"].decode("utf-8"))
        markdown = contents["review.md"].decode("utf-8")
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DriveUploadError("Review report pair is not valid UTF-8 JSON/Markdown") from exc
    if not isinstance(model, dict) or model.get("report_format_version") != 2:
        raise DriveUploadError("Unsupported daily review JSON format")
    if set(model) != TOP_KEYS:
        raise DriveUploadError("Review JSON does not match the supported sanitized report schema")
    for key, allowed in (("entries", ENTRY_KEYS), ("backlog_entries", ENTRY_KEYS), ("omitted_entries", OMITTED_KEYS), ("recent_overview", OVERVIEW_KEYS), ("follow_ups", FOLLOWUP_KEYS), ("preparing_applications", PREPARING_KEYS)):
        rows = model.get(key)
        if not isinstance(rows, list) or any(not isinstance(row, dict) or set(row) != allowed for row in rows):
            raise DriveUploadError(f"Review JSON has invalid {key} structure")
    latest = model.get("latest_discovery_run")
    if latest is not None and (not isinstance(latest, dict) or set(latest) != LATEST_KEYS):
        raise DriveUploadError("Review JSON has invalid discovery provenance structure")
    try:
        sanitized = copy.deepcopy(model)
        review._sanitize_summary(sanitized)
        rendered = review.render_markdown(model)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise DriveUploadError("Review JSON has malformed or unsupported nested fields") from exc
    if sanitized != model:
        raise DriveUploadError("Review JSON contains fields that are not in the sanitized export form")
    as_of, timezone_name = model.get("as_of"), model.get("timezone")
    if not isinstance(as_of, str) or not isinstance(timezone_name, str):
        raise DriveUploadError("Review report is missing date or timezone provenance")
    try:
        instant = datetime.fromisoformat(as_of)
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError
        local_zone = ZoneInfo(timezone_name)
    except (ValueError, TypeError, ZoneInfoNotFoundError) as exc:
        raise DriveUploadError("Review report date or timezone is invalid") from exc
    if rendered != markdown:
        raise DriveUploadError("review.md and review.json are inconsistent or were edited separately")
    report_date = instant.astimezone(local_zone).date().isoformat()
    hashes = {name: hashlib.sha256(contents[name]).hexdigest() for name in paths}
    pair_hash = hashlib.sha256((report_date + "\0" + hashes["review.md"] + "\0" + hashes["review.json"]).encode()).hexdigest()
    md5 = {name: hashlib.md5(contents[name], usedforsecurity=False).hexdigest() for name in paths}
    return {"directory": directory, "paths": paths, "contents": contents, "model": model, "date": report_date,
            "timezone": timezone_name, "sha256": hashes, "md5": md5, "pair_sha256": pair_hash}


def drive_call(operation, params=None, *, body=None, upload_path=None, executable=None,
               timeout=TIMEOUT, output_limit=MAX_OUTPUT, runner=subprocess.run):
    op = tuple(operation.split()) if isinstance(operation, str) else tuple(operation)
    if op not in ALLOWED:
        raise DriveUploadError("GWS operation blocked by the Drive upload allowlist")
    exe = executable or os.environ.get("GWS_EXECUTABLE") or shutil.which("gws")
    if not exe:
        raise DriveUploadError("GWS executable unavailable; configure PATH or GWS_EXECUTABLE")
    command = [exe, *op]
    if params is not None:
        command.extend(("--params", json.dumps(params, separators=(",", ":"))))
    if body is not None:
        command.extend(("--json", json.dumps(body, separators=(",", ":"))))
    if upload_path is not None:
        command.extend(("--upload", str(upload_path)))
    try:
        result = runner(command, shell=False, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise DriveUploadError("GWS Drive command timed out; no automatic retry was made") from exc
    except OSError as exc:
        raise DriveUploadError(f"GWS executable could not start ({type(exc).__name__})") from exc
    stdout = result.stdout or b""
    stderr = result.stderr or b""
    if isinstance(stdout, str): stdout = stdout.encode()
    if isinstance(stderr, str): stderr_bytes = stderr.encode(errors="replace")
    else: stderr_bytes = stderr
    if len(stdout) > output_limit or len(stderr_bytes) > output_limit:
        raise DriveUploadError("GWS output exceeded the configured size limit")
    diagnostic = stderr_bytes.decode("utf-8", "replace").casefold()
    if result.returncode:
        if any(word in diagnostic for word in ("keyring", "key ring", "locked")):
            message = "GWS credential keyring is locked"
        elif any(word in diagnostic for word in ("unauthorized", "authentication", "invalid_grant", "login required")):
            message = "GWS authentication failed; interactive authentication was not started"
        elif any(word in diagnostic for word in ("storage", "insufficient space", "storage quota")):
            message = "Drive storage limit encountered; upload stopped without retry"
        elif any(word in diagnostic for word in ("quota", "rate limit", "429", "billing")):
            message = "Drive quota or billing limit encountered; upload stopped without retry"
        elif any(word in diagnostic for word in ("permission", "forbidden", "403")):
            message = "Drive permission denied; upload stopped without retry"
        else:
            message = f"GWS Drive command exited with status {result.returncode}"
        raise DriveUploadError(message)
    try:
        response = json.loads(stdout)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise DriveUploadError("GWS Drive command returned invalid JSON") from exc
    if not isinstance(response, dict) or "error" in response:
        raise DriveUploadError("GWS Drive command returned an unsuccessful or malformed response")
    return response


class _Budget:
    def __init__(self, limit, executable, call):
        if type(limit) is not int or not 1 <= limit <= MAX_REQUESTS:
            raise DriveUploadError(f"Drive request budget must be between 1 and {MAX_REQUESTS}")
        self.limit, self.count, self.executable, self.call_fn = limit, 0, executable, call

    def call(self, operation, params=None, *, body=None, upload_path=None):
        if self.count >= self.limit:
            raise DriveUploadError("Drive explicit GWS invocation budget exhausted; no retry was made")
        self.count += 1
        return self.call_fn(operation, params, body=body, upload_path=upload_path, executable=self.executable)


def _metadata(item, *, name=None, parent=None, mime=None):
    if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
        raise DriveUploadError("Drive returned malformed file metadata")
    if type(item.get("shared")) is not bool:
        raise DriveUploadError("Drive sharing metadata is missing or unverifiable")
    if item.get("trashed") is True or item.get("driveId"):
        raise DriveUploadError("Drive destination is trashed or outside private My Drive")
    if name is not None and item.get("name") != name:
        raise DriveUploadError("Drive returned unexpected destination name")
    if parent is not None and parent not in (item.get("parents") or []):
        raise DriveUploadError("Drive returned a destination under an unexpected parent")
    if mime is not None and item.get("mimeType") != mime:
        raise DriveUploadError("Drive item has an unexpected MIME type")
    return item


def _authenticated_owner(item):
    owners = item.get("owners")
    if not isinstance(owners, list):
        raise DriveUploadError("Drive owner metadata is missing or unverifiable")
    current = [owner for owner in owners if isinstance(owner, dict) and owner.get("me") is True]
    if len(current) != 1 or len(owners) != 1:
        raise DriveUploadError("Drive item is not verifiably owned by the authenticated GWS user")
    email = current[0].get("emailAddress")
    if not isinstance(email, str) or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise DriveUploadError("Authenticated Drive owner identity is missing or unverifiable")
    return email.casefold()


def _permission_policy(trusted_accounts, permitted_roles):
    if not isinstance(trusted_accounts, (list, tuple)) or any(not isinstance(x, str) or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", x) for x in trusted_accounts):
        raise DriveUploadError("Drive trusted-account policy is invalid")
    trusted = tuple(x.strip().casefold() for x in trusted_accounts)
    if len(set(trusted)) != len(trusted):
        raise DriveUploadError("Drive trusted-account policy contains duplicates")
    if not isinstance(permitted_roles, (list, tuple)) or not permitted_roles or any(not isinstance(x, str) or x not in {"owner", "writer", "reader", "commenter"} for x in permitted_roles):
        raise DriveUploadError("Drive permitted-role policy is invalid")
    roles = tuple(dict.fromkeys(permitted_roles))
    if "owner" not in roles or (not trusted and roles != ("owner",)):
        raise DriveUploadError("Owner-only mode permits only owner; trusted mode must permit the authenticated owner")
    if trusted and len(trusted) < 2:
        raise DriveUploadError("Trusted-account mode requires the authenticated owner and at least one other account")
    return trusted, roles


def _permissions(budget, item, trusted_accounts, permitted_roles, expected_owner):
    file_id = item["id"]
    owner_email = _authenticated_owner(item)
    if owner_email != expected_owner:
        raise DriveUploadError("Drive item ownership changed during upload")
    if item["shared"] and not trusted_accounts:
        raise DriveUploadError("Shared Drive item is rejected in owner-only mode")
    token, tokens, permissions = None, set(), []
    while True:
        params = {"fileId": file_id, "pageSize": 100,
                  "fields": "permissions(id,type,role,emailAddress,deleted,permissionDetails(inherited,inheritedFrom,permissionType,role)),nextPageToken"}
        if token: params["pageToken"] = token
        response = budget.call(("drive", "permissions", "list"), params)
        batch = response.get("permissions")
        if not isinstance(batch, list):
            raise DriveUploadError("Drive permissions response was malformed")
        for permission in batch:
            if not isinstance(permission, dict):
                raise DriveUploadError("Drive permission metadata was malformed")
            if permission.get("deleted") is True:
                continue
            if permission.get("deleted") not in (False, None):
                raise DriveUploadError("Drive permission deletion metadata was unverifiable")
            email = permission.get("emailAddress")
            role = permission.get("role")
            if permission.get("type") != "user" or not isinstance(email, str) or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
                raise DriveUploadError("Drive permission grantee is not a verifiable individual account")
            email = email.casefold()
            if role not in permitted_roles:
                raise DriveUploadError("Drive permission has an unsupported or unapproved role")
            if trusted_accounts and email not in trusted_accounts:
                raise DriveUploadError("Drive permission belongs to an account outside the trusted allowlist")
            details = permission.get("permissionDetails")
            if details is not None:
                if not isinstance(details, list):
                    raise DriveUploadError("Drive inherited-permission metadata was malformed")
                for detail in details:
                    if (not isinstance(detail, dict) or type(detail.get("inherited")) is not bool
                            or not isinstance(detail.get("permissionType"), str) or not detail["permissionType"]):
                        raise DriveUploadError("Drive inherited-permission metadata was incomplete")
                    # Drive documents inheritedFrom as populated only for shared-drive
                    # items. Those are rejected by _metadata; My Drive can therefore
                    # report inherited=true without this shared-drive-only field.
                    if "inheritedFrom" in detail:
                        source = detail["inheritedFrom"]
                        if not isinstance(source, str) or not source:
                            raise DriveUploadError("Drive inherited-permission metadata was malformed")
                        if detail.get("inherited") is not True:
                            raise DriveUploadError("Drive inheritance metadata is contradictory")
                        raise DriveUploadError("Shared-drive inheritance source conflicts with a My Drive item")
                    detail_role = detail.get("role")
                    if not isinstance(detail_role, str) or detail_role not in permitted_roles:
                        raise DriveUploadError("Drive permission detail has an unsupported or unapproved role")
            permissions.append({"email": email, "role": role})
        next_token = response.get("nextPageToken")
        if not next_token: break
        if not isinstance(next_token, str) or next_token in tokens:
            raise DriveUploadError("Drive permissions pagination returned an invalid repeated token")
        tokens.add(next_token); token = next_token
    owners = [p for p in permissions if p["role"] == "owner"]
    if len(owners) != 1 or owners[0]["email"] != owner_email:
        raise DriveUploadError("Drive owner permission does not match the authenticated GWS user")
    if not trusted_accounts and (len(permissions) != 1 or permissions[0]["email"] != owner_email):
        raise DriveUploadError("Drive destination has shared or unexpected permissions in owner-only mode")


def _list_children(budget, parent):
    token, tokens, all_items = None, set(), []
    while True:
        params = {"q": f"'{parent}' in parents and trashed = false", "pageSize": 100, "fields": FIELDS}
        if token: params["pageToken"] = token
        response = budget.call(("drive", "files", "list"), params)
        items = response.get("files")
        if not isinstance(items, list) or any(not isinstance(x, dict) for x in items):
            raise DriveUploadError("Drive file listing response was malformed")
        all_items.extend(items)
        next_token = response.get("nextPageToken")
        if not next_token: break
        if not isinstance(next_token, str) or next_token in tokens:
            raise DriveUploadError("Drive file pagination returned an invalid repeated token")
        tokens.add(next_token); token = next_token
    return all_items


def _resolve_folder(budget, root_id, report_date, trusted_accounts, permitted_roles):
    if not isinstance(root_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{10,200}", root_id):
        raise DriveUploadError("A valid locally configured Job Radar My Drive root folder ID is required")
    root = budget.call(("drive", "files", "get"), {"fileId": root_id, "fields": ITEM_FIELDS})
    root = _metadata(root, name="Job Radar", mime="application/vnd.google-apps.folder")
    if root["id"] != root_id:
        raise DriveUploadError("Configured Drive root ID did not match returned metadata")
    owner_email = _authenticated_owner(root)
    _permissions(budget, root, trusted_accounts, permitted_roles, owner_email)
    parent = root_id
    destination = root
    components = ("Daily Reports", report_date[:4], report_date[5:7], report_date)
    for name in components:
        children = _list_children(budget, parent)
        named = [x for x in children if x.get("name") == name]
        if any(x.get("mimeType") != "application/vnd.google-apps.folder" for x in named):
            raise DriveUploadError("An item with the expected Drive folder name has an unexpected MIME type")
        matches = named
        if len(matches) > 1:
            raise DriveUploadError("Multiple matching Drive folders found under the expected parent; destination is ambiguous")
        if matches:
            folder = _metadata(matches[0], name=name, parent=parent, mime="application/vnd.google-apps.folder")
        else:
            folder = budget.call(("drive", "files", "create"), {"fields": ITEM_FIELDS}, body={
                "name": name, "mimeType": "application/vnd.google-apps.folder", "parents": [parent]})
            folder = _metadata(folder, name=name, parent=parent, mime="application/vnd.google-apps.folder")
        _permissions(budget, folder, trusted_accounts, permitted_roles, owner_email)
        parent = folder["id"]
        destination = folder
    return parent, owner_email, destination


def _verify_remote(item, *, parent, name, kind, report, expected_sha):
    _metadata(item, name=name, parent=parent, mime="text/markdown" if kind == "md" else "application/json")
    properties = item.get("appProperties")
    if not isinstance(properties, dict) or properties.get("jobRadarPairSha256") != report["pair_sha256"] or properties.get("jobRadarFileSha256") != expected_sha or properties.get("jobRadarFileKind") != kind or properties.get("jobRadarReportDate") != report["date"]:
        raise DriveUploadError("Remote report metadata conflicts with the validated local report pair")
    if item.get("md5Checksum") != report["md5"]["review.md" if kind == "md" else "review.json"]:
        raise DriveUploadError("Remote report content checksum conflicts with local content")
    try:
        if int(item.get("size")) != len(report["contents"]["review.md" if kind == "md" else "review.json"]):
            raise DriveUploadError("Remote report size conflicts with local content")
    except (TypeError, ValueError) as exc:
        raise DriveUploadError("Remote report size metadata is unavailable") from exc
    return item["id"]


def _upload_pair(budget, folder_id, children, report, receipt, trusted_accounts, permitted_roles, owner_email):
    matching = {"md": [], "json": []}
    known_pairs = {}
    for item in children:
        props = item.get("appProperties") if isinstance(item.get("appProperties"), dict) else {}
        kind = props.get("jobRadarFileKind")
        pair_id = props.get("jobRadarPairSha256")
        if pair_id:
            if kind not in {"md", "json"}:
                if pair_id == report["pair_sha256"]:
                    raise DriveUploadError("Remote report pair metadata has an unsupported file kind")
            else:
                known_pairs.setdefault(pair_id, {}).setdefault(kind, 0)
                known_pairs[pair_id][kind] += 1
        if props.get("jobRadarPairSha256") == report["pair_sha256"] and kind in matching:
            matching[kind].append(item)
    for pair_id, kinds in known_pairs.items():
        if pair_id != report["pair_sha256"] and (set(kinds) != {"md", "json"} or any(count != 1 for count in kinds.values())):
            raise DriveUploadError("An incomplete remote report pair exists for this date; resolve it before a new revision")
    if any(len(items) > 1 for items in matching.values()):
        raise DriveUploadError("Duplicate remote files claim the same report-pair identity")
    for item in children:
        if item.get("name") in {"review.md", "review.json"}:
            props = item.get("appProperties")
            if not isinstance(props, dict) or not props.get("jobRadarPairSha256"):
                raise DriveUploadError("A report filename exists without verifiable Job Radar metadata")
    fully_existing = all(matching[kind] for kind in ("md", "json"))
    found_names = [item.get("name") for items in matching.values() for item in items]
    if found_names:
        suffixes = set()
        for name in found_names:
            match = re.fullmatch(r"review(-r[0-9a-f]{64})?\.(?:md|json)", str(name))
            if not match: raise DriveUploadError("Remote report pair uses an invalid revision name")
            suffixes.add(match.group(1) or "")
        if len(suffixes) != 1:
            raise DriveUploadError("Remote partial pair has conflicting revision names")
        suffix = suffixes.pop()
    else:
        revision = any(item.get("name") in {"review.md", "review.json"} for item in children)
        suffix = "-r" + report["pair_sha256"] if revision else ""
    created = {}
    remote_items = {}
    for kind, local_name, mime in (("md", "review.md", "text/markdown"), ("json", "review.json", "application/json")):
        expected_name = f"review{suffix}.{kind}"
        existing = matching[kind][0] if matching[kind] else None
        if existing:
            if existing.get("name") != expected_name:
                raise DriveUploadError("Remote report pair uses conflicting revision names")
            created[local_name] = {"id": _verify_remote(existing, parent=folder_id, name=expected_name, kind=kind, report=report, expected_sha=report["sha256"][local_name]), "status": "skipped" if fully_existing else "reused"}
            receipt["files"][local_name] = created[local_name]
            remote_items[local_name] = existing
            continue
        collision = [x for x in children if x.get("name") == expected_name]
        if collision:
            raise DriveUploadError("A remote file already uses the target report name without matching Job Radar metadata")
        app_props = {"jobRadarReportDate": report["date"], "jobRadarPairSha256": report["pair_sha256"],
                     "jobRadarFileSha256": report["sha256"][local_name], "jobRadarFileKind": kind}
        receipt["files"][local_name] = {"id": None, "status": "pending"}
        try:
            response = budget.call(("drive", "files", "create"), {"fields": ITEM_FIELDS}, body={
                "name": expected_name, "mimeType": mime, "parents": [folder_id], "appProperties": app_props},
                upload_path=report["paths"][local_name])
            remote_id = _verify_remote(response, parent=folder_id, name=expected_name, kind=kind, report=report, expected_sha=report["sha256"][local_name])
            receipt["files"][local_name] = {"id": remote_id, "status": "pending"}
            remote_items[local_name] = response
        except DriveUploadError:
            partial = receipt["files"].get(local_name, {})
            receipt["files"][local_name] = {"id": partial.get("id"), "status": "failed"}
            raise
        created[local_name] = {"id": remote_id, "status": "created"}
        receipt["files"][local_name] = created[local_name]
    for local_name in ("review.md", "review.json"):
        _permissions(budget, remote_items[local_name], trusted_accounts, permitted_roles, owner_email)
    return created


def _write_receipt(directory, report, receipt):
    if directory.is_symlink():
        raise DriveUploadError("Local upload receipt directory may not be a symlink")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not directory.is_dir():
        raise DriveUploadError("Local upload receipt location is not a directory")
    os.chmod(directory, 0o700)
    destination = directory / f"drive-upload-{report['date']}-{report['pair_sha256']}.json"
    content = (json.dumps(receipt, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    fd, temp_name = tempfile.mkstemp(prefix=".drive-receipt-", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content); stream.flush(); os.fsync(stream.fileno())
        os.replace(temp_name, destination)
    finally:
        try: os.unlink(temp_name)
        except FileNotFoundError: pass
    return destination


def plan_upload(report_dir, *, root_folder_id="", max_requests=MAX_REQUESTS):
    report = validate_report_pair(report_dir)
    if type(max_requests) is not int or not 1 <= max_requests <= MAX_REQUESTS:
        raise DriveUploadError(f"Drive request budget must be between 1 and {MAX_REQUESTS}")
    if root_folder_id and not re.fullmatch(r"[A-Za-z0-9_-]{10,200}", root_folder_id):
        raise DriveUploadError("Configured Drive root folder ID is invalid")
    return {"report_date": report["date"], "report_sha256": report["sha256"], "pair_sha256": report["pair_sha256"],
            "root_folder_configured": bool(root_folder_id), "maximum_explicit_gws_invocations": max_requests,
            "planned_files": ["review.md", "review.json"], "network_requests": 0}


def upload_review(report_dir, *, root_folder_id, max_requests=MAX_REQUESTS, executable=None, call=drive_call,
                  receipt_dir=RECEIPT_DIR, trusted_accounts=(), permitted_roles=("owner",)):
    report = validate_report_pair(report_dir)
    directory = report["directory"]
    budget = _Budget(max_requests, executable, call)
    trusted_accounts, permitted_roles = _permission_policy(trusted_accounts, permitted_roles)
    receipt = {"report_date": report["date"], "status": "failed", "sha256": report["sha256"],
               "destination_folder_id": None, "files": {}, "explicit_gws_invocations": 0,
               "error_summary": None, "complete_pair_available": False}
    try:
        folder_id, owner_email, destination = _resolve_folder(budget, root_folder_id, report["date"], trusted_accounts, permitted_roles)
        receipt["destination_folder_id"] = folder_id
        children = _list_children(budget, folder_id)
        items = _upload_pair(budget, folder_id, children, report, receipt, trusted_accounts, permitted_roles, owner_email)
        _permissions(budget, destination, trusted_accounts, permitted_roles, owner_email)
        receipt["files"] = items
        receipt["status"] = "complete"
        receipt["complete_pair_available"] = set(items) == {"review.md", "review.json"}
        if not receipt["complete_pair_available"]:
            raise DriveUploadError("Drive did not confirm both report files")
    except DriveUploadError as exc:
        receipt["error_summary"] = str(exc)
    finally:
        receipt["explicit_gws_invocations"] = budget.count
        _write_receipt(Path(receipt_dir), report, receipt)
    return receipt
