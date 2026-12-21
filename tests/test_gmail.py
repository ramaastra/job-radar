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


def test_jobstreet_shared_sender_requires_alert_subject():
    parsed = gmail.parse_message(sample("jobstreet-notification.json"))
    assert parsed["status"] == "ignored" and parsed["reason"] == "sender shared with non-alert mail"


def test_url_safety_unwrap_and_tracking_removal():
    url, vid = gmail.safe_job_url("https://id.indeed.com/viewjob?jk=abc12345&utm_source=private&from=mail", "indeed_digest")
    assert url == "https://id.indeed.com/viewjob?jk=abc12345&from=mail" and vid == "abc12345"
    assert gmail.safe_job_url("javascript:alert(1)", "indeed_digest") == (None, None)
    assert gmail.safe_job_url("https://evil.example/path", "linkedin") == (None, None)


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
    result=jr.main([*argv,"--output-dir",str(out)])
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


def test_gmail_only_has_zero_non_gmail_budgets_and_no_optional_ats_metadata_crash(tmp_path,monkeypatch):
    monkeypatch.setattr(jr,"collect",lambda *a,**k: (_ for _ in ()).throw(AssertionError("existing discovery called")))
    monkeypatch.setattr(jr,"collect_with_ats",lambda *a,**k: (_ for _ in ()).throw(AssertionError("ATS called")))
    monkeypatch.setattr(gmail,"collect_gmail",lambda **kw: ([],{"request_budget":kw["request_budget"],"api_invocations":1,"messages_listed":0,"messages_retrieved":0,"messages_parsed":0,"ignored":0,"unsupported":0,"errors":[],"by_platform":{},"unresolved_links":0}))
    out=tmp_path/"gmail-only"
    assert jr.main(["--gmail-only","--max-gmail-messages","5","--max-gmail-requests","7","--output-dir",str(out)])==0
    text=(out/"report.md").read_text()
    assert "- Requests made this run: Brave 0, Himalayas 0, Gmail 1" in text
    assert "## Direct ATS coverage" in text and "- Direct ATS discovery enabled this run: no" in text

