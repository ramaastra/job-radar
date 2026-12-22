import base64
import json
import subprocess
from pathlib import Path

import pytest

import job_radar as jr
import job_radar_gmail as gmail


ROOT = Path(__file__).parent / "fixtures" / "gmail"


def sample(name): return json.loads((ROOT / name).read_text())


def test_four_private_samples_parse_without_raw_content_leaking_to_diagnostics():
    # The private source files are deliberately read-only inputs and are never copied.
    source = Path(__file__).parents[1] / "output" / "gmail-samples"
    if not source.exists(): pytest.skip("private local sample directory unavailable")
    counts = {p.name: gmail.parse_message(json.loads(p.read_text())) for p in source.glob("*.json")}
    assert all(x["status"] == "parsed" for x in counts.values())
    assert {x["platform"] for x in counts.values()} == {"indeed_digest", "indeed_match", "linkedin", "jobstreet"}
    assert all(x["vacancies"] for x in counts.values())
    assert sum(bool(x.get("vacancy_id")) for x in counts["linkedin-alert.json"]["vacancies"]) >= 1
    assert not any("cts.indeed.com" in (v.get("original_job_url") or "") or "url.jobstreet.com" in (v.get("original_job_url") or "") for x in counts.values() for v in x["vacancies"])
    assert all(v.get("posting_date") is None for x in counts.values() for v in x["vacancies"])


def test_mime_decode_nested_and_malformed():
    assert gmail.decode_body(base64.urlsafe_b64encode("Halo ✓".encode()).decode().rstrip("=")) == "Halo ✓"
    assert len(gmail.mime_parts({"mimeType":"multipart/mixed","parts":[{"mimeType":"multipart/alternative","parts":[{"mimeType":"text/plain","body":{"data":"aGk"}}]}]})) == 1
    with pytest.raises(ValueError): gmail.decode_body("?")


def test_gmail_config_is_validated_and_supplies_runtime_defaults(tmp_path):
    path=tmp_path/"gmail.toml"
    path.write_text('[gmail]\nenabled_by_default = false\nlabel_name = "Synthetic Alerts"\nlookback_days = 3\nmax_messages = 4\nmax_requests = 7\nexclude_spam_trash = true\npersist_raw_messages = false\n')
    assert gmail.load_gmail_config(path)=={"enabled_by_default":False,"label_name":"Synthetic Alerts","lookback_days":3,"max_messages":4,"max_requests":7}
    path.write_text(path.read_text().replace("max_requests = 7","max_requests = 41"))
    with pytest.raises(ValueError,match="max_requests"):
        gmail.load_gmail_config(path)


def test_cli_uses_gmail_config_defaults_without_network(tmp_path,monkeypatch):
    received={}
    monkeypatch.setattr(gmail,"load_gmail_config",lambda:{"enabled_by_default":False,"label_name":"Synthetic Alerts","lookback_days":3,"max_messages":4,"max_requests":7})
    def collect_gmail(**kwargs):
        received.update(kwargs)
        return [],{"request_budget":kwargs["request_budget"],"api_invocations":0,"messages_listed":0,"messages_retrieved":0,"messages_parsed":0,"ignored":0,"unsupported":0,"candidate_cards_detected":0,"genuine_vacancies_extracted":0,"non_vacancy_elements_rejected":0,"stable_urls_recovered":0,"unresolved_links":0,"employer_complete":0,"location_complete":0,"parsing_failures":0,"errors":[]}
    monkeypatch.setattr(gmail,"collect_gmail",collect_gmail)
    assert jr.main(["--live","--gmail-only","--output-dir",str(tmp_path/"out")])==0
    assert received["label_name"]=="Synthetic Alerts"
    assert received["lookback_days"]==3 and received["max_messages"]==4 and received["request_budget"]==7


def test_gmail_source_observation_identity_is_local_stable_and_card_specific():
    message=sample("linkedin-alert.json")
    message["id"]="synthetic-stable-message-id"
    first=gmail.parse_message(message)["vacancies"]
    second=gmail.parse_message(message)["vacancies"]
    keys=[item.get("source_observation_id") for item in first]
    assert keys and all(keys)
    assert keys==[item.get("source_observation_id") for item in second]
    assert len(keys)==len(set(keys))
    assert all(len(key)==64 and key.isalnum() for key in keys)
    assert "synthetic-stable-message-id" not in json.dumps(first)


def test_same_title_in_different_messages_has_distinct_observation_identity():
    first=sample("linkedin-alert.json")
    first["id"]="synthetic-message-one"
    second={**first,"id":"synthetic-message-two"}
    left=gmail.parse_message(first)["vacancies"]
    right=gmail.parse_message(second)["vacancies"]
    assert [item["title"] for item in left]==[item["title"] for item in right]
    assert {item["source_observation_id"] for item in left}.isdisjoint({item["source_observation_id"] for item in right})


def test_opaque_incomplete_gmail_card_has_stable_observation_key():
    message=sample("opaque-incomplete.json")
    first=gmail.parse_message(message)
    second=gmail.parse_message(message)
    assert first["status"]=="parsed" and len(first["vacancies"])==1
    card=first["vacancies"][0]
    assert card["original_job_url"] is None
    assert card["unresolved_url_reason"]=="opaque_tracking_url"
    assert card["location"] is None
    assert card["company"]=="Synthetic Labs"
    assert card["source_observation_id"]==second["vacancies"][0]["source_observation_id"]


def test_jobstreet_shared_sender_requires_alert_subject():
    parsed = gmail.parse_message(sample("jobstreet-notification.json"))
    assert parsed["status"] == "ignored" and parsed["reason"] == "sender shared with non-alert mail"


def test_url_safety_unwrap_and_tracking_removal():
    url, vid = gmail.safe_job_url("https://id.indeed.com/viewjob?jk=abc12345&utm_source=private&from=mail", "indeed_digest")
    assert url == "https://id.indeed.com/viewjob?jk=abc12345&from=mail" and vid == "abc12345"
    assert gmail.safe_job_url("javascript:alert(1)", "indeed_digest") == (None, None)
    assert gmail.safe_job_url("https://evil.example/path", "linkedin") == (None, None)
    assert gmail.safe_job_url("https://url.jobstreet.com/ss/c/u001.personalized", "jobstreet") == (None, None)
    decoded,stable_id=gmail.safe_job_url("https://url.jobstreet.com/?url=https%3A%2F%2Fid.jobstreet.com%2Fjob%2F12345678%3Futm_source%3Demail&trackingid=private", "jobstreet")
    assert decoded=="https://id.jobstreet.com/job/12345678" and stable_id=="12345678"


def test_linkedin_structural_cards_reject_cta_badge_and_location_elements():
    parsed=gmail.parse_message(sample("linkedin-structural-false-positives.json"))
    assert parsed["candidate_cards_detected"]==2
    assert [x["title"] for x in parsed["vacancies"]]==["Junior Backend Engineer","Full Stack Developer"]
    assert parsed["non_vacancy_elements_rejected"]>=3
    assert all(x["company"] and x["location"] and x["original_job_url"] for x in parsed["vacancies"])
    assert all(x["company"] not in {"logo","Hi Candidate,"} for x in parsed["vacancies"])
    assert len({x["vacancy_id"] for x in parsed["vacancies"]})==2
    assert parsed["vacancies"][0]["salary"] is None and parsed["vacancies"][0]["posting_date"] is None
    assert parsed["vacancies"][1]["salary"] and parsed["vacancies"][1]["employment_type"] and parsed["vacancies"][1]["posting_date"]=="2025-05-14"


def test_linkedin_badges_are_not_employers_and_supported_combined_company_location_is_split():
    parsed=gmail.parse_message(sample("linkedin-employer-location-corrections.json"))
    assert parsed["status"]=="parsed" and len(parsed["vacancies"])==3
    first,second,third=parsed["vacancies"]
    assert (first["company"],first["location"])==("Traveloka","Jakarta Metropolitan Area")
    assert (second["company"],second["location"])==("MSBU Konsultan","Jakarta, Indonesia (On-site)")
    assert third["company"] is None and third["location"]=="Jakarta Metropolitan Area"
    assert all(x["company"]!="Actively recruiting" for x in parsed["vacancies"])


def test_unsupported_linkedin_html_does_not_fallback_to_cta_text():
    message=sample("linkedin-alert.json")
    htmlpart=next(x for x in message["payload"]["parts"] if x["mimeType"]=="text/html")
    htmlpart["body"]["data"]=base64.urlsafe_b64encode(b"<html><body><a href='https://www.linkedin.com/jobs/view/1234567890/'>Apply with resume &amp; profile</a></body></html>").decode().rstrip("=")
    parsed=gmail.parse_message(message)
    assert parsed["status"]=="unsupported" and not parsed["vacancies"]


def test_sample_structural_boundaries_recover_jobstreet_and_indeed_cards():
    private=Path(__file__).parents[1]/"output"/"gmail-samples"
    if not private.exists():pytest.skip("private local sample directory unavailable")
    street=gmail.parse_message(json.loads((private/"jobstreet-digest.json").read_text()))
    indeed=gmail.parse_message(json.loads((private/"indeed-digest.json").read_text()))
    assert street["candidate_cards_detected"]==19 and len(street["vacancies"])==19
    assert indeed["candidate_cards_detected"]==22 and len(indeed["vacancies"])==22
    assert all(x["unresolved_url_reason"]=="opaque_tracking_url" for x in street["vacancies"])
    assert sum(bool(x["salary"]) for x in street["vacancies"])>=3
    assert sum(bool(x["vacancy_id"]) for x in indeed["vacancies"])>=20


def test_gws_allowlist_json_error_timeout_and_size():
    def run(cmd, **kw):
        assert kw["shell"] is False and cmd[1:5] == ["gmail", "users", "labels", "list"]
        return subprocess.CompletedProcess(cmd, 0, b'{"labels":[]}', b'')
    assert gmail.gws_call("gmail users labels list", {"userId":"me"}, executable="gws", runner=run) == {"labels": []}
    with pytest.raises(gmail.GwsError, match="allowlist"): gmail.gws_call("gmail users messages send", {}, executable="gws", runner=run)
    with pytest.raises(gmail.GwsError, match="invalid JSON"):
        gmail.gws_call("gmail users labels list", {}, executable="gws", runner=lambda *a,**k: subprocess.CompletedProcess([],0,b"no",b""))
    with pytest.raises(gmail.GwsError, match="timed out"):
        gmail.gws_call("gmail users labels list", {}, executable="gws", runner=lambda *a,**k: (_ for _ in ()).throw(subprocess.TimeoutExpired("gws",1)))
    with pytest.raises(gmail.GwsError, match="size limit"):
        gmail.gws_call("gmail users labels list", {}, executable="gws", output_limit=1, runner=run)


@pytest.mark.parametrize(("stderr", "expected"), [(b"unauthorized", "authentication failed"),(b"keyring locked", "keyring is locked"),(b"quota exceeded", "quota or billing")])
def test_gws_errors_are_safe(stderr, expected):
    run=lambda *a,**k: subprocess.CompletedProcess([],1,b"private response",stderr)
    with pytest.raises(gmail.GwsError, match=expected) as exc: gmail.gws_call("gmail users labels list",{},executable="gws",runner=run)
    assert "private response" not in str(exc.value)


def test_gws_unavailable_and_nonzero_are_handled(monkeypatch):
    monkeypatch.delenv("GWS_EXECUTABLE",raising=False)
    monkeypatch.setattr(gmail.shutil,"which",lambda _:None)
    with pytest.raises(gmail.GwsError,match="unavailable"): gmail.gws_call("gmail users labels list",{})
    def fail(cmd,**kwargs): return subprocess.CompletedProcess(cmd,2,b"",b"permission denied")
    with pytest.raises(gmail.GwsError,match="status 2"): gmail.gws_call("gmail users labels list",{},executable="gws",runner=fail)


def test_gmail_collection_label_membership_pagination_and_budget():
    calls=[]
    def call(op,params,**kw):
        calls.append((tuple(op),params))
        if op[-2:]==("labels","list"): return {"labels":[{"id":"L","name":"Job Radar"}]}
        if op[-2:]==("messages","list"):
            return {"messages":[{"id":"m1"}],"nextPageToken":"p"} if "pageToken" not in params else {"messages":[{"id":"m1"},{"id":"m2"}]}
        msg=sample("indeed-digest.json"); msg["id"]=params["id"]; msg["labelIds"]=["WRONG"] if params["id"]=="m2" else ["L"]; return msg
    records,metrics=gmail.collect_gmail(call=call,max_messages=2,request_budget=5)
    assert metrics["api_invocations"]==5 and metrics["messages_listed"]==2 and metrics["messages_retrieved"]==1
    assert records and all(c[1].get("includeSpamTrash") is False for c in calls if c[0][-2:]==("messages","list"))


def test_missing_label_and_repeated_page_token_stop():
    def missing(op,params,**kw): return {"labels":[]} 
    _,m=gmail.collect_gmail(call=missing)
    assert any("Required Gmail label" in e for e in m["errors"]) and m["api_invocations"]==1
    calls=0
    def repeated(op,params,**kw):
        nonlocal calls
        calls+=1
        if op[-2:]==("labels","list"): return {"labels":[{"id":"L","name":"Job Radar"}]}
        return {"messages":[],"nextPageToken":"same"}
    _,m=gmail.collect_gmail(call=repeated)
    assert any("Repeated Gmail page token" in e for e in m["errors"]) and calls==3


def test_process_integrates_gmail_without_inventing_posting_date():
    parsed=gmail.parse_message(sample("indeed-digest.json"))["vacancies"]
    jobs,totals=jr.process({"brave":[],"himalayas":[],"gmail":parsed},"collection")
    assert totals["gmail"]==len(parsed) and jobs
    assert all(j["posting_date"] is None and j["discovery_channel"]=="gmail" for j in jobs)


def test_unresolved_structural_gmail_card_stays_relevant_for_verification():
    item={"title":"Junior Backend Developer","company":"Synthetic Co","location":"Jakarta","originating_platform":"jobstreet","discovery_channel":"gmail","gmail_card_validated":True,"vacancy_id":None,"original_job_url":None,"source_ids":["gmail:jobstreet"],"manual_search_hint":"Search Junior Backend Developer at Synthetic Co in Jakarta on JobStreet"}
    jobs,_=jr.process({"brave":[],"himalayas":[],"gmail":[item]},"collection")
    assert len(jobs)==1 and jobs[0]["relevant_vacancy"]
    assert jobs[0]["recommendation_category"]=="Requires verification"
    assert "no original vacancy URL" not in jobs[0]["exclusion_reasons"]
    assert jobs[0]["manual_search_hint"] and jobs[0]["vacancy_status"]=="potential vacancy requiring verification"


def test_old_sanitized_gmail_artifact_filters_false_titles_and_scrubs_urls(tmp_path):
    inp=tmp_path/"input";inp.mkdir();(inp/"brave.json").write_text("[]");(inp/"himalayas.json").write_text("[]")
    rows=[]
    for title,url in (("Apply with resume & profile","https://www.linkedin.com/jobs/view/12345678/"),("This company is actively hiring","https://www.linkedin.com/jobs/view/23456789/"),("Kecamatan Morotai Selatan Barat","https://www.linkedin.com/jobs/view/34567890/"),("Junior Backend Developer","https://www.linkedin.com/jobs/view/backend-45678901/?trackingId=private")):
        rows.append({"title":title,"company":"Synthetic Co","location":"Jakarta","original_job_url":url,"originating_platform":"linkedin","discovery_channel":"gmail","source_ids":["gmail:linkedin"]})
    rows.append({"title":"Integration Developer","company":"logo","location":"GriyaNet Indonesia","originating_platform":"linkedin","discovery_channel":"gmail","source_ids":["gmail:linkedin"]})
    (inp/"gmail.json").write_text(json.dumps(rows))
    raw=jr._flatten_raw(inp)
    assert [x["title"] for x in raw["gmail"]]==["Junior Backend Developer","Integration Developer"]
    assert "trackingId" not in raw["gmail"][0]["original_job_url"]
    assert raw["_gmail_replay_metrics"]["non_vacancy_elements_rejected"]==3
    unverified=raw["gmail"][-1]
    assert unverified["company"] is None and unverified["location"] is None
    assert "logo" not in unverified["manual_search_hint"] and "GriyaNet" not in unverified["manual_search_hint"]


@pytest.mark.parametrize("title",["Accountant","Accounting Intern","Paramedic","HR Intern","Learning and Development Intern","Learning & Development Intern","HR Business Partner"])
def test_confirmed_unrelated_occupations_excluded_with_unknown_geography(title):
    item={"title":title,"company":"Synthetic Employer","originating_platform":"indeed_digest","discovery_channel":"gmail","gmail_card_validated":True,"source_ids":["gmail:indeed_digest"]}
    jobs,_=jr.process({"brave":[],"himalayas":[],"gmail":[item]},"collection")
    assert jobs[0]["role_category"]=="non_development"
    assert jobs[0]["recommendation_category"]=="Excluded"
    assert any("unrelated" in x for x in jobs[0]["exclusion_reasons"])


def test_ambiguous_data_role_and_relevant_unknown_eligibility_remain_reviewable():
    ambiguous={"title":"Data Analyst","originating_platform":"jobstreet","discovery_channel":"gmail","gmail_card_validated":True,"source_ids":["gmail:jobstreet"]}
    relevant={"title":"Junior Software Developer","originating_platform":"indeed_digest","discovery_channel":"gmail","gmail_card_validated":True,"source_ids":["gmail:indeed_digest"]}
    jobs,_=jr.process({"brave":[],"himalayas":[],"gmail":[ambiguous,relevant]},"collection")
    assert jobs[0]["recommendation_category"]=="Requires verification"
    assert jobs[1]["relevant_vacancy"] and jobs[1]["recommendation_category"]=="Requires verification"


def test_software_internships_remain_internships_and_non_gmail_url_gate_is_unchanged():
    assert jr.classify_role("Software Developer Intern")[0]=="general_software"
    assert jr.classify_role("Full Stack Developer Intern")[0]=="full_stack"
    assert jr.classify_role("Software Developer Intern")[1]=="explicit software development title"
    other=jr.normalize("brave",{"title":"Junior Backend Developer","description":"Backend role"},"now")
    scored=jr.score(other)
    assert "no original vacancy URL" in scored["exclusion_reasons"]


def test_unresolved_records_without_stable_ids_are_not_overmerged():
    base={"title":"Backend Developer","company":"Example Co","location":"Jakarta","description":"Build internal API services.","original_job_url":None,"vacancy_id":None,"discovery_channel":"gmail","gmail_card_validated":True,"source_ids":["gmail:indeed_digest"]}
    distinct={**base,"title":"Frontend Developer","source_ids":["gmail:linkedin"]}
    same=jr.deduplicate([base,{**base,"source_ids":["gmail:jobstreet"]},distinct])
    assert len(same)==2
    assert any(set(x.get("source_ids",[]))=={"gmail:indeed_digest","gmail:jobstreet"} for x in same)


def test_gmail_metrics_section_follows_complete_source_table_and_reconciles():
    item={"title":"Junior Backend Developer","company":"Synthetic Co","location":"Jakarta","originating_platform":"jobstreet","discovery_channel":"gmail","gmail_card_validated":True,"source_ids":["gmail:jobstreet"],"manual_search_hint":"Search Junior Backend Developer on JobStreet"}
    jobs,_=jr.process({"brave":[],"himalayas":[],"gmail":[item]},"now")
    text=jr.report(jobs,{"brave":0,"himalayas":0,"gmail":1},[],{"brave":0,"himalayas":0,"gmail":0},0,"offline replay",sources=jr.load_sources(),gmail_meta={"request_budget":0,"api_invocations":0,"messages_listed":None,"messages_retrieved":None,"messages_parsed":None,"candidate_cards_detected":None,"genuine_vacancies_extracted":1,"non_vacancy_elements_rejected":None,"unsupported":None,"parsing_failures":None,"unresolved_links":1,"unresolved_url_reasons":{"opaque_tracking_url":1},"stable_urls_recovered":0,"employer_complete":1,"location_complete":1,"relevant_verification_unresolved":1,"relevant_vacancies":1,"duplicate_vacancies":0,"errors":[]})
    section=text.index("## Gmail collection")
    table_header=text.index("| Source / query target")
    assert table_header<section and "|---|" in text[table_header:section]
    assert "opaque_tracking_url: 1" in text
    assert "Manual search hint: Search Junior Backend Developer at Synthetic Co in Jakarta jobstreet" in text
    assert "Vacancy dispositions accounted for: 1 / 1" in text


def test_offline_gmail_fixture_replay_uses_no_gws(tmp_path,monkeypatch):
    inp=tmp_path/"in"; inp.mkdir()
    (inp/"brave.json").write_text("[]"); (inp/"himalayas.json").write_text("[]")
    monkeypatch.setattr(gmail,"gws_call",lambda *a,**k: (_ for _ in ()).throw(AssertionError("GWS invoked")))
    out=tmp_path/"out"
    assert jr.main(["--replay",str(inp),"--gmail-fixtures",str(ROOT),"--output-dir",str(out)])==0
    data=json.loads((out/"gmail.json").read_text())
    assert data and (out/"report.md").exists()


@pytest.mark.parametrize("mode", ["gmail", "gmail-empty", "gmail-error", "ats", "default", "combined", "replay"])
def test_cli_collection_modes_initialize_metadata_and_isolate_sources(tmp_path,monkeypatch,mode):
    calls=[]
    vacancy={"title":"Backend Developer","company":"Synthetic Co","location":"Jakarta","original_job_url":"https://id.indeed.com/viewjob?jk=abc12345","vacancy_id":"abc12345","originating_platform":"indeed_digest","source_ids":["gmail:indeed_digest"]}
    def collect(*args,**kwargs):
        calls.append("default")
        return {"brave":[],"himalayas":[],"ats":{"greenhouse":[],"lever":[],"ashby":[]}},[],{"brave":2,"himalayas":3}
    def collect_ats(*args,**kwargs):
        calls.append("ats")
        raw={"brave":[],"himalayas":[],"ats":{"greenhouse":[],"lever":[],"ashby":[]},"companies":{}}
        return raw,[],{"brave":0,"himalayas":0},1,{},[{"company":{"company_id":"synthetic"}}]
    gmail_errors=["synthetic collector error"] if mode=="gmail-error" else []
    gmail_rows=[] if mode=="gmail-empty" else [vacancy]
    def collect_gmail(**kwargs):
        calls.append("gmail")
        return gmail_rows,{"request_budget":kwargs["request_budget"],"api_invocations":2,"messages_listed":1,"messages_retrieved":1,"messages_parsed":int(bool(gmail_rows)),"ignored":0,"unsupported":0,"errors":gmail_errors,"by_platform":{"indeed_digest":len(gmail_rows)},"unresolved_links":0}
    monkeypatch.setattr(jr,"collect",collect)
    monkeypatch.setattr(jr,"collect_with_ats",collect_ats)
    monkeypatch.setattr(gmail,"collect_gmail",collect_gmail)
    inp=tmp_path/"input"; inp.mkdir(exist_ok=True)
    (inp/"brave.json").write_text("[]"); (inp/"himalayas.json").write_text("[]")
    out=tmp_path/mode
    argv={
        "gmail":["--gmail-only"],
        "gmail-empty":["--gmail-only"],
        "gmail-error":["--gmail-only"],
        "ats":["--ats-only"],
        "default":[],
        "combined":["--ats","--gmail"],
        "replay":["--replay",str(inp)],
    }[mode]
    authorization=[] if mode=="replay" else ["--live"]
    result=jr.main([*authorization,*argv,"--output-dir",str(out)])
    assert (out/"report.md").exists() and (out/"jobs.json").exists()
    report=(out/"report.md").read_text()
    assert "Vacancy dispositions accounted for:" in report
    expected_calls={
        "gmail":["gmail"],"gmail-empty":["gmail"],"gmail-error":["gmail"],
        "ats":["ats"],"default":["default"],"combined":["ats","gmail"],"replay":[],
    }
    assert calls==expected_calls[mode]
    assert (result==1)==(mode=="gmail-error")
    if mode.startswith("gmail"):
        assert "## Gmail collection" in report
        assert "- Explicit GWS API invocations: 2" in report
        assert "- Requests made this run: Brave 0, Himalayas 0, Gmail 2" in report
    if mode in {"ats","combined"}:
        assert "- Direct ATS discovery enabled this run: yes" in report
    if mode=="ats": assert "- Requests made this run: Brave 0, Himalayas 0" in report
    if mode=="default":
        assert "- Requests made this run: Brave 2, Himalayas 3" in report
        assert "## Gmail collection" not in report
    if mode=="replay":
        assert "Mode: offline replay" in report and "- Requests made this run: Brave 0, Himalayas 0" in report


@pytest.mark.parametrize(("title","expected"), [
    ("IT DEVELOPER (.NET CORE)","general_software"),
    ("Integration Developer","general_software"),
    ("AI Agent Developer & Data Analyst","unknown"),
    ("AI and Data Engineering","unknown"),
    ("Full Stack Developer Intern","full_stack"),
    ("Recruitment Coordinator","non_development"),
    ("HR Business Partner","non_development"),
    ("Procurement Specialist","non_development"),
    ("Talent Coordinator","non_development"),
])
def test_occupational_classification_keeps_mixed_roles_ambiguous(title,expected):
    assert jr.classify_role(title)[0]==expected


def test_validated_gmail_metadata_and_indonesian_location_reference():
    assert gmail.valid_gmail_employer("Nusantara Systems")
    assert gmail.valid_gmail_employer("GriyaNet Indonesia")
    assert not gmail.valid_gmail_employer("logo")
    assert not gmail.valid_gmail_employer("Hi Candidate,")
    assert gmail.is_indonesian_location("Batam, Kepulauan Riau")
    assert gmail.is_indonesian_location("Bandung, Jawa Barat")
    assert gmail.is_indonesian_location("Kota Makassar, Sulawesi Selatan")
    assert not gmail.is_indonesian_location("GriyaNet Indonesia")
    assert not gmail.is_indonesian_location("Morotai Selatan Barat")
    item={"title":"Backend Developer","company":"logo","location":"GriyaNet Indonesia","originating_platform":"jobstreet","discovery_channel":"gmail","gmail_card_validated":True,"source_ids":["gmail:jobstreet"]}
    jobs,_=jr.process({"brave":[],"himalayas":[],"gmail":[item]},"now")
    assert jobs[0]["company"] is None and jobs[0]["location"] is None
    assert "logo" not in jobs[0]["manual_search_hint"] and "GriyaNet" not in jobs[0]["manual_search_hint"]
    text=jr.report(jobs,{"brave":0,"himalayas":0,"gmail":1},[],{"brave":0,"himalayas":0,"gmail":0},0,"offline replay",sources=jr.load_sources(),gmail_meta={"request_budget":0,"api_invocations":0,"genuine_vacancies_extracted":1})
    assert "Employer completeness: 0 / 1" in text and "Location completeness: 0 / 1" in text


def test_batam_eligibility_and_internship_employment_gate_are_separate():
    item={"title":"Full Stack Developer Intern","company":"Example Co","location":"Batam, Kepulauan Riau","description":"Build web applications.","originating_platform":"indeed_digest","discovery_channel":"gmail","gmail_card_validated":True,"source_ids":["gmail:indeed_digest"]}
    jobs,_=jr.process({"brave":[],"himalayas":[],"gmail":[item]},"now")
    assert jobs[0]["role_category"]=="full_stack"
    assert jobs[0]["employment_type"]=="Internship"
    assert jobs[0]["indonesia_eligibility"]=="Indonesia-based"
    assert "internship employment is outside configured employment preferences" in jobs[0]["exclusion_reasons"]


def test_language_requirement_is_verification_only_and_unresolved_url_is_plain_text():
    item={"title":"Backend Developer","company":"Synthetic Co","location":"Batam, Kepulauan Riau","description":"Mandarin-speaking required.","originating_platform":"indeed_digest","discovery_channel":"gmail","gmail_card_validated":True,"source_ids":["gmail:indeed_digest"]}
    jobs,_=jr.process({"brave":[],"himalayas":[],"gmail":[item]},"now")
    report=jr.report(jobs,{"brave":0,"himalayas":0,"gmail":1},[],{"brave":0,"himalayas":0,"gmail":0},0,"offline replay",sources=jr.load_sources())
    assert any("verify explicit language requirement" in x for x in jobs[0]["verification_requirements"])
    assert "candidate proficiency evidence is not configured" in report
    assert "[original](URL unavailable)" not in report
    assert "original vacancy URL unavailable" in report


def test_gmail_only_has_zero_non_gmail_budgets_and_no_optional_ats_metadata_crash(tmp_path,monkeypatch):
    monkeypatch.setattr(jr,"collect",lambda *a,**k: (_ for _ in ()).throw(AssertionError("existing discovery called")))
    monkeypatch.setattr(jr,"collect_with_ats",lambda *a,**k: (_ for _ in ()).throw(AssertionError("ATS called")))
    monkeypatch.setattr(gmail,"collect_gmail",lambda **kw: ([],{"request_budget":kw["request_budget"],"api_invocations":1,"messages_listed":0,"messages_retrieved":0,"messages_parsed":0,"ignored":0,"unsupported":0,"errors":[],"by_platform":{},"unresolved_links":0}))
    out=tmp_path/"gmail-only"
    assert jr.main(["--live","--gmail-only","--max-gmail-messages","5","--max-gmail-requests","7","--output-dir",str(out)])==0
    text=(out/"report.md").read_text()
    assert "- Requests made this run: Brave 0, Himalayas 0, Gmail 1" in text
    assert "## Direct ATS coverage" in text and "- Direct ATS discovery enabled this run: no" in text

