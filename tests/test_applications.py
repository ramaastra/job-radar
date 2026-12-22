import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import job_radar as jr
import job_radar_db as db


def database(tmp_path):
    path=tmp_path/"local"/"history.sqlite3"
    db.initialize(path)
    return path


def discovered_job(*, title="Backend Developer", url="https://jobs.example/v/123", source="himalayas"):
    return {"title":title,"company":"Example Systems","location":"Jakarta, Indonesia",
            "description":"Build and maintain reliable backend software for internal users.",
            "original_job_url":url,"vacancy_id":None,"source_ids":[source],"source":[source],
            "vacancy_status":"individual vacancy","recommendation_category":"Requires verification"}


def add_discovered(path, item=None):
    item=item or discovered_job()
    run=db.begin_run(path,mode="offline replay",started_at=db.utc_now(),output_directory="/tmp/synthetic")
    return db.persist_run(path,run,[item],completed_at=db.utc_now(),mode="offline replay",metrics={},errors=[],output_directory="/tmp/synthetic")


def test_manual_title_only_entry_is_local_and_defaults_to_unreviewed(tmp_path):
    path=database(tmp_path)
    result=db.add_manual_vacancy(path,title="Referral Software Engineer",source="referral")
    vacancy=db.get_vacancy(path,result["vacancy_id"])
    assert result["created"] is True
    assert vacancy["title"]=="Referral Software Engineer"
    assert vacancy["employer"] is None and vacancy["location"] is None and vacancy["canonical_url"] is None
    assert vacancy["review_status"]=="unreviewed" and vacancy["disposition"]=="Unknown"
    assert vacancy["sources"]=="manual:referral"
    assert db.status(path)["discovery_runs"]==0


def test_manual_url_is_sanitized_reuses_exact_discovered_identity_and_keeps_provenance(tmp_path):
    path=database(tmp_path)
    first=add_discovered(path,discovered_job(url="https://jobs.example/v/123?utm_source=personal&job_id=abc"))
    vacancy_id=first["outcomes"][0]["vacancy_id"]
    result=db.add_manual_vacancy(path,title="Personal copy",url="https://jobs.example/v/123?utm_source=other&job_id=abc",source="threads")
    assert result["created"] is False and result["vacancy_id"]==vacancy_id
    assert result["possible_identity_conflict"] is True
    vacancy=db.get_vacancy(path,vacancy_id)
    assert vacancy["title"]=="Backend Developer"
    assert vacancy["canonical_url"]=="https://jobs.example/v/123?job_id=abc"
    assert "manual:threads" in vacancy["sources"] and "himalayas" in vacancy["sources"]
    assert db.status(path)["discovery_runs"]==1


def test_manual_entries_with_same_title_but_ambiguous_identity_stay_separate(tmp_path):
    path=database(tmp_path)
    first=db.add_manual_vacancy(path,title="Backend Developer",source="threads")
    second=db.add_manual_vacancy(path,title="Backend Developer",source="threads")
    assert first["created"] and second["created"]
    assert first["vacancy_id"]!=second["vacancy_id"]


def test_manual_url_validation_and_metadata_correction_preserve_application_links(tmp_path):
    path=database(tmp_path)
    with pytest.raises(db.DatabaseError,match=r"HTTP\(S\)"):
        db.add_manual_vacancy(path,title="Unsafe",url="javascript:alert(1)")
    added=db.add_manual_vacancy(path,title="Unknown Role",source="linkedin-post")
    app=db.create_application(path,added["vacancy_id"])
    updated=db.edit_vacancy(path,added["vacancy_id"],title="Backend Developer",employer="Example Co",location="Jakarta, Indonesia",url="https://example.com/jobs/1")
    assert updated["title"]=="Backend Developer" and updated["employer"]=="Example Co"
    assert updated["applications"][0]["id"]==app["id"]
    assert updated["sources"]=="manual:linkedin-post"


def test_review_history_note_only_and_automated_classification_are_separate(tmp_path):
    path=database(tmp_path)
    vacancy_id=add_discovered(path)["outcomes"][0]["vacancy_id"]
    assert db.get_vacancy(path,vacancy_id)["review_status"]=="unreviewed"
    assert db.add_review_event(path,vacancy_id,review_status="shortlisted",note="Check team") == "shortlisted"
    assert db.add_review_event(path,vacancy_id,note="Review the role details") == "shortlisted"
    vacancy=db.get_vacancy(path,vacancy_id)
    assert vacancy["review_status"]=="shortlisted"
    assert [item["review_status"] for item in vacancy["review_history"]]==["shortlisted",None]
    assert vacancy["disposition"]=="Requires verification"
    with pytest.raises(db.DatabaseError,match="Invalid review status"):
        db.add_review_event(path,vacancy_id,review_status="applied")


def test_application_create_submission_date_duplicate_and_reapplication(tmp_path):
    path=database(tmp_path)
    vacancy_id=add_discovered(path)["outcomes"][0]["vacancy_id"]
    preparing=db.create_application(path,vacancy_id,channel="jobstreet",cv_reference="local/cv-v4.pdf")
    assert preparing["created"] and preparing["status"]=="preparing"
    duplicate=db.create_application(path,vacancy_id,status="applied")
    assert not duplicate["created"] and duplicate["id"]==preparing["id"]
    app=db.update_application(path,preparing["id"],status="applied",submitted_at="2025-08-12")
    assert app["submitted_at"]=="2025-08-12"
    assert any(event["event_type"]=="submission_recorded" for event in app["events"])
    db.update_application(path,app["id"],status="rejected")
    assert db.create_application(path,vacancy_id)["reapply_required"] is True
    second=db.create_application(path,vacancy_id,status="preparing",reapply=True)
    assert second["created"] and second["id"]!=app["id"]
    assert len(db.get_vacancy(path,vacancy_id)["applications"])==2


def test_application_status_non_linear_terminal_correction_and_reopen(tmp_path):
    path=database(tmp_path)
    vacancy_id=add_discovered(path)["outcomes"][0]["vacancy_id"]
    app=db.create_application(path,vacancy_id,status="screening")
    app=db.update_application(path,app["id"],status="assessment")
    app=db.update_application(path,app["id"],status="interview")
    assert app["status"]=="interview"
    before=len([event for event in app["events"] if event["event_type"]=="status_changed"])
    db.update_application(path,app["id"],status="interview")
    assert len([event for event in db.get_application(path,app["id"])["events"] if event["event_type"]=="status_changed"])==before
    db.update_application(path,app["id"],status="rejected")
    with pytest.raises(db.DatabaseError,match="Reopening"):
        db.update_application(path,app["id"],status="screening")
    reopened=db.update_application(path,app["id"],status="screening",reopen=True)
    assert reopened["status"]=="screening"
    assert any(event["event_type"]=="status_reopened" for event in reopened["events"])
    corrected=db.update_application(path,app["id"],status="accepted",correct_status=True)
    assert corrected["status"]=="accepted"


def test_application_notes_metadata_and_followup_events(tmp_path):
    path=database(tmp_path)
    vacancy_id=add_discovered(path)["outcomes"][0]["vacancy_id"]
    app=db.create_application(path,vacancy_id,status="screening")
    app=db.update_application(path,app["id"],channel="email",application_url="https://example.com/apply?utm_source=private",cv_reference="/local/cv.pdf",cover_letter_reference="https://docs.example/letter",follow_up_date="2026-12-21")
    assert app["application_url"]=="https://example.com/apply"
    assert app["cv_reference"]=="/local/cv.pdf" and app["cover_letter_reference"]=="https://docs.example/letter"
    app=db.update_application(path,app["id"],note="Recruiter requested availability")
    assert app["status"]=="screening" and app["events"][-1]["note"]=="Recruiter requested availability"
    today=db.list_followups(path,today="2026-12-21")
    assert today[0]["follow_up_bucket"]=="today"
    assert db.list_followups(path,today="2026-12-22",due=True)[0]["follow_up_bucket"]=="overdue"
    assert db.list_followups(path,today="2026-12-20",due=True)==[]
    assert db.update_application(path,app["id"],clear_follow_up=True)["next_follow_up_at"] is None
    assert db.get_application(path,app["id"])["events"][-1]["event_type"]=="follow_up_cleared"


def test_document_references_are_local_strings_and_safe_urls_are_normalized(tmp_path):
    path=database(tmp_path)
    vacancy_id=db.add_manual_vacancy(path,title="Synthetic Docs Engineer")["vacancy_id"]
    created=db.create_application(path,vacancy_id,cv_reference="/private/cv.pdf",cover_letter_reference="https://docs.google.com/document/d/synthetic/edit?authuser=private")
    app=db.get_application(path,created["id"])
    assert app["cv_reference"]=="/private/cv.pdf"
    assert app["cover_letter_reference"]=="https://docs.google.com/document/d/synthetic/edit"
    with pytest.raises(db.DatabaseError,match="unsupported URL scheme"):
        db.update_application(path,created["id"],cv_reference="javascript:alert(1)")


def test_local_tracking_commands_do_not_call_collectors_and_read_data(tmp_path,monkeypatch,capsys):
    path=database(tmp_path)
    def no_collect(*args,**kwargs): raise AssertionError("collector invoked")
    monkeypatch.setattr(jr,"collect",no_collect);monkeypatch.setattr(jr,"collect_with_ats",no_collect)
    assert jr.main(["--add-vacancy","--title","Thread Engineer","--manual-source","threads","--db-path",str(path)])==0
    assert jr.main(["--vacancies","--review-status","unreviewed","--db-path",str(path)])==0
    assert jr.main(["--review","1","shortlisted","--note","Review this","--db-path",str(path)])==0
    assert jr.main(["--note","1","Independent note","--db-path",str(path)])==0
    assert jr.main(["--vacancy","1","--db-path",str(path)])==0
    assert jr.main(["--apply","1","--application-status","preparing","--db-path",str(path)])==0
    assert jr.main(["--update-application","1","applied","--channel","email","--submitted-at","2025-08-12","--cv-reference","synthetic/cv.pdf","--db-path",str(path)])==0
    assert jr.main(["--update-application","1","screening","--follow-up-date","2026-12-21","--note","Candidate asked to follow up","--db-path",str(path)])==0
    assert jr.main(["--application-note","1","Recruiter replied","--db-path",str(path)])==0
    assert jr.main(["--applications","--active","--db-path",str(path)])==0
    assert jr.main(["--application","1","--db-path",str(path)])==0
    assert jr.main(["--follow-ups","--db-path",str(path)])==0
    assert "Local application #1" in capsys.readouterr().out


def test_local_cli_rejects_live_and_discovery_combinations_before_writes(tmp_path):
    path=database(tmp_path)
    with pytest.raises(SystemExit): jr.main(["--live","--add-vacancy","--title","Nope","--db-path",str(path)])
    with pytest.raises(SystemExit): jr.main(["--add-vacancy","--title","Nope","--replay","missing","--db-path",str(path)])
    assert db.status(path)["vacancies"]==0


def test_application_creation_rolls_back_if_initial_event_fails(tmp_path,monkeypatch):
    path=database(tmp_path)
    vacancy_id=db.add_manual_vacancy(path,title="Synthetic",source="threads")["vacancy_id"]
    monkeypatch.setattr(db,"_event",lambda *args,**kwargs: (_ for _ in ()).throw(RuntimeError("synthetic event failure")))
    with pytest.raises(RuntimeError): db.create_application(path,vacancy_id)
    assert db.list_applications(path)==[]


def test_discovery_replay_preserves_review_and_application_state(tmp_path):
    path=database(tmp_path)
    input_dir=tmp_path/"input";input_dir.mkdir()
    result=[{"query_source_id":"general","response":{"web":{"results":[{"title":"Backend Developer","url":"https://id.indeed.com/viewjob?jk=synthetic12345","description":"Build and maintain backend APIs with a detailed synthetic description of responsibilities and skills."}]}}}]
    (input_dir/"brave.json").write_text(json.dumps(result));(input_dir/"himalayas.json").write_text("[]\n")
    output=tmp_path/"first"
    assert jr.main(["--offline","--replay",str(input_dir),"--persist","--db-path",str(path),"--output-dir",str(output)])==0
    vacancy_id=int(json.loads((output/"jobs.json").read_text())[0]["persistent_vacancy_id"])
    db.add_review_event(path,vacancy_id,review_status="shortlisted",note="Synthetic review")
    app=db.create_application(path,vacancy_id,status="screening")
    db.update_application(path,app["id"],channel="email",application_url="https://example.test/application/123",submitted_at="2026-12-20",cv_reference="synthetic/cv.pdf",cover_letter_reference="synthetic/letter.pdf",follow_up_date="2026-12-30",note="Synthetic application note")
    before=len(app and db.get_application(path,app["id"])["events"])
    assert jr.main(["--offline","--replay",str(input_dir),"--persist","--db-path",str(path),"--output-dir",str(tmp_path/"again")])==0
    vacancy=db.get_vacancy(path,vacancy_id);application=db.get_application(path,app["id"])
    assert vacancy["review_status"]=="shortlisted"
    assert application["status"]=="screening" and len(application["events"])==before
    assert application["channel"]=="email" and application["application_url"]=="https://example.test/application/123"
    assert application["submitted_at"]=="2026-12-20" and application["cv_reference"]=="synthetic/cv.pdf"
    assert application["cover_letter_reference"]=="synthetic/letter.pdf" and application["next_follow_up_at"]=="2026-12-30"
    assert any(event["note"]=="Synthetic application note" for event in application["events"])
    assert any(event["note"]=="Synthetic review" for event in vacancy["review_history"])
    report=(tmp_path/"again"/"report.md").read_text()
    assert "Personal review: shortlisted" in report and "Application progress: #1 screening" in report


def test_terminal_applications_are_hidden_from_active_and_due_lists(tmp_path):
    path=database(tmp_path)
    vacancy_id=db.add_manual_vacancy(path,title="Synthetic Engineer")["vacancy_id"]
    app=db.create_application(path,vacancy_id,status="rejected",follow_up_date="2020-01-01")
    assert db.list_applications(path,active=True)==[]
    assert db.list_followups(path,today="2026-12-21",due=True)==[]
    assert db.list_followups(path,today="2026-12-21",due=True,include_terminal=True)[0]["follow_up_bucket"]=="overdue"


def test_application_applied_now_uses_configured_timezone(tmp_path):
    path=database(tmp_path)
    vacancy_id=db.add_manual_vacancy(path,title="Synthetic Engineer")["vacancy_id"]
    created=db.create_application(path,vacancy_id,status="applied",timezone_name="Asia/Makassar")
    app=db.get_application(path,created["id"])
    expected=datetime.now(ZoneInfo("Asia/Makassar")).date().isoformat()
    assert app["submitted_at"]==expected

