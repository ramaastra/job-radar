import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
import job_radar as jr
import job_radar_db as db
import job_radar_review as review


def _persist(path, jobs, output):
    run=db.begin_run(path,mode="offline replay",started_at="2026-12-20T00:00:00+00:00",output_directory=output)
    result=db.persist_run(path,run,jobs,completed_at="2026-12-20T00:01:00+00:00",mode="offline replay",metrics={},errors=[],output_directory=output)
    for item in jobs:
        outcome=next(x for x in result["outcomes"] if x["index"]==jobs.index(item))
        item["persistent_vacancy_id"]=outcome["vacancy_id"]
    return result


def test_daily_review_distinguishes_relevant_other_and_unknown_verification(tmp_path):
    path=tmp_path/"review.sqlite3"; db.initialize(path)
    out=tmp_path/"prior"; out.mkdir()
    rows=[
      {"title":"Backend role","company":"A","location":"Jakarta","source":["synthetic"],"source_ids":["synthetic"],"recommendation_category":"Requires verification","relevant_vacancy":True,"vacancy_status":"individual vacancy"},
      {"title":"Payroll role","company":"B","location":"Bandung","source":["synthetic"],"source_ids":["synthetic"],"recommendation_category":"Requires verification","relevant_vacancy":False,"vacancy_status":"individual vacancy"},
      {"title":"Data role","company":"C","location":"Indonesia","source":["synthetic"],"source_ids":["synthetic"],"recommendation_category":"Requires verification","vacancy_status":"individual vacancy"},
      {"title":"Stretch role","source":["synthetic"],"source_ids":["synthetic"],"recommendation_category":"Stretch opportunity","relevant_vacancy":True,"vacancy_status":"individual vacancy"},
      {"title":"Excluded role","source":["synthetic"],"source_ids":["synthetic"],"recommendation_category":"Excluded","relevant_vacancy":False,"vacancy_status":"individual vacancy"},
    ]
    result=_persist(path,rows,str(out))
    saved=[]
    for j,item in zip(rows,result["outcomes"]):
        saved.append({"persistent_vacancy_id":item["vacancy_id"],"relevant_vacancy":j.get("relevant_vacancy"),"verification_requirements":["synthetic check"],"relevance_score":20})
    (out/"jobs.json").write_text(json.dumps(saved))
    db.add_manual_vacancy(path,title="Manual referral without classification",source="referral")
    snapshot=review.build_report(path,window_days=30,limit=20,as_of=datetime(2026,12,22,tzinfo=timezone.utc))
    counts=snapshot["baseline_classification_counts"]
    assert counts=={"recommended":0,"stretch":1,"relevant_verification":1,"other_verification":1,"relevance_unknown":1,"excluded":1,"unclassified":1,"total":6}
    assert sum(counts[k] for k in ("recommended","stretch","relevant_verification","other_verification","relevance_unknown","excluded","unclassified"))==counts["total"]
    assert snapshot["eligible_actionable_records"]==2
    assert snapshot["other_verification_records_not_actionable"]==1
    assert snapshot["unknown_relevance_records_not_actionable"]==1
    assert "Relevant verification leads | 1" in review.render_markdown(snapshot)


def test_higher_priority_stretch_categories_fill_limit_before_verification(tmp_path):
    path=tmp_path/"priority.sqlite3"; db.initialize(path)
    out=tmp_path/"prior"; out.mkdir()
    rows=[]
    for i,category in enumerate(("Stretch opportunity","Stretch opportunity","Requires verification","Requires verification")):
        rows.append({"title":f"Role {i}","company":"Synthetic","location":"Indonesia","source":["fixture"],"source_ids":["fixture"],
          "recommendation_category":category,"relevant_vacancy":category=="Requires verification","vacancy_status":"individual vacancy"})
    result=_persist(path,rows,str(out))
    saved=[{"persistent_vacancy_id":x["vacancy_id"],"relevant_vacancy":j["relevant_vacancy"]} for j,x in zip(rows,result["outcomes"])]
    (out/"jobs.json").write_text(json.dumps(saved))
    report=review.build_report(path,limit=3,window_days=30,as_of=datetime(2026,12,22,tzinfo=timezone.utc))
    assert [x["category"] for x in report["entries"]]==["Stretch opportunity","Stretch opportunity","Relevant verification"]
    assert report["omitted_by_category"]=={"Recommended":0,"Stretch opportunity":0,"Relevant verification":1}


def test_markdown_escapes_untrusted_vacancy_text():
    assert "![remote]" not in review._md("![remote](https://example.invalid/pixel)")


def test_url_export_keeps_valid_public_ids_and_uuids_but_removes_tracking_and_rejects_unsafe_urls():
    assert review._safe_export_url("https://www.linkedin.com/comm/jobs/view/4488176639/")=="https://www.linkedin.com/comm/jobs/view/4488176639"
    assert review._safe_export_url("https://himalayas.app/companies/bjak/jobs/full-stack-engineer-7474907005").endswith("7474907005")
    assert review._safe_export_url("https://jobs.lever.co/example/123e4567-e89b-42d3-a456-426614174000")
    assert review._safe_export_url("https://id.indeed.com/rc/clk/dl?jk=abc12345&trackingId=personal") == "https://id.indeed.com/rc/clk/dl?jk=abc12345"
    assert review._safe_export_url("https://jobs.example/role/abcdef0123456789abcdef0123456789") is None
    assert review._safe_export_url("https://user:pass@jobs.example/role/backend") is None
    assert review._safe_export_url("javascript:alert(1)") is None
    assert review._safe_export_text("Call +62 812 3456 7890") == "Call [contact redacted]"


def test_salary_export_preserves_currency_ranges_and_periods_but_redacts_contacts():
    assert review._safe_salary("IDR 15.000.000 - 25.000.000 per month") == "IDR 15.000.000 - 25.000.000 per month"
    assert review._safe_salary("USD 80,000-120,000 per year") == "USD 80,000-120,000 per year"
    assert review._safe_salary("80,000–120,000 USD / year") == "80,000–120,000 USD / year"
    assert review._safe_salary("$80,000 – $120,000 annually") == "$80,000 – $120,000 annually"
    assert review._safe_salary("IDR 15.000.000 monthly; contact +62 812 3456 7890") == "IDR 15.000.000 monthly; contact [contact redacted]"
    assert review._safe_salary("Salary USD 80,000,000; recruiter +1 (415) 555-0198") == "Salary USD 80,000,000; recruiter [contact redacted]"
    assert review._safe_salary("Call +62 812 3456 7890 about compensation") == "Call [contact redacted] about compensation"


def test_omitted_and_backlog_exports_preserve_safe_urls_and_hints_omit_eligibility(tmp_path):
    path=tmp_path/"omitted-links.sqlite3";db.initialize(path)
    out=tmp_path/"prior";out.mkdir()
    rows=[
      {"title":"DoiT Platform Engineer","company":"DoiT","location":"Jakarta, Indonesia","description":"Synthetic evidence.",
       "source":["greenhouse"],"source_ids":["greenhouse"],"vacancy_id":"doit-118","vacancy_status":"individual vacancy",
       "original_job_url":"https://boards.greenhouse.io/doit/jobs/12345678","recommendation_category":"Stretch opportunity","relevant_vacancy":True},
      {"title":"Unavailable Backend Role","company":"Example Co","location":"Singapore","source":["himalayas"],"source_ids":["himalayas"],
       "vacancy_id":"no-link","vacancy_status":"individual vacancy","original_job_url":"https://jobs.example/track/personal-token",
       "recommendation_category":"Stretch opportunity","relevant_vacancy":True,"relevance_score":99},
      {"title":"Opaque Remote Role","company":"Example Co","location":"Remote","source":["himalayas"],"source_ids":["himalayas"],
       "vacancy_id":"opaque-link","vacancy_status":"individual vacancy","original_job_url":"https://jobs.example/redirect/session-token",
       "recommendation_category":"Stretch opportunity","relevant_vacancy":True,"relevance_score":80},
    ]
    _persist(path,rows,str(out))
    report=review.build_report(path,window_days=30,limit=1,as_of=datetime.now(timezone.utc))
    omitted={x["title"]:x for x in report["omitted_entries"]}
    assert omitted["DoiT Platform Engineer"]["url"]=="https://boards.greenhouse.io/doit/jobs/12345678"
    assert omitted["Opaque Remote Role"]["url"] is None
    assert omitted["Opaque Remote Role"]["manual_search_hint"]=="Search: Opaque Remote Role · Example Co · Remote · himalayas"
    unavailable=report["entries"][0]
    assert unavailable["title"]=="Unavailable Backend Role" and unavailable["url"] is None
    assert unavailable["manual_search_hint"]=="Search: Unavailable Backend Role · Example Co · Singapore · himalayas"
    markdown=review.render_markdown(report)
    assert "<https://boards.greenhouse.io/doit/jobs/12345678>" in markdown
    assert "Search: Opaque Remote Role · Example Co · Remote · himalayas" in markdown
    assert "Search: Unavailable Backend Role · Example Co · Singapore · himalayas" in markdown
    assert "explicitly eligible from Indonesia" not in review._search_hint({"record":{"title":"Old role","company":"Example Co","location":"Jakarta","source":["himalayas"]}})
    hint=review._search_hint({"record":{"title":"Old role","company":"Example Co","location":"Multi-country location list; Indonesia is named; eligibility: conflicting evidence"}})
    assert hint=="Search: Old role · Example Co · Multi-country locations (Indonesia named)"
    assert review._safe_export_url("https://boards.greenhouse.io/doit/jobs/12345678") == "https://boards.greenhouse.io/doit/jobs/12345678"


def test_report_exports_url_counts_search_hints_qualification_evidence_and_no_partial_urls(tmp_path):
    path=tmp_path/"qualifications.sqlite3";db.initialize(path)
    out=tmp_path/"saved";out.mkdir()
    rows=[]
    for i in range(3):
        rows.append({"title":f"Backend vacancy {i}","company":"Example Employer","location":"Jakarta, Indonesia",
          "description":"Build production backend services with Python and PostgreSQL. Minimum 3 years experience required. "+("Detailed role scope. "*45),
          "source":["himalayas"],"source_ids":["himalayas"],"vacancy_id":f"qual-{i}","vacancy_status":"individual vacancy",
          "original_job_url":"https://www.linkedin.com/comm/jobs/view/4488176639" if i==0 else "https://jobs.example/track/personal-token" if i==1 else None,
          "recommendation_category":"Stretch opportunity","relevant_vacancy":True,"qualification_requirements":[
            {"technology":"Python","level":"mandatory"},{"technology":"PostgreSQL","level":"preferred"}],
          "experience_requirement":{"minimum_years":3,"type":"mandatory"},"seniority":"Mid-level","seniority_status":"mid_level",
          "employment_type":"Full Time","work_arrangement":"Remote","indonesia_eligibility":"remote and explicitly eligible from Indonesia",
          "salary":"IDR 20,000,000","relevance_score":70,"information_confidence":80,
          "scoring_reasons":["mandatory technologies identified: python","preferred technology requirements: candidate-private value"],
          "verification_requirements":["verify schedule"]})
    result=_persist(path,rows,str(out))
    summary=review.build_report(path,window_days=30,limit=1,as_of=datetime(2026,12,22,tzinfo=timezone.utc))
    first=summary["entries"][0]
    assert first["url"]=="https://www.linkedin.com/comm/jobs/view/4488176639"
    assert first["description_truncated"] and first["description_excerpt"].endswith("…")
    assert first["required_technologies"]==["Python"] and first["preferred_technologies"]==["PostgreSQL"]
    assert first["experience_requirement"]=={"minimum_years":3,"type":"mandatory"}
    assert first["seniority"]=="Mid-level" and first["employment_type"]=="Full Time" and first["work_arrangement"]=="Remote"
    assert first["salary"]=="IDR 20,000,000"
    assert all("candidate-private" not in json.dumps(x) for x in summary["entries"])
    assert all(x["manual_search_hint"] for x in summary["omitted_entries"])
    assert summary["url_export_counts"]=={"valid_intact":1,"unavailable":0,"unsafe_suppressed":0,"corrupted_by_sanitization":0}
    omitted=summary["omitted_entries"]
    assert all(x["url"] is None for x in omitted)
    assert all("track" not in str(x["manual_search_hint"]).casefold() for x in omitted)


def test_historical_linkedin_badges_are_suppressed_and_only_supported_location_pairs_are_split(tmp_path):
    path=tmp_path/"historical-linkedin.sqlite3";db.initialize(path)
    rows=[]
    for i,location in enumerate(("Traveloka · Jakarta Metropolitan Area","MSBU Konsultan · Jakarta, Indonesia (On-site)","Jakarta Metropolitan Area")):
        rows.append({"title":f"Synthetic LinkedIn role {i}","company":"Actively recruiting","location":location,
          "description":"Synthetic role evidence for display-only historical correction.","source":["gmail:linkedin"],"source_ids":["gmail:linkedin"],
          "vacancy_id":f"linkedin-display-{i}","vacancy_status":"individual vacancy","recommendation_category":"Requires verification","relevant_vacancy":True})
    out=tmp_path/"prior";out.mkdir();_persist(path,rows,str(out))
    report=review.build_report(path,window_days=30,limit=10,as_of=datetime(2026,12,22,tzinfo=timezone.utc))
    by_title={x["title"]:x for x in report["entries"]}
    assert by_title["Synthetic LinkedIn role 0"]["employer"]=="Traveloka"
    assert by_title["Synthetic LinkedIn role 0"]["location"]=="Jakarta Metropolitan Area"
    assert by_title["Synthetic LinkedIn role 1"]["employer"]=="MSBU Konsultan"
    assert by_title["Synthetic LinkedIn role 1"]["location"]=="Jakarta, Indonesia (On-site)"
    assert by_title["Synthetic LinkedIn role 2"]["employer"]=="Unknown employer"


def test_historical_gmail_location_prefix_is_removed_only_when_it_matches_validated_employer(tmp_path):
    path=tmp_path/"historical-location.sqlite3";db.initialize(path);out=tmp_path/"prior";out.mkdir()
    rows=[{"title":"Synthetic ATM Engineer","company":"Example Employer","location":"Example Employer - Jakarta",
      "source":["gmail:indeed_digest"],"source_ids":["gmail:indeed_digest"],"vacancy_id":"historical-prefix",
      "vacancy_status":"individual vacancy","recommendation_category":"Requires verification","relevant_vacancy":True}]
    _persist(path,rows,str(out))
    report=review.build_report(path,window_days=30,as_of=datetime(2026,12,22,tzinfo=timezone.utc))
    assert report["entries"][0]["employer"]=="Example Employer"
    assert report["entries"][0]["location"]=="Jakarta"


def test_latest_run_summary_and_preparing_applications_are_local_and_sanitized(tmp_path):
    path=tmp_path/"operations.sqlite3";db.initialize(path)
    out=tmp_path/"saved";out.mkdir()
    result=_persist(path,[{"title":"Preparing vacancy","company":"Synthetic Employer","source":["synthetic"],"source_ids":["synthetic"],"vacancy_status":"individual vacancy","recommendation_category":"Requires verification","relevant_vacancy":True}],str(out))
    vacancy=result["outcomes"][0]["vacancy_id"]
    db.create_application(path,vacancy,status="preparing")
    summary=review.build_report(path,as_of=datetime(2026,12,22,tzinfo=timezone.utc))
    assert len(summary["preparing_applications"])==1
    assert summary["preparing_applications"][0]["next_follow_up_at"] is None
    assert summary["latest_discovery_run"]["status"]=="succeeded"
    markdown=review.render_markdown(summary)
    assert markdown.index("## Application follow-ups")<markdown.index("## Preparing applications")<markdown.index("## Recent opportunity overview")
    assert review.render_markdown(summary)==markdown


def test_long_country_list_is_summarized_without_claiming_conflicting_indonesia_eligibility(tmp_path):
    path=tmp_path/"wide-geo.sqlite3";db.initialize(path);out=tmp_path/"prior";out.mkdir()
    countries="Indonesia, China, Japan, Australia, Singapore, Malaysia, Thailand, Vietnam, Philippines, India, Pakistan, Nepal, Bhutan, Bangladesh, Sri Lanka"
    row={"title":"Backend Engineer (China)","company":"Synthetic Employer","location":countries,"description":"Synthetic public role description.",
      "source":["himalayas"],"source_ids":["himalayas"],"vacancy_id":"geo-conflict","vacancy_status":"individual vacancy",
      "recommendation_category":"Requires verification","relevant_vacancy":True,
      "indonesia_eligibility":"remote and explicitly eligible from Indonesia",
      "verification_requirements":["verify title location China against structured Indonesia eligibility"]}
    _persist(path,[row],str(out))
    item=review.build_report(path,window_days=30,as_of=datetime(2026,12,22,tzinfo=timezone.utc))["entries"][0]
    assert item["location"].startswith("Multi-country location list; Indonesia is named")
    assert item["geographic_eligibility"]=="Conflicting location evidence; verify eligibility"
    assert countries==item["location_evidence"]


def test_daily_review_does_not_depend_on_historical_report_artifacts(tmp_path):
    path=tmp_path/"missing-report.sqlite3"; db.initialize(path)
    out=tmp_path/"historical"; out.mkdir()
    rows=[{"title":f"Verification {i}","company":"Synthetic","location":"Indonesia","source":["fixture"],"source_ids":["fixture"],
      "recommendation_category":"Requires verification","relevant_vacancy":i==0,"vacancy_status":"individual vacancy"} for i in range(3)]
    result=_persist(path,rows,str(out))
    (out/"jobs.json").write_text(json.dumps([{"persistent_vacancy_id":x["vacancy_id"],"relevant_vacancy":j["relevant_vacancy"]} for j,x in zip(rows,result["outcomes"])]))
    before=review.build_report(path,limit=30,window_days=30,as_of=datetime(2026,12,22,tzinfo=timezone.utc))
    (out/"jobs.json").unlink()
    after=review.build_report(path,limit=30,window_days=30,as_of=datetime(2026,12,22,tzinfo=timezone.utc))
    assert before["baseline_classification_counts"]["relevant_verification"]==1
    assert after["baseline_classification_counts"]==before["baseline_classification_counts"]
    assert [x["vacancy_id"] for x in after["entries"]]==[x["vacancy_id"] for x in before["entries"]]


def test_report_shows_preparing_application_followups_and_redacts_private_data(tmp_path):
    path=tmp_path/"private.sqlite3"; db.initialize(path)
    vacancy=db.add_manual_vacancy(path,title="Support role for recruiter jane@example.invalid",employer="Example Co",source="referral")
    app=db.create_application(path,vacancy["vacancy_id"],status="preparing",follow_up_date="2026-12-23",cv_reference="/home/private/cv-secret.pdf",cover_letter_reference="https://docs.google.com/document/d/private-secret/edit")
    db.update_application(path,app["id"],note="Recruiter phone +62 812 3456 7890; private note")
    report=review.build_report(path,as_of=datetime(2026,12,22,17,30,tzinfo=timezone.utc),timezone_name="Asia/Makassar")
    markdown=review.render_markdown(report)
    payload=json.dumps(report)
    assert report["follow_up_counts"]=={"overdue":0,"today":1,"upcoming":0}
    assert report["follow_ups"][0]["status"]=="preparing"
    assert "due today: 1" in markdown and "preparing" in markdown
    for secret in ("jane@example.invalid","+62 812 3456 7890","/home/private","cv-secret.pdf","private-secret","private note",str(path.resolve())):
        assert secret not in payload and secret not in markdown
    assert "database_path" not in report
    canonical=db.canonicalize_url("https://jobs.example/role/22?job_id=22&token=personal-secret&utm_source=private")
    assert canonical=="https://jobs.example/role/22?job_id=22"
    assert "personal-secret" not in canonical


def test_followup_calendar_boundaries_and_terminal_application_exclusion(tmp_path):
    path=tmp_path/"followups.sqlite3"; db.initialize(path)
    for i,(status,due) in enumerate((("preparing","2026-12-22"),("applied","2026-12-23"),("interview","2026-12-24"),("rejected","2026-12-23"))):
        vacancy=db.add_manual_vacancy(path,title=f"Role {i}",source="synthetic")
        db.create_application(path,vacancy["vacancy_id"],status=status,follow_up_date=due)
    report=review.build_report(path,as_of=datetime(2026,12,22,17,30,tzinfo=timezone.utc),timezone_name="Asia/Makassar")
    assert report["follow_up_counts"]=={"overdue":1,"today":1,"upcoming":1}
    assert all(x["status"]!="rejected" for x in report["follow_ups"])


def test_skipped_archived_terminal_and_preparing_states_are_independent(tmp_path):
    path=tmp_path/"states.sqlite3"; db.initialize(path)
    out=tmp_path/"prior"; out.mkdir()
    rows=[{"title":f"Relevant role {i}","company":"Synthetic","location":"Jakarta","source":["fixture"],"source_ids":["fixture"],
      "recommendation_category":"Requires verification","relevant_vacancy":True,"vacancy_status":"individual vacancy"} for i in range(3)]
    result=_persist(path,rows,str(out))
    (out/"jobs.json").write_text(json.dumps([{"persistent_vacancy_id":x["vacancy_id"],"relevant_vacancy":True} for x in result["outcomes"]]))
    db.add_review_event(path,1,review_status="skipped")
    db.add_review_event(path,2,review_status="archived")
    db.create_application(path,2,status="rejected",follow_up_date="2026-12-23")
    db.create_application(path,3,status="preparing",follow_up_date="2026-12-23")
    hidden=review.build_report(path,window_days=30,limit=10,as_of=datetime(2026,12,22,tzinfo=timezone.utc))
    visible=review.build_report(path,window_days=30,limit=10,as_of=datetime(2026,12,22,tzinfo=timezone.utc),include_reviewed=True)
    assert hidden["filtered_records"]["reviewed"]==2
    assert len(hidden["entries"])==1 and hidden["entries"][0]["application_status"]=="preparing"
    assert len(visible["entries"])==2
    assert hidden["follow_ups"][0]["status"]=="preparing"


def test_replay_observation_is_labeled_and_output_write_failure_is_clean(tmp_path):
    path=tmp_path/"replay.sqlite3"; db.initialize(path)
    out=tmp_path/"replay-artifact"; out.mkdir()
    rows=[{"title":"Replay role","company":"Synthetic","location":"Indonesia","source":["fixture"],"source_ids":["fixture"],
      "recommendation_category":"Stretch opportunity","relevant_vacancy":True,"vacancy_status":"individual vacancy"}]
    result=_persist(path,rows,str(out))
    (out/"jobs.json").write_text(json.dumps([{"persistent_vacancy_id":result["outcomes"][0]["vacancy_id"],"relevant_vacancy":True}]))
    report=review.build_report(path,window_days=30,as_of=datetime(2026,12,22,tzinfo=timezone.utc))
    assert report["entries"][0]["last_observation_mode"]=="offline replay"
    bad_output=tmp_path/"not-a-directory"; bad_output.write_text("preserve")
    before=hashlib.sha256(path.read_bytes()).hexdigest()
    assert jr.main(["--offline","--daily-review","--db-path",str(path),"--output-dir",str(bad_output)])==1
    assert bad_output.read_text()=="preserve"
    assert hashlib.sha256(path.read_bytes()).hexdigest()==before


def test_daily_review_distinguishes_unchanged_and_meaningfully_updated_observations(tmp_path):
    path=tmp_path/"changes.sqlite3"; db.initialize(path)
    out=tmp_path/"reports"; out.mkdir()
    item={"title":"Backend Developer","company":"Synthetic","location":"Jakarta","description":"A synthetic software vacancy with stable identity and enough description to preserve exact matching across executions.",
      "source":["himalayas"],"source_ids":["himalayas"],"vacancy_id":"stable-1","recommendation_category":"Stretch opportunity","relevant_vacancy":True,"vacancy_status":"individual vacancy"}
    first=_persist(path,[dict(item)],str(out))
    vacancy_id=first["outcomes"][0]["vacancy_id"]
    for expected,description in (("unchanged",item["description"]),("updated",item["description"]+" Updated scope.")):
        current=dict(item,description=description)
        run=db.begin_run(path,mode="offline replay",started_at="2026-12-21T00:00:00+00:00",output_directory=str(out))
        result=db.persist_run(path,run,[current],completed_at="2026-12-21T00:01:00+00:00",mode="offline replay",metrics={},errors=[],output_directory=str(out))
        assert result["outcomes"][0]["change_type"]==expected
        (out/"jobs.json").write_text(json.dumps([{"persistent_vacancy_id":vacancy_id,"relevant_vacancy":True}]))
    report=review.build_report(path,window_days=30,as_of=datetime(2026,12,22,tzinfo=timezone.utc))
    assert report["entries"][0]["last_change_type"]=="updated"
    assert report["entries"][0]["last_observation_mode"]=="offline replay"


def test_lookback_window_includes_exact_local_boundary_and_counts_older_backlog(tmp_path):
    path=tmp_path/"window.sqlite3"; db.initialize(path)
    out=tmp_path/"prior"; out.mkdir()
    rows=[{"title":f"Role {i}","company":"Synthetic","location":"Indonesia","source":["fixture"],"source_ids":["fixture"],
      "recommendation_category":"Requires verification","relevant_vacancy":True,"vacancy_status":"individual vacancy"} for i in range(2)]
    result=_persist(path,rows,str(out))
    (out/"jobs.json").write_text(json.dumps([{"persistent_vacancy_id":x["vacancy_id"],"relevant_vacancy":True} for x in result["outcomes"]]))
    with db.connect(path,create=False) as connection:
        connection.execute("UPDATE vacancies SET last_seen_at=? WHERE id=?",("2026-12-15T17:30:00+00:00",result["outcomes"][0]["vacancy_id"]))
        connection.execute("UPDATE vacancies SET last_seen_at=? WHERE id=?",("2026-12-15T17:29:59+00:00",result["outcomes"][1]["vacancy_id"]))
    report=review.build_report(path,window_days=7,limit=10,as_of=datetime(2026,12,22,17,30,tzinfo=timezone.utc),timezone_name="Asia/Makassar")
    assert len(report["entries"])==1
    assert report["filtered_records"]["outside_window"]==0
    assert report["backlog_summary"]["total_eligible"]==1
    assert len({x["vacancy_id"] for x in report["entries"]}&{x["vacancy_id"] for x in report["backlog_entries"]})==0


def test_backlog_summary_filters_states_and_uses_independent_detail_limit(tmp_path):
    path=tmp_path/"backlog.sqlite3";db.initialize(path)
    specs=[("Recommended",True), ("Stretch opportunity",True), ("Requires verification",True),
      ("Recommended",True), ("Stretch opportunity",True), ("Stretch opportunity",True),
      ("Recommended",True), ("Requires verification",True), ("Requires verification",None),
      ("Recommended",True)]
    jobs=[]
    for i,(category,relevant) in enumerate(specs):
        item={"title":f"Backlog role {i}","company":"Synthetic","location":"Indonesia","description":f"Synthetic evidence {i} with a long enough stable description for source matching across separate records.",
          "source":["himalayas"],"source_ids":["himalayas"],"vacancy_id":f"backlog-{i}","vacancy_status":"individual vacancy","recommendation_category":category}
        if relevant is not None:item["relevant_vacancy"]=relevant
        jobs.append(item)
    out=tmp_path/"prior";out.mkdir();result=_persist(path,jobs,str(out))
    ids=[x["vacancy_id"] for x in result["outcomes"]]
    for index,status in ((1,"shortlisted"),(2,"interested"),(3,"skipped"),(4,"archived"),(7,"interested")):
        db.add_review_event(path,ids[index],review_status=status)
    db.create_application(path,ids[5],status="preparing",follow_up_date="2026-12-23")
    db.create_application(path,ids[6],status="rejected",follow_up_date="2026-12-23")
    db.create_application(path,ids[7],status="accepted",follow_up_date="2026-12-23")
    with db.connect(path,create=False) as connection:
        for i,vacancy_id in enumerate(ids):
            seen="2026-12-22T00:00:00+00:00" if i==9 else "2026-11-01T00:00:00+00:00"
            first=f"2026-10-{1+i:02d}T00:00:00+00:00"
            connection.execute("UPDATE vacancies SET first_seen_at=?,last_seen_at=? WHERE id=?",(first,seen,vacancy_id))
    as_of=datetime(2026,12,22,17,30,tzinfo=timezone.utc)
    summary=review.build_report(path,window_days=7,limit=1,as_of=as_of)
    assert summary["backlog_summary"]["total_eligible"]==4
    assert summary["backlog_summary"]["unreviewed"]==1
    assert summary["backlog_summary"]["by_classification"]=={"Recommended":1,"Stretch opportunity":1,"Relevant verification":2}
    assert summary["backlog_summary"]["displayed"]==0 and summary["backlog_summary"]["omitted"]==4
    assert summary["follow_up_counts"]["today"]==1
    detailed=review.build_report(path,window_days=7,limit=1,include_backlog=True,backlog_limit=2,as_of=as_of)
    assert detailed["shown_records"]==1 and len(detailed["backlog_entries"])==2
    assert [x["category"] for x in detailed["backlog_entries"]]==["Recommended","Stretch opportunity"]
    assert detailed["backlog_summary"]["displayed"]==2 and detailed["backlog_summary"]["omitted"]==2
    assert detailed["backlog_summary"]["oldest_first_seen_at"]=="2026-10-01T00:00:00+00:00"
    assert detailed["backlog_summary"]["newest_first_seen_at"]=="2026-10-08T00:00:00+00:00"
    assert len({x["vacancy_id"] for x in detailed["entries"]}&{x["vacancy_id"] for x in detailed["backlog_entries"]})==0
    assert all("availability needs verification" in x["availability_note"] for x in detailed["backlog_entries"])


def test_daily_review_cli_is_read_only_and_writes_both_formats(tmp_path):
    path=tmp_path/"db.sqlite3"; db.initialize(path)
    before=hashlib.sha256(path.read_bytes()).hexdigest()
    output=tmp_path/"reports"
    assert jr.main(["--offline","--daily-review","--db-path",str(path),"--output-dir",str(output)])==0
    assert (output/"review.md").is_file() and (output/"review.json").is_file()
    assert hashlib.sha256(path.read_bytes()).hexdigest()==before
    with sqlite3.connect(path) as connection:
        assert connection.execute("select count(*) from discovery_runs").fetchone()[0]==0
    payload=json.loads((output/"review.json").read_text())
    assert payload["baseline_classification_counts"]["total"]==0
    markdown=(output/"review.md").read_text()
    assert "Total consolidated | 0" in markdown
    assert review.render_markdown(payload)==markdown


def test_daily_review_refuses_output_collision_and_missing_database(tmp_path):
    path=tmp_path/"db.sqlite3"; db.initialize(path)
    output=tmp_path/"reports"; output.mkdir(); (output/"review.md").write_text("keep")
    assert jr.main(["--daily-review","--db-path",str(path),"--output-dir",str(output)])==1
    assert (output/"review.md").read_text()=="keep"
    assert jr.main(["--daily-review","--db-path",str(tmp_path/"missing.sqlite3"),"--output-dir",str(tmp_path/"new")])==1
    assert not (tmp_path/"missing.sqlite3").exists()


def test_default_discovery_output_is_not_fixed_output_root(tmp_path, monkeypatch):
    monkeypatch.setattr(jr,"DEFAULT_OUTPUT_ROOT",tmp_path/"output")
    first=jr._resolve_output_dir(None,kind="discovery",explicit=False)
    first.mkdir(parents=True)
    second=jr._resolve_output_dir(None,kind="discovery",explicit=False)
    assert first!=second and first.parent==second.parent


def test_default_discovery_cli_uses_distinct_collision_safe_directories(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(jr,"DEFAULT_OUTPUT_ROOT",tmp_path/"output")
    assert jr.main(["--offline","--dry-run"])==0
    first=capsys.readouterr().out.split("See ",1)[1].strip()
    assert jr.main(["--offline","--dry-run"])==0
    second=capsys.readouterr().out.split("See ",1)[1].strip()
    assert first!=second
    assert Path(first).is_file() and Path(second).is_file()


def test_explicit_discovery_output_collision_is_rejected(tmp_path):
    output=tmp_path/"existing"; output.mkdir(); (output/"report.md").write_text("keep")
    with pytest.raises(ValueError,match="already contains"):
        jr._resolve_output_dir(output,kind="discovery",explicit=True)

