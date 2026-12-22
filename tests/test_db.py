import json
import os
import sqlite3
from pathlib import Path

import pytest

import job_radar_db as db
import job_radar as jr


def make_db(tmp_path):
    path = tmp_path / "history" / "test.sqlite3"
    db.initialize(path)
    return path


def start(path, when="2026-01-01T00:00:00+00:00", mode="offline replay"):
    return db.begin_run(path, mode=mode, started_at=when, output_directory="/tmp/jr-test")


def persist(path, rows, *, errors=(), when="2026-01-01T00:01:00+00:00", requests=None, mode="offline replay"):
    run_id = start(path, when, mode=mode)
    return db.persist_run(path, run_id, rows, completed_at=when, mode=mode,
                          metrics={"requests": requests or {"brave": 0, "himalayas": 0, "ats": 0, "gmail": 0}, "raw_counts": {"brave": len(rows)}},
                          errors=errors, output_directory="/tmp/jr-test")


def job(title="Backend Developer", *, source="himalayas", external=None, url=None, description="A synthetic software role with enough description to identify the vacancy across repeated runs.", **extra):
    result = {"title": title, "company": "Example Systems", "location": "Jakarta, Indonesia", "description": description,
              "source": [source], "source_ids": [source], "recommendation_category": "Requires verification", "vacancy_status": "individual vacancy", **extra}
    if external is not None: result["vacancy_id"] = external
    if url is not None: result["original_job_url"] = url
    return result


def run_rows(path):
    with db.connect(path, create=False) as connection:
        return connection.execute("SELECT id,title,employer,location,first_seen_at,last_seen_at,last_changed_at,current_record_json FROM vacancies ORDER BY id").fetchall()


def test_schema_initialization_is_idempotent_versioned_and_foreign_keys_enabled(tmp_path):
    path = tmp_path / "private" / "history.sqlite3"
    assert db.initialize(path) == path.resolve()
    assert db.initialize(path) == path.resolve()
    assert db.schema_version(path) == 3
    with db.connect(path, create=False) as connection:
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO observations(vacancy_id,run_id,observed_at,content_hash,record_json,change_type) VALUES(99,99,'t','h','{}','new')")
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700
    assert db.canonicalize_url("https://jobs.example/view?id=private&job_id=stable-42") == "https://jobs.example/view?job_id=stable-42"


def make_populated_v1(path):
    connection=sqlite3.connect(path)
    connection.executescript("BEGIN EXCLUSIVE;"+db.SCHEMA+"PRAGMA user_version=1; COMMIT;")
    connection.execute("INSERT INTO vacancies(id,title,employer,location,canonical_url,first_seen_at,last_seen_at,last_changed_at,current_content_hash,current_record_json) VALUES(7,'Preserved Vacancy','Example Co','Jakarta',NULL,'first','last','changed','hash','{}')")
    connection.execute("INSERT INTO vacancy_sources(id,vacancy_id,source,identity_namespace,external_id,source_url,first_seen_at,last_seen_at) VALUES(11,7,'himalayas','source','himalayas',NULL,'first','last')")
    connection.execute("INSERT INTO discovery_runs(id,started_at,completed_at,mode,status,metrics_json,errors_json,output_directory) VALUES(13,'start','finish','offline replay','succeeded','{}','[]','/tmp/old')")
    connection.execute("INSERT INTO observations(id,vacancy_id,run_id,observed_at,content_hash,record_json,disposition,change_type) VALUES(17,7,13,'observed','hash','{}','Requires verification','new')")
    connection.commit();connection.close()


def test_schema_v1_migration_preserves_discovery_data_and_ids(tmp_path):
    path=tmp_path/"v1.sqlite3";make_populated_v1(path)
    assert db.initialize(path)==path.resolve()
    assert db.schema_version(path)==3
    with db.connect(path,create=False) as connection:
        assert tuple(connection.execute("SELECT id,current_content_hash FROM vacancies").fetchone())==(7,"hash")
        assert tuple(connection.execute("SELECT id,vacancy_id,external_id FROM vacancy_sources").fetchone())==(11,7,"himalayas")
        assert tuple(connection.execute("SELECT id,status,output_directory FROM discovery_runs").fetchone())==(13,"succeeded","/tmp/old")
        assert tuple(connection.execute("SELECT id,vacancy_id,run_id,content_hash FROM observations").fetchone())==(17,7,13,"hash")
        assert connection.execute("SELECT COUNT(*) FROM applications").fetchone()[0]==0
        assert connection.execute("SELECT classification_snapshot_json FROM observations WHERE id=17").fetchone()[0] is None


def test_failed_v1_migration_rolls_back_without_changing_existing_records(tmp_path,monkeypatch):
    path=tmp_path/"v1.sqlite3";make_populated_v1(path)
    monkeypatch.setitem(db.MIGRATIONS,2,"CREATE TABLE incomplete_migration (id INTEGER; -- intentional syntax failure")
    with pytest.raises(db.DatabaseError): db.initialize(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0]==1
        assert connection.execute("SELECT id,title,current_content_hash FROM vacancies").fetchone()==(7,"Preserved Vacancy","hash")
        assert connection.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='applications'").fetchone()[0]==0


def make_populated_v2(path):
    connection=sqlite3.connect(path)
    connection.executescript("BEGIN EXCLUSIVE;"+db.SCHEMA+db.APPLICATION_SCHEMA+"PRAGMA user_version=2; COMMIT;")
    connection.executescript("""
      INSERT INTO vacancies(id,title,first_seen_at,last_seen_at,last_changed_at,current_content_hash,current_record_json) VALUES(7,'Preserved Vacancy','first','last','changed','hash','{}');
      INSERT INTO vacancy_sources(id,vacancy_id,source,identity_namespace,external_id,first_seen_at,last_seen_at) VALUES(11,7,'himalayas','source','himalayas','first','last');
      INSERT INTO discovery_runs(id,started_at,completed_at,mode,status,metrics_json,errors_json,output_directory) VALUES(13,'start','finish','offline replay','succeeded','{}','[]','/tmp/v2');
      INSERT INTO observations(id,vacancy_id,run_id,observed_at,content_hash,record_json,disposition,change_type) VALUES(17,7,13,'observed','hash','{}','Requires verification','new');
      INSERT INTO vacancy_reviews(id,vacancy_id,review_status,note,created_at) VALUES(19,7,'shortlisted','preserve this note','reviewed');
      INSERT INTO applications(id,vacancy_id,status,channel,submitted_at,created_at,updated_at,status_changed_at,next_follow_up_at,cv_reference,cover_letter_reference) VALUES(23,7,'preparing','email','2026-12-10','created','updated','changed','2026-12-30','cv-ref','cover-ref');
      INSERT INTO application_events(id,application_id,event_type,previous_status,new_status,note,event_at,metadata_json) VALUES(29,23,'created',NULL,'preparing','keep event','created','{}');
    """)
    connection.commit();connection.close()


def test_schema_v2_to_v3_migration_preserves_discovery_and_application_history(tmp_path):
    path=tmp_path/"v2.sqlite3";make_populated_v2(path)
    assert db.initialize(path)==path.resolve()
    assert db.initialize(path)==path.resolve()
    assert db.schema_version(path)==3
    with db.connect(path,create=False) as connection:
        assert tuple(connection.execute("SELECT id,title,current_content_hash FROM vacancies").fetchone())==(7,"Preserved Vacancy","hash")
        assert tuple(connection.execute("SELECT id,vacancy_id,external_id FROM vacancy_sources").fetchone())==(11,7,"himalayas")
        assert tuple(connection.execute("SELECT id,status,output_directory FROM discovery_runs").fetchone())==(13,"succeeded","/tmp/v2")
        assert tuple(connection.execute("SELECT id,vacancy_id,run_id,content_hash,change_type,classification_snapshot_json FROM observations").fetchone())==(17,7,13,"hash","new",None)
        assert tuple(connection.execute("SELECT id,vacancy_id,review_status,note FROM vacancy_reviews").fetchone())==(19,7,"shortlisted","preserve this note")
        assert tuple(connection.execute("SELECT id,vacancy_id,status,submitted_at,next_follow_up_at,cv_reference,cover_letter_reference FROM applications").fetchone())==(23,7,"preparing","2026-12-10","2026-12-30","cv-ref","cover-ref")
        assert tuple(connection.execute("SELECT id,application_id,event_type,note FROM application_events").fetchone())==(29,23,"created","keep event")
        assert connection.execute("PRAGMA foreign_key_check").fetchall()==[]


def test_failed_v2_to_v3_migration_rolls_back(tmp_path,monkeypatch):
    path=tmp_path/"v2.sqlite3";make_populated_v2(path)
    monkeypatch.setitem(db.MIGRATIONS,3,"ALTER TABLE observations ADD COLUMN broken TEXT; ALTER TABLE absent ADD COLUMN fail TEXT;")
    with pytest.raises(db.DatabaseError): db.initialize(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0]==2
        assert "classification_snapshot_json" not in {r[1] for r in connection.execute("PRAGMA table_info(observations)")}
        assert connection.execute("SELECT id FROM applications").fetchone()[0]==23


def test_read_only_status_does_not_create_or_migrate(tmp_path):
    missing=tmp_path/"missing.sqlite3"
    with pytest.raises(db.DatabaseError,match="does not exist"): db.status(missing)
    assert not missing.exists()
    old=tmp_path/"v1.sqlite3";make_populated_v1(old)
    with pytest.raises(db.DatabaseError,match="not initialized"): db.status(old)
    with sqlite3.connect(old) as connection: assert connection.execute("PRAGMA user_version").fetchone()[0]==1


def test_status_dispositions_group_latest_observation_once_and_include_manual_unknown(tmp_path):
    path=make_db(tmp_path)
    assert db.status(path)["current_dispositions"]=={}
    first=[
        job("First role",external="disp-1",recommendation_category="Requires verification"),
        job("Second role",external="disp-2",recommendation_category="Excluded"),
        job("Third role",external="disp-3",recommendation_category="Stretch opportunity"),
        job("Fourth role",external="disp-4",recommendation_category="Stretch opportunity"),
    ]
    persist(path,first,when="2026-01-01T00:01:00+00:00")
    latest=[
        job("First role",external="disp-1",recommendation_category="Excluded"),
        job("Second role",external="disp-2",recommendation_category="Excluded"),
        job("Third role",external="disp-3",recommendation_category="Requires verification"),
        job("Fourth role",external="disp-4",recommendation_category="Stretch opportunity"),
    ]
    persist(path,latest,when="2026-01-02T00:01:00+00:00")
    db.add_manual_vacancy(path,title="Manual unclassified role")
    value=db.status(path)
    assert value["current_dispositions"]=={
        "Excluded":2,"Requires verification":1,"Stretch opportunity":1,"Unknown":1
    }
    assert sum(value["current_dispositions"].values())==value["vacancies"]==5


def test_newer_schema_is_rejected_without_modification(tmp_path):
    path = tmp_path / "future.sqlite3"
    with sqlite3.connect(path) as connection: connection.execute("PRAGMA user_version=22")
    before = path.read_bytes()
    with pytest.raises(db.DatabaseError, match="newer than supported"):
        db.initialize(path)
    assert path.read_bytes() == before


def test_unversioned_existing_tables_are_not_recreated(tmp_path):
    path = tmp_path / "unversioned.sqlite3"
    with sqlite3.connect(path) as connection: connection.execute("CREATE TABLE personal(id INTEGER)")
    with pytest.raises(db.DatabaseError, match="refusing to modify"):
        db.initialize(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT name FROM sqlite_master WHERE name='personal'").fetchone()


def test_first_seen_unchanged_and_meaningful_update_history(tmp_path):
    path = make_db(tmp_path)
    first = persist(path, [job(external="abc-1")], when="2026-01-01T00:01:00+00:00")
    assert (first["new"], first["updated"], first["unchanged"]) == (1, 0, 0)
    vacancy_id = first["outcomes"][0]["vacancy_id"]
    same = persist(path, [job(external="abc-1", discovery_timestamp="different", classification_version=2)], when="2026-01-02T00:01:00+00:00")
    assert same["outcomes"][0]["vacancy_id"] == vacancy_id
    assert (same["new"], same["updated"], same["unchanged"]) == (0, 0, 1)
    changed = persist(path, [job(external="abc-1", description="A meaningful updated description with additional confirmed responsibilities and tools, tested systems, collaboration expectations, and operational ownership.")], when="2026-01-03T00:01:00+00:00")
    assert (changed["new"], changed["updated"], changed["unchanged"]) == (0, 1, 0)
    row = run_rows(path)[0]
    assert row["first_seen_at"] == "2026-01-01T00:01:00+00:00"
    assert row["last_seen_at"] == "2026-01-03T00:01:00+00:00"
    assert row["last_changed_at"] == "2026-01-03T00:01:00+00:00"
    with db.connect(path, create=False) as connection:
        assert connection.execute("SELECT COUNT(*) FROM observations WHERE vacancy_id=?", (vacancy_id,)).fetchone()[0] == 3


def test_missing_values_preserve_reliable_fields_and_classification_changes_are_ignored(tmp_path):
    path = make_db(tmp_path)
    original = job(external="id", location="Batam, Kepulauan Riau", company="Reliable Systems", recommendation_category="Recommended")
    first = persist(path, [original])
    second = persist(path, [job(external="id", location=None, company=None, recommendation_category="Excluded", role_category="new-rule")], when="2026-01-02T00:01:00+00:00")
    assert second["unchanged"] == 1
    current = json.loads(run_rows(path)[0]["current_record_json"])
    assert current["company"] == "Reliable Systems" and current["location"] == "Batam, Kepulauan Riau"
    with db.connect(path, create=False) as connection:
        assert connection.execute("SELECT disposition FROM observations ORDER BY id DESC LIMIT 1").fetchone()[0] == "Excluded"


def test_source_and_classification_metadata_do_not_change_vacancy_content_hash(tmp_path):
    path=make_db(tmp_path)
    persist(path,[job(external="id",provider="one")])
    second=persist(path,[job(external="id",provider="other",role_category="new")],when="2026-01-02T00:01:00+00:00")
    assert second["unchanged"]==1


def test_employer_and_location_enrichment_is_a_meaningful_update(tmp_path):
    path = make_db(tmp_path)
    first = persist(path, [job(external="id", company=None, location=None)])
    second = persist(path, [job(external="id", company="Example Systems", location="Jakarta, Indonesia")], when="2026-01-02T00:01:00+00:00")
    assert first["new"] == 1 and second["updated"] == 1
    assert run_rows(path)[0]["employer"] == "Example Systems"


def test_conflicting_reliable_employer_is_preserved_and_reported(tmp_path):
    path=make_db(tmp_path)
    persist(path,[job(external="id",company="Original Systems")])
    result=persist(path,[job(external="id",company="Different Systems")],when="2026-01-02T00:01:00+00:00")
    assert result["unchanged"]==1 and result["identity_conflicts"]==1
    assert run_rows(path)[0]["employer"]=="Original Systems"


def test_stable_ids_are_scoped_by_source_provider_and_board(tmp_path):
    path = make_db(tmp_path)
    rows = [
        job(source="greenhouse", provider="greenhouse", provider_job_id="42", company_board_id="board-a"),
        job(source="lever", provider="lever", provider_job_id="42", company_board_id="board-a"),
        job(source="greenhouse", provider="greenhouse", provider_job_id="42", company_board_id="board-b"),
    ]
    first = persist(path, rows)
    assert first["new"] == 3 and len({x["vacancy_id"] for x in first["outcomes"]}) == 3
    repeat = persist(path, rows, when="2026-01-02T00:01:00+00:00")
    assert repeat["unchanged"] == 3 and repeat["total_vacancies"] == 3


def test_exact_canonical_url_merges_sources_but_distinct_stable_ids_do_not(tmp_path):
    path = make_db(tmp_path)
    one = job(source="linkedin_jobs", external="id-a", url="https://jobs.example/v/1?utm_source=private")
    cross_source = job(source="company-careers", external=None, url="https://jobs.example/v/1")
    first = persist(path, [one])
    second = persist(path, [cross_source], when="2026-01-02T00:01:00+00:00")
    assert second["unchanged"] == 1 and second["outcomes"][0]["vacancy_id"] == first["outcomes"][0]["vacancy_id"]
    assert db.status(path)["vacancy_sources"] >= 4
    separate = persist(path, [job(source="linkedin_jobs", external="id-b", url="https://jobs.example/v/2")], when="2026-01-03T00:01:00+00:00")
    assert separate["new"] == 1 and separate["total_vacancies"] == 2


def test_conflicting_stable_id_and_url_evidence_retains_separate_record(tmp_path):
    path = make_db(tmp_path)
    persist(path, [job(source="greenhouse", provider="greenhouse", provider_job_id="a", company_board_id="board", url="https://jobs.example/a")])
    persist(path, [job(source="greenhouse", provider="greenhouse", provider_job_id="b", company_board_id="board", url="https://jobs.example/b")], when="2026-01-02T00:01:00+00:00")
    conflict = persist(path, [job(source="greenhouse", provider="greenhouse", provider_job_id="a", company_board_id="board", url="https://jobs.example/b")], when="2026-01-03T00:01:00+00:00")
    assert conflict["new"] == 1 and conflict["identity_conflicts"] >= 1
    assert conflict["total_vacancies"] == 3


def test_fallback_requires_identifying_description_and_context(tmp_path):
    path = make_db(tmp_path)
    no_description = job(source="gmail:linkedin", discovery_channel="gmail", originating_platform="linkedin", external=None, description=None, url=None)
    first = persist(path, [no_description], mode="live")
    second = persist(path, [no_description], when="2026-01-02T00:01:00+00:00", mode="live")
    assert first["new"] == 1 and second["new"] == 1
    detailed = job(source="gmail:linkedin", discovery_channel="gmail", originating_platform="linkedin", external=None, description="A detailed synthetic job description with stable responsibilities, listed tools, reporting lines, and deliverables across multiple teams.", url=None)
    third = persist(path, [detailed], when="2026-01-03T00:01:00+00:00", mode="live")
    fourth = persist(path, [detailed], when="2026-01-04T00:01:00+00:00", mode="live")
    assert third["new"] == 1 and fourth["unchanged"] == 1
    other_platform={**detailed,"source":["gmail:indeed_digest"],"source_ids":["gmail:indeed_digest"],"originating_platform":"indeed_digest"}
    fifth=persist(path,[other_platform],when="2026-01-05T00:01:00+00:00")
    assert fifth["new"]==1


def test_database_urls_drop_tracking_and_candidate_evaluation_is_not_persisted(tmp_path):
    path = make_db(tmp_path)
    value = job(source="linkedin_jobs", url="https://jobs.example/v/1?trackingId=private&utm_campaign=private&jk=real-id",
                description="Contact candidate@example.invalid or visit https://tracker.example/secret?trackingId=personal for details.",
                recommendation_category="Recommended", professional_technology_matches=["private profile data"], qualification_alignment="confirmed")
    result = persist(path, [value])
    row = run_rows(path)[0]
    record = json.loads(row["current_record_json"])
    assert record["canonical_url"] == "https://jobs.example/v/1?jk=real-id"
    assert "trackingId" not in json.dumps(record) and "private profile data" not in json.dumps(record)
    assert "candidate@example.invalid" not in json.dumps(record) and "https://tracker.example/secret" not in json.dumps(record)
    assert result["records_observed"] == 1


def test_duplicate_observation_is_prevented_within_run(tmp_path):
    path = make_db(tmp_path)
    result = persist(path, [job(external="same"), job(external="same")])
    assert result["records_observed"] == 1
    assert result["new"] + result["updated"] + result["unchanged"] == 1
    with db.connect(path, create=False) as connection:
        assert connection.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 1


def test_partial_run_preserves_errors_and_missing_records_are_not_closed(tmp_path):
    path = make_db(tmp_path)
    persist(path, [job(external="present"), job(external="later-absent")])
    partial = persist(path, [job(external="present")], errors=["source timeout"], when="2026-01-02T00:01:00+00:00")
    assert partial["status"] == "partial"
    assert db.status(path)["vacancies"] == 2
    assert db.history(path)[0]["errors"] == ["source timeout"]


def test_failed_transaction_rolls_back_existing_changes_and_new_vacancies(tmp_path, monkeypatch):
    path = make_db(tmp_path)
    original = job(external="stable")
    persisted = persist(path, [original])
    before = dict(run_rows(path)[0])
    run_id = start(path, "2026-01-02T00:00:00+00:00")
    original_function = db._all_identities
    calls = 0
    def fail_second(job_value, record):
        nonlocal calls
        calls += 1
        if calls == 2: raise RuntimeError("synthetic write failure")
        return original_function(job_value, record)
    monkeypatch.setattr(db, "_all_identities", fail_second)
    with pytest.raises(db.DatabaseError, match="transaction rolled back"):
        db.persist_run(path, run_id, [job(external="stable", description="Updated work description with new details and responsibilities."), job(external="new")],
                       completed_at="2026-01-02T00:01:00+00:00", mode="offline replay", metrics={}, errors=[], output_directory="/tmp/jr-test")
    monkeypatch.setattr(db, "_all_identities", original_function)
    after = dict(run_rows(path)[0])
    assert after == before and db.status(path)["vacancies"] == 1
    db.finish_failed_run(path, run_id, completed_at="2026-01-02T00:02:00+00:00", error="synthetic write failure")
    assert db.history(path)[0]["status"] == "failed"


def test_running_run_is_reported_interrupted_and_history_is_bounded(tmp_path):
    path = make_db(tmp_path)
    for day in range(3): start(path, f"2026-01-0{day+1}T00:00:00+00:00")
    assert len(db.history(path, 2)) == 2
    assert db.history(path, 1)[0]["status"] == "interrupted"
    assert db.status(path)["run_status_counts"]["interrupted"] == 3


def test_lock_is_reported_gracefully(tmp_path, monkeypatch):
    path = make_db(tmp_path)
    holder = sqlite3.connect(path)
    holder.execute("BEGIN EXCLUSIVE")
    monkeypatch.setattr(db, "BUSY_TIMEOUT_MS", 10)
    with pytest.raises(db.DatabaseError, match="busy"):
        start(path)
    holder.rollback(); holder.close()


def test_schema_uniqueness_constraints_prevent_duplicate_identity_and_observation(tmp_path):
    path = make_db(tmp_path)
    result = persist(path, [job(external="id")])
    run_id = result["run_id"]
    with db.connect(path, create=False) as connection:
        vacancy_id = connection.execute("SELECT id FROM vacancies").fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO observations(vacancy_id,run_id,observed_at,content_hash,record_json,change_type) VALUES(?,?, 't','h','{}','new')", (vacancy_id, run_id))
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO vacancy_sources(vacancy_id,source,identity_namespace,external_id,first_seen_at,last_seen_at) VALUES(?, 'other','himalayas','id','t','t')", (vacancy_id,))


def replay_input(path):
    path.mkdir(parents=True, exist_ok=True)
    response = [{"query_source_id": "general", "response": {"web": {"results": [
        {"title": "Backend Developer", "url": "https://id.indeed.com/viewjob?jk=synthetic12345", "description": "Build and maintain backend APIs with a detailed synthetic description of responsibilities and skills."}
    ]}}}]
    (path / "brave.json").write_text(json.dumps(response))
    (path / "himalayas.json").write_text("[]\n")


def test_cli_replay_persistence_isolated_and_idempotent(tmp_path):
    source=tmp_path/"input"; replay_input(source)
    database=tmp_path/"isolated"/"history.sqlite3"
    db.initialize(database)
    for iteration in range(2):
        output=tmp_path/f"run-{iteration}"
        assert jr.main(["--replay",str(source),"--persist","--db-path",str(database),"--output-dir",str(output)])==0
        report=(output/"report.md").read_text()
        assert "## SQLite persistence" in report
        assert "Per-run reconciliation: 1 + 0 + 0 = 1" in report if iteration == 0 else "Per-run reconciliation: 0 + 0 + 1 = 1" in report
        assert (output/"jobs.json").exists() and (output/"brave.json").exists()
    jobs=json.loads((tmp_path/"run-1"/"jobs.json").read_text())
    assert jobs[0]["discovery_status"]=="unchanged" and jobs[0]["persistent_vacancy_id"]==1
    value=db.status(database)
    assert (value["vacancies"],value["observations"],value["discovery_runs"])==(1,2,2)
    assert value["run_status_counts"]=={"succeeded":2}
    assert db.history(database)[0]["metrics"]["requests"]=={"ats":0,"brave":0,"himalayas":0,"gmail":0}


def test_cli_database_only_commands_do_not_call_collectors(tmp_path,monkeypatch,capsys):
    def no_collect(*args,**kwargs): raise AssertionError("collector invoked")
    monkeypatch.setattr(jr,"collect",no_collect)
    monkeypatch.setattr(jr,"collect_with_ats",no_collect)
    path=tmp_path/"db"/"history.sqlite3"
    assert jr.main(["--db-init","--db-path",str(path)])==0
    assert jr.main(["--db-status","--db-path",str(path)])==0
    assert jr.main(["--history","--history-limit","3","--db-path",str(path)])==0
    output=capsys.readouterr().out
    assert "Schema version: 3" in output and "Consolidated vacancies: 0" in output and "No discovery history." in output


def test_cli_replay_requires_isolated_database_and_never_initializes_default(tmp_path,monkeypatch):
    source=tmp_path/"input"; replay_input(source)
    production=tmp_path/"production"/"job-radar.sqlite3"
    monkeypatch.setattr(db,"DEFAULT_DB_PATH",production)
    assert not production.exists()
    with pytest.raises(SystemExit): jr.main(["--replay",str(source),"--persist","--output-dir",str(tmp_path/"bad")])
    with pytest.raises(SystemExit): jr.main(["--replay",str(source),"--persist","--db-path",str(production),"--output-dir",str(tmp_path/"bad2")])
    assert not production.exists()


def test_nonpersistent_cli_does_not_create_database(tmp_path,monkeypatch):
    source=tmp_path/"input"; replay_input(source)
    path=tmp_path/"production"/"job-radar.sqlite3"
    monkeypatch.setattr(db,"DEFAULT_DB_PATH",path)
    assert not path.exists()
    assert jr.main(["--replay",str(source),"--output-dir",str(tmp_path/"output")])==0
    assert not path.exists()


def test_cli_persistence_failure_keeps_generated_outputs_and_marks_run_failed(tmp_path,monkeypatch):
    source=tmp_path/"input"; replay_input(source)
    database=tmp_path/"history.sqlite3"; output=tmp_path/"output"
    db.initialize(database)
    def fail(*args,**kwargs): raise db.DatabaseError("synthetic persistence failure")
    monkeypatch.setattr(db,"persist_run",fail)
    assert jr.main(["--replay",str(source),"--persist","--db-path",str(database),"--output-dir",str(output)])==1
    assert (output/"jobs.json").exists() and (output/"report.md").exists()
    assert "Persistence status: failed" in (output/"report.md").read_text()
    assert db.status(database)["run_status_counts"]=={"failed":1}


def test_unhandled_discovery_failure_does_not_leave_run_successful(tmp_path,monkeypatch):
    source=tmp_path/"input"; replay_input(source)
    database=tmp_path/"history.sqlite3"
    db.initialize(database)
    monkeypatch.setattr(jr,"process",lambda *args,**kwargs: (_ for _ in ()).throw(RuntimeError("synthetic collector failure")))
    with pytest.raises(RuntimeError,match="synthetic collector failure"):
        jr.main(["--replay",str(source),"--persist","--db-path",str(database),"--output-dir",str(tmp_path/"out")])
    assert db.status(database)["run_status_counts"]=={"failed":1}


def test_cli_rejects_incompatible_database_options():
    with pytest.raises(SystemExit): jr.main(["--db-init","--db-status"])
    with pytest.raises(SystemExit): jr.main(["--db-status","--gmail"])
    with pytest.raises(SystemExit): jr.main(["--history-limit","2"])


def test_replay_with_gmail_fixtures_persists_without_gws(tmp_path,monkeypatch):
    source=tmp_path/"input"; replay_input(source)
    fixture_dir=Path(__file__).parent/"fixtures"/"gmail"
    database=tmp_path/"history.sqlite3"
    db.initialize(database)
    import job_radar_gmail as gmail
    monkeypatch.setattr(gmail,"gws_call",lambda *a,**k: (_ for _ in ()).throw(AssertionError("GWS invoked")))
    assert jr.main(["--replay",str(source),"--gmail-fixtures",str(fixture_dir),"--persist","--db-path",str(database),"--output-dir",str(tmp_path/"out")])==0


def test_gmail_source_observation_is_idempotent_without_vacancy_identity(tmp_path):
    database=tmp_path/"observations.sqlite3"
    db.initialize(database)
    first={"title":"Backend Developer","company":None,"location":None,"description":None,
           "original_job_url":None,"vacancy_id":None,"discovery_channel":"gmail",
           "originating_platform":"jobstreet","gmail_card_validated":True,
           "source_ids":["gmail:jobstreet"],"source_observation_id":"a"*64,
           "vacancy_status":"potential vacancy requiring verification",
           "recommendation_category":"Requires verification"}
    one=persist(database,[first],mode="live")
    two=persist(database,[first],mode="live")
    assert one["new"]==1
    assert two["unchanged"]==1 and two["new"]==0
    assert one["outcomes"][0]["vacancy_id"]==two["outcomes"][0]["vacancy_id"]


def test_distinct_gmail_observations_do_not_merge_on_title_alone(tmp_path):
    database=tmp_path/"observations.sqlite3"
    db.initialize(database)
    base={"title":"Backend Developer","company":None,"location":None,"description":None,
          "original_job_url":None,"vacancy_id":None,"discovery_channel":"gmail",
          "originating_platform":"jobstreet","gmail_card_validated":True,
          "source_ids":["gmail:jobstreet"],"vacancy_status":"individual vacancy",
          "recommendation_category":"Requires verification"}
    first={**base,"source_observation_id":"b"*64}
    second={**base,"source_observation_id":"c"*64}
    result=persist(database,[first,second],mode="live")
    assert result["new"]==2
    assert len({item["vacancy_id"] for item in result["outcomes"]})==2


def test_identical_sanitized_replay_uses_replay_only_identity(tmp_path):
    database=tmp_path/"observations.sqlite3"
    db.initialize(database)
    record=job(title="Unresolved Synthetic Engineer",external=None,url=None,description=None)
    first=persist(database,[record],mode="offline replay")
    second=persist(database,[record],mode="offline replay")
    assert first["new"]==1 and second["unchanged"]==1
    connection=db.connect(database,create=False)
    try:
        namespaces={row[0] for row in connection.execute("SELECT identity_namespace FROM vacancy_sources")}
    finally: connection.close()
    assert "observation:offline-replay:v1" in namespaces
    assert not any(namespace.startswith("gmail:") for namespace in namespaces)
    assert db.status(database)["vacancies"]>=1
