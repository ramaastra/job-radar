import json
import os
from pathlib import Path

import pytest

import job_radar as jr
import job_radar_db as db
import job_radar_pipeline as pipeline


def _config(path, *, sources=("himalayas",), drive=False, drive_budget=8):
    path.write_text(
        "[daily]\n"
        f"sources = {json.dumps(list(sources))}\n"
        "max_gmail_messages = 5\n"
        "max_gmail_requests = 7\n"
        "max_himalayas_requests = 2\n"
        "max_ats_requests = 4\n"
        f"drive_enabled = {'true' if drive else 'false'}\n"
        f"max_drive_requests = {drive_budget}\n",
        encoding="utf-8",
    )
    return path


def _row(url="https://jobs.example/vacancy/123", title="Backend Developer"):
    return {"title": title, "company": "Example Systems", "location": "Jakarta, Indonesia",
            "description": "Build and maintain reliable backend software for synthetic users.",
            "original_job_url": url, "source": ["himalayas"], "source_ids": ["himalayas"],
            "vacancy_status": "individual vacancy", "recommendation_category": "Requires verification",
            "verification_requirements": ["Confirm experience requirements"]}


def _runtime(tmp_path, *, sources=("himalayas",), drive=False, drive_budget=8):
    database = tmp_path / "isolated.sqlite3"
    db.initialize(database)
    config = _config(tmp_path / "daily.toml", sources=sources, drive=drive, drive_budget=drive_budget)
    state = tmp_path / "state"
    output = tmp_path / "reports" / "daily"
    return database, config, state, output


def _mock_sources(monkeypatch, rows=None, *, herrors=(), gmail_errors=(), gmail_calls=None):
    rows = [_row()] if rows is None else rows
    if gmail_calls is not None:
        def collect_gmail(**kwargs):
            gmail_calls.append(kwargs)
            return [], {"api_invocations": 1, "messages_listed": 0, "messages_retrieved": 0,
                        "messages_parsed": 0, "errors": list(gmail_errors)}
        monkeypatch.setattr(pipeline.gmail, "collect_gmail", collect_gmail)

    def collect(client, key, dry_run, sources, profile, **kwargs):
        assert kwargs["max_brave_requests"] == 0
        response = {"jobs": ([{"synthetic": True}] if rows else [])}
        return {"himalayas": ([{"response": response}] if not herrors else [])}, list(herrors), {"himalayas": 1 if not herrors else 0, "brave": 0}

    monkeypatch.setattr(pipeline.jr, "collect", collect)
    monkeypatch.setattr(pipeline.jr, "process", lambda *args: (rows, {"synthetic": len(rows)}))


def _drive_config(monkeypatch):
    monkeypatch.setattr(pipeline.drive, "load_drive_config", lambda: {
        "enabled_by_default": False, "root_folder_id": "synthetic-root", "max_requests": 20,
        "trusted_accounts": [], "permitted_roles": ["owner"],
    })


def test_offline_plan_is_bounded_and_does_not_create_database_or_state(tmp_path, monkeypatch):
    database = tmp_path / "missing" / "daily.sqlite3"
    state = tmp_path / "state"
    config = _config(tmp_path / "daily.toml", sources=("gmail", "himalayas", "ats"), drive=True)
    _drive_config(monkeypatch)
    plan = pipeline.plan_daily(db_path=database, state_dir=state, config_path=config, gws_executable="/bin/true")
    assert plan["sources"] == ["gmail", "himalayas", "ats"]
    assert plan["brave_requests"] == 0
    assert plan["gmail_explicit_gws_invocations"] == 7 and plan["gmail_message_limit"] == 5
    assert plan["himalayas_requests"] == 2 and plan["ats_requests"] == 4
    assert plan["drive_explicit_gws_invocations"] <= 20 and plan["network_requests"] == 0
    assert not database.exists() and not state.exists()


def test_daily_pipeline_success_persists_then_reports_and_uploads_in_order(tmp_path, monkeypatch):
    database, config, state, output = _runtime(tmp_path, drive=True)
    _drive_config(monkeypatch)
    _mock_sources(monkeypatch)
    calls = []
    def upload(report_dir, **kwargs):
        calls.append(("upload", kwargs["max_requests"]))
        assert (Path(report_dir) / "review.md").is_file()
        assert (Path(report_dir) / "review.json").is_file()
        return {"status": "complete", "complete_pair_available": True, "explicit_gws_invocations": 5,
                "files": [{"id": "synthetic-md"}, {"id": "synthetic-json"}]}
    monkeypatch.setattr(pipeline.drive, "upload_review", upload)
    code, manifest = pipeline.run_daily(db_path=database, output_dir=output, state_dir=state,
                                        config_path=config, gws_executable="/bin/true")
    calls.append(("returned", code))
    assert code == pipeline.EXIT_OK and manifest["status"] == "complete"
    assert [x[0] for x in calls] == ["upload", "returned"]
    assert manifest["stages"]["discovery"]["status"] == "succeeded"
    assert manifest["stages"]["persistence"]["status"] == "succeeded"
    assert manifest["stages"]["report"]["status"] == "succeeded"
    assert isinstance(manifest["stages"]["preflight"]["duration_seconds"], float)
    assert manifest["request_usage"] == {"brave": 0, "gmail": 0, "himalayas": 1, "ats": 0, "drive": 5}
    run = db.history(database)[0]
    assert run["status"] == "succeeded"
    assert run["metrics"]["requests"] == {"brave": 0, "himalayas": 1, "ats": 0, "gmail": 0}
    assert run["metrics"]["request_budgets"]["himalayas"] == 2
    assert db.status(database)["discovery_runs"] == 1
    assert pipeline.pipeline_status(manifest["run_id"], state_dir=state)["status"] == "complete"


def test_skip_upload_and_zero_vacancies_is_a_successful_empty_run(tmp_path, monkeypatch):
    database, config, state, output = _runtime(tmp_path)
    _mock_sources(monkeypatch, rows=[])
    code, manifest = pipeline.run_daily(db_path=database, output_dir=output, state_dir=state,
                                        config_path=config, skip_upload=True)
    assert code == pipeline.EXIT_OK
    assert manifest["source_outcomes"]["himalayas"]["status"] == "queried_zero_vacancies"
    assert manifest["persistence"]["records_observed"] == 0
    assert manifest["stages"]["upload"]["status"] == "skipped"
    assert (output / "review.md").is_file()


def test_partial_source_failure_persists_successful_source_and_marks_pipeline_partial(tmp_path, monkeypatch):
    database, config, state, output = _runtime(tmp_path, sources=("himalayas", "gmail"))
    _mock_sources(monkeypatch, gmail_calls=[], gmail_errors=("synthetic parser issue",))
    code, manifest = pipeline.run_daily(db_path=database, output_dir=output, state_dir=state,
                                        config_path=config, skip_upload=True, gws_executable="/bin/true")
    assert code == pipeline.EXIT_PARTIAL and manifest["status"] == "partial"
    assert manifest["stages"]["persistence"]["status"] in {"succeeded", "partial"}
    assert manifest["source_outcomes"]["himalayas"]["status"] == "queried_with_results"
    assert manifest["source_outcomes"]["gmail"]["status"] == "failed"
    assert db.status(database)["vacancies"] == 1
    assert (output / "review.json").is_file()


def test_all_source_failures_stop_before_report(tmp_path, monkeypatch):
    database, config, state, output = _runtime(tmp_path)
    _mock_sources(monkeypatch, herrors=("himalayas unavailable",))
    code, manifest = pipeline.run_daily(db_path=database, output_dir=output, state_dir=state,
                                        config_path=config, skip_upload=True)
    assert code == pipeline.EXIT_FAILED and manifest["status"] == "failed"
    assert not (output / "review.md").exists()
    assert db.history(database)[0]["status"] == "failed"


def test_persistence_failure_stops_before_report_and_marks_run_failed(tmp_path, monkeypatch):
    database, config, state, output = _runtime(tmp_path)
    _mock_sources(monkeypatch)
    monkeypatch.setattr(pipeline.db, "persist_run", lambda *a, **k: (_ for _ in ()).throw(db.DatabaseError("synthetic database failure")))
    code, manifest = pipeline.run_daily(db_path=database, output_dir=output, state_dir=state,
                                        config_path=config, skip_upload=True)
    assert code == pipeline.EXIT_FAILED and manifest["failure_category"] == "pipeline"
    assert not (output / "review.md").exists()
    assert db.history(database)[0]["status"] == "failed"
    assert db.status(database)["vacancies"] == 0


def test_report_failure_resume_does_not_repeat_collection_or_persistence(tmp_path, monkeypatch):
    database, config, state, output = _runtime(tmp_path)
    _mock_sources(monkeypatch)
    original = pipeline.review.build_report
    calls = []
    def once(*args, **kwargs):
        calls.append("report")
        if len(calls) == 1:
            raise RuntimeError("synthetic report failure")
        return original(*args, **kwargs)
    monkeypatch.setattr(pipeline.review, "build_report", once)
    code, manifest = pipeline.run_daily(db_path=database, output_dir=output, state_dir=state,
                                        config_path=config, skip_upload=True)
    assert code == pipeline.EXIT_FAILED and manifest["resume_eligible"]
    assert db.status(database)["discovery_runs"] == 1
    code, resumed = pipeline.resume_daily(manifest["run_id"], db_path=database, state_dir=state, config_path=config)
    assert code == pipeline.EXIT_OK and resumed["status"] == "complete"
    assert calls == ["report", "report"] and db.status(database)["discovery_runs"] == 1


def test_interruption_after_committed_persistence_can_resume_without_collection(tmp_path, monkeypatch):
    database, config, state, output = _runtime(tmp_path)
    _mock_sources(monkeypatch)
    original = pipeline._generate_report
    attempts = []
    def interrupt_once(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise KeyboardInterrupt
        return original(*args, **kwargs)
    monkeypatch.setattr(pipeline, "_generate_report", interrupt_once)
    code, manifest = pipeline.run_daily(db_path=database, output_dir=output, state_dir=state,
                                        config_path=config, skip_upload=True)
    assert code == pipeline.EXIT_INTERRUPTED and manifest["status"] == "interrupted"
    assert manifest["resume_eligible"] and db.history(database)[0]["status"] == "succeeded"
    code, resumed = pipeline.resume_daily(manifest["run_id"], db_path=database, state_dir=state, config_path=config)
    assert code == pipeline.EXIT_OK and resumed["status"] == "complete"
    assert len(attempts) == 2 and db.status(database)["discovery_runs"] == 1


def test_resume_respects_drive_disabled_in_daily_configuration(tmp_path, monkeypatch):
    database, config, state, output = _runtime(tmp_path)
    _mock_sources(monkeypatch)
    original = pipeline.review.build_report
    attempts = []
    def fail_once(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("synthetic report failure")
        return original(*args, **kwargs)
    monkeypatch.setattr(pipeline.review, "build_report", fail_once)
    code, manifest = pipeline.run_daily(db_path=database, output_dir=output, state_dir=state, config_path=config)
    assert code == pipeline.EXIT_FAILED and manifest["skip_upload"] is True
    code, resumed = pipeline.resume_daily(manifest["run_id"], db_path=database, state_dir=state, config_path=config)
    assert code == pipeline.EXIT_OK and resumed["stages"]["upload"]["status"] == "skipped"


def test_discovery_preserves_existing_review_application_and_notes(tmp_path, monkeypatch):
    database, config, state, output = _runtime(tmp_path)
    seed = db.begin_run(database, mode="offline replay", started_at=db.utc_now(), output_directory="synthetic")
    db.persist_run(database, seed, [_row()], completed_at=db.utc_now(), mode="offline replay", metrics={}, errors=[], output_directory="synthetic")
    vacancy_id = db.get_vacancy(database, 1)["id"]
    db.add_review_event(database, vacancy_id, review_status="shortlisted", note="Synthetic review note")
    application = db.create_application(database, vacancy_id, status="preparing", cv_reference="synthetic-cv-reference")
    _mock_sources(monkeypatch)
    code, manifest = pipeline.run_daily(db_path=database, output_dir=output, state_dir=state,
                                        config_path=config, skip_upload=True)
    assert code == pipeline.EXIT_OK
    vacancy = db.get_vacancy(database, vacancy_id)
    assert vacancy["review_status"] == "shortlisted"
    assert vacancy["review_history"][0]["note"] == "Synthetic review note"
    assert vacancy["applications"][0]["id"] == application["id"]
    assert vacancy["applications"][0]["status"] == "preparing"
    assert vacancy["applications"][0]["cv_reference"] == "synthetic-cv-reference"
    with db.connect(database, create=False) as connection:
        assert connection.execute("SELECT COUNT(*) FROM application_events WHERE application_id=?", (application["id"],)).fetchone()[0] == 1


def test_report_sections_share_one_read_only_database_snapshot(tmp_path, monkeypatch):
    database = tmp_path / "snapshot.sqlite3"
    db.initialize(database)
    with db.connect(database, create=False) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
    added = db.add_manual_vacancy(database, title="Synthetic Snapshot Role")
    original = db.current_vacancy_observations
    created = []
    def read_then_write(connection):
        rows = original(connection)
        if not created:
            created.append(db.create_application(database, added["vacancy_id"], status="preparing"))
        return rows
    monkeypatch.setattr(pipeline.db, "current_vacancy_observations", read_then_write)
    snapshot = pipeline.review.load_snapshot(database)
    assert snapshot["records"][0]["application_status"] is None
    assert snapshot["preparing"] == []


def test_drive_resume_uses_only_remaining_cumulative_budget_and_not_discovery(tmp_path, monkeypatch):
    database, config, state, output = _runtime(tmp_path, drive=True, drive_budget=8)
    _drive_config(monkeypatch)
    _mock_sources(monkeypatch)
    budgets = []
    receipts = iter([
        {"status": "failed", "complete_pair_available": False, "explicit_gws_invocations": 3,
         "error_summary": "synthetic upload interruption"},
        {"status": "complete", "complete_pair_available": True, "explicit_gws_invocations": 4,
         "files": [{"id": "synthetic-md"}, {"id": "synthetic-json"}]},
    ])
    def upload(report_dir, **kwargs):
        budgets.append(kwargs["max_requests"])
        return next(receipts)
    monkeypatch.setattr(pipeline.drive, "upload_review", upload)
    code, manifest = pipeline.run_daily(db_path=database, output_dir=output, state_dir=state,
                                        config_path=config, gws_executable="/bin/true")
    assert code == pipeline.EXIT_PARTIAL and manifest["request_usage"]["drive"] == 3
    code, resumed = pipeline.resume_daily(manifest["run_id"], db_path=database, state_dir=state,
                                          config_path=config, gws_executable="/bin/true")
    assert code == pipeline.EXIT_OK and resumed["request_usage"]["drive"] == 7
    assert budgets == [8, 5]
    assert db.status(database)["discovery_runs"] == 1


def test_drive_budget_exhaustion_and_report_hash_mismatch_stop_resume(tmp_path, monkeypatch):
    database, config, state, output = _runtime(tmp_path, drive=True, drive_budget=4)
    _drive_config(monkeypatch)
    _mock_sources(monkeypatch)
    upload_calls = []
    def upload(report_dir, **kwargs):
        upload_calls.append(kwargs["max_requests"])
        return {"status": "failed", "complete_pair_available": False, "explicit_gws_invocations": 4,
                "error_summary": "synthetic bounded failure"}
    monkeypatch.setattr(pipeline.drive, "upload_review", upload)
    code, manifest = pipeline.run_daily(db_path=database, output_dir=output, state_dir=state,
                                        config_path=config, gws_executable="/bin/true")
    assert code == pipeline.EXIT_PARTIAL and upload_calls == [4]
    code, resumed = pipeline.resume_daily(manifest["run_id"], db_path=database, state_dir=state,
                                          config_path=config, gws_executable="/bin/true")
    assert code == pipeline.EXIT_PARTIAL and "budget is exhausted" in resumed["failure_summary"]
    assert upload_calls == [4]


def test_resume_rejects_report_hash_change_and_configuration_drift(tmp_path, monkeypatch):
    database, config, state, output = _runtime(tmp_path, drive=True)
    _drive_config(monkeypatch)
    _mock_sources(monkeypatch)
    monkeypatch.setattr(pipeline.drive, "upload_review", lambda *a, **k: {
        "status": "failed", "complete_pair_available": False, "explicit_gws_invocations": 1, "error_summary": "retry later"})
    code, manifest = pipeline.run_daily(db_path=database, output_dir=output, state_dir=state,
                                        config_path=config, gws_executable="/bin/true")
    assert code == pipeline.EXIT_PARTIAL
    (output / "review.md").write_text("altered", encoding="utf-8")
    code, resumed = pipeline.resume_daily(manifest["run_id"], db_path=database, state_dir=state,
                                          config_path=config, gws_executable="/bin/true")
    assert code == pipeline.EXIT_PARTIAL and "hash changed" in resumed["failure_summary"]
    changed_config = _config(tmp_path / "changed.toml", sources=("himalayas",), drive=True, drive_budget=7)
    with pytest.raises(pipeline.PipelineError, match="configuration changed"):
        pipeline.resume_daily(manifest["run_id"], db_path=database, state_dir=state,
                              config_path=changed_config, gws_executable="/bin/true")


def test_report_recovery_refuses_database_advanced_by_another_run(tmp_path, monkeypatch):
    database, config, state, output = _runtime(tmp_path)
    _mock_sources(monkeypatch)
    original = pipeline.review.build_report
    monkeypatch.setattr(pipeline.review, "build_report", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stop")))
    code, manifest = pipeline.run_daily(db_path=database, output_dir=output, state_dir=state,
                                        config_path=config, skip_upload=True)
    assert code == pipeline.EXIT_FAILED
    monkeypatch.setattr(pipeline.review, "build_report", original)
    extra = db.begin_run(database, mode="offline replay", started_at=db.utc_now(), output_directory="synthetic")
    db.persist_run(database, extra, [], completed_at=db.utc_now(), mode="offline replay", metrics={}, errors=[], output_directory="synthetic")
    code, resumed = pipeline.resume_daily(manifest["run_id"], db_path=database, state_dir=state, config_path=config)
    assert code == pipeline.EXIT_FAILED and "database state no longer matches" in resumed["failure_summary"]


def test_lock_is_released_after_exception_and_rejects_overlap(tmp_path):
    database = tmp_path / "db.sqlite3"
    with pipeline.ExecutionLock(database):
        with pytest.raises(pipeline.PipelineError, match="Another daily pipeline"):
            with pipeline.ExecutionLock(database):
                pass
    with pipeline.ExecutionLock(database):
        pass


def test_cli_requires_live_and_rejects_tracking_combinations_before_pipeline(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(pipeline, "run_daily", lambda **kwargs: calls.append(kwargs) or (0, {}))
    with pytest.raises(SystemExit) as no_live:
        jr.main(["--daily", "--db-path", str(tmp_path / "db")])
    assert no_live.value.code == 2 and not calls
    with pytest.raises(SystemExit) as conflict:
        jr.main(["--daily", "--live", "--application-status", "applied"])
    assert conflict.value.code == 2 and not calls


def test_output_collision_and_incompatible_schema_fail_before_collection(tmp_path, monkeypatch):
    database, config, state, output = _runtime(tmp_path)
    (output).mkdir(parents=True)
    (output / "review.md").write_text("occupied", encoding="utf-8")
    calls = []
    monkeypatch.setattr(pipeline.jr, "collect", lambda *a, **k: calls.append("collector"))
    with pytest.raises(pipeline.PipelineError, match="contains report artifacts"):
        pipeline.run_daily(db_path=database, output_dir=output, state_dir=state, config_path=config, skip_upload=True)
    assert not calls and db.status(database)["discovery_runs"] == 0
    old = tmp_path / "missing.sqlite3"
    with pytest.raises(pipeline.PipelineError, match="does not exist"):
        pipeline.run_daily(db_path=old, output_dir=tmp_path / "new-report", state_dir=state,
                           config_path=config, skip_upload=True)
    assert not calls and not old.exists()


def test_config_rejects_brave_and_budget_escalation(tmp_path):
    path = tmp_path / "unsafe.toml"
    path.write_text('[daily]\nsources=["brave"]\n', encoding="utf-8")
    with pytest.raises(pipeline.PipelineError, match="Brave is not allowed"):
        pipeline.load_config(path)
    path.write_text('[daily]\nsources=["himalayas"]\nmax_himalayas_requests=4\n', encoding="utf-8")
    with pytest.raises(pipeline.PipelineError, match="between 0 and 3"):
        pipeline.load_config(path)


def test_manifest_rejects_malformed_state(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text('{"run_id":"bad"}', encoding="utf-8")
    with pytest.raises(pipeline.PipelineError, match="unsupported or incomplete"):
        pipeline._load_manifest(path)


@pytest.mark.skipif(os.name != "posix", reason="mode assertions require POSIX")
def test_manifest_file_is_private(tmp_path):
    runtime = {"run_id": "a2e198ac-b2ab-48c1-b41d-b479f23280dc", "reference_date": "2026-12-23",
               "reference_at": "2026-12-23T12:00:00+08:00", "timezone": "Asia/Makassar",
               "database": tmp_path / "synthetic.sqlite3", "output": tmp_path / "reports",
               "fingerprint": "synthetic", "skip_upload": True,
               "config": {"max_gmail_requests": 7, "max_himalayas_requests": 2, "max_ats_requests": 4, "max_drive_requests": 0},
               "raw_daily_config": {"drive_enabled": False}}
    path = tmp_path / "state" / f"{runtime['run_id']}.json"
    pipeline._save_manifest(path, pipeline._new_manifest(runtime))
    assert path.stat().st_mode & 0o777 == 0o600
    content = path.read_text(encoding="utf-8")
    assert "credential" not in content.lower() and "token" not in content.lower()
