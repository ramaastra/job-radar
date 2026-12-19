import json
from pathlib import Path

import httpx
import pytest

import job_radar as jr
import job_radar_ats as ats


FIXTURES = Path(__file__).parent / "fixtures" / "ats"


def company(provider, identifier, board, enabled=True):
    return {"id": identifier, "company_id": identifier, "name": identifier.title(),
            "website_url": "https://example.test", "careers_page_url": "https://example.test/careers",
            "ats_provider": provider, "board_identifier": board, "geographic_focus": ["Indonesia"],
            "priority": 1, "enabled": enabled, "verification_status": "verified",
            "verification_evidence": ["https://example.test/careers", "https://example.test/jobs"]}


def read_fixture(provider):
    return json.loads((FIXTURES / f"{provider}.json").read_text())[0]


def test_company_registry_and_enabled_validation(tmp_path):
    registry = ats.load_companies(jr.ROOT / "config" / "companies.toml")
    assert {x["ats_provider"] for x in registry} == {"greenhouse", "lever", "ashby"}
    with pytest.raises(ValueError, match="verified identifier"):
        ats.load_companies(write_registry(tmp_path=tmp_path))


def write_registry(tmp_path):
    path = tmp_path / "companies.toml"
    # A compact valid TOML writer for the validation path under test.
    path.write_text('''[[companies]]\nid="bad"\ncompany_id="bad"\nname="Bad"\nwebsite_url="https://example.test"\ncareers_page_url="https://example.test/careers"\nats_provider="greenhouse"\nboard_identifier=""\ngeographic_focus=["Indonesia"]\npriority=1\nenabled=true\nverification_status="unverified"\nverification_evidence=[]\n''')
    return path


def test_public_request_plans_and_pagination_parameters(tmp_path):
    assert ats.request_spec("greenhouse", "xendit")[1] == {"content": "true"}
    url, params = ats.request_spec("lever", "nium", page=2, page_size=100)
    assert url == "https://api.lever.co/v0/postings/nium"
    assert params == {"mode": "json", "skip": 200, "limit": 100}
    assert ats.request_spec("ashby", "bjakcareer") == ("https://api.ashbyhq.com/posting-api/job-board/bjakcareer", {})
    with pytest.raises(ValueError, match="Invalid public board identifier"):
        ats.load_companies(write_bad_board_registry(tmp_path))


def write_bad_board_registry(tmp_path):
    path=tmp_path/"invalid-board.toml"
    path.write_text('''[[companies]]\nid="bad"\ncompany_id="bad"\nname="Bad"\nwebsite_url="https://example.test"\ncareers_page_url="https://example.test/careers"\nats_provider="greenhouse"\nboard_identifier="../../jobs"\ngeographic_focus=["Indonesia"]\npriority=1\nenabled=false\nverification_status="unverified"\nverification_evidence=[]\n''')
    return path


@pytest.mark.parametrize("provider", ["greenhouse", "lever", "ashby"])
def test_provider_fixture_normalization_preserves_fields_and_date_semantics(provider):
    entry = read_fixture(provider)
    board = {"company_id": entry["company_id"], "name": entry["company_name"]}
    from job_radar_ats import response_items
    items = response_items(provider, entry["response"])
    normalized = ats.normalize(provider, items[0], board, "captured")
    assert normalized["provider"] == provider and normalized["description"]
    assert normalized["company_id"] == entry["company_id"]
    assert normalized["original_job_url"]
    if provider == "greenhouse":
        assert normalized["posting_date"].startswith("2026-11-28")
        assert normalized["updated_at"].startswith("2026-12-01")
    elif provider == "lever":
        assert normalized["posting_date"] is None and normalized["updated_at"] is None
        assert normalized["application_url"].endswith("/apply")
        assert normalized["structured_location_country"] == "ID"
        assert normalized["country_restrictions"] is None
    else:
        assert normalized["posting_date"] is None
        assert normalized["updated_at"].startswith("2026-12-01")
        assert normalized["raw_provider_fields"]["publishedAt_semantics"] == "last published"
        assert "not labeled a posting date" in normalized["timestamp_semantics"]


def test_empty_and_malformed_responses_are_distinguished():
    assert ats.response_items("greenhouse", {"jobs": []}) == []
    assert ats.response_items("lever", []) == []
    with pytest.raises(ValueError):
        ats.response_items("ashby", {"jobs": None})


def test_company_selection_rotation_disabled_and_budget():
    companies = [company("greenhouse", f"c{i}", f"b{i}") for i in range(12)]
    companies.append(company("lever", "disabled", "none", False))
    day_a = ats.plan_ats(companies, 10, day=0)
    day_b = ats.plan_ats(companies, 10, day=1)
    assert len(day_a) == 10 and len(day_b) == 10
    assert day_a[0]["company"]["id"] != day_b[0]["company"]["id"]
    assert all(x["company"]["id"] != "disabled" for x in day_a)
    assert len(ats.plan_ats(companies, 2, company="c8")) == 1
    with pytest.raises(ValueError): ats.plan_ats(companies, 11)


def test_collection_failure_isolated_and_budget_counts_requests():
    companies = [company("greenhouse", "gh", "board"), company("lever", "lev", "board2")]
    calls = []
    def handler(request):
        calls.append(request)
        if "greenhouse" in request.url.host:
            return httpx.Response(200, json={"jobs": []})
        return httpx.Response(429, headers={"Retry-After": "30"}, text="slow down")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        raw, errors, count, statuses, plan = ats.collect_ats(client, companies, 2)
    assert count == 2 and len(calls) == 2 and len(plan) == 2
    assert statuses == {"gh": "queried_zero_vacancies", "lev": "rate_limited"}
    assert "Retry-After=30" in errors[0]
    assert raw["greenhouse"][0]["response"]["jobs"] == []


def test_lever_pagination_shares_request_budget_round_robin():
    companies=[company("lever","lev1","site1"),company("lever","lev2","site2")]
    calls=[]
    def handler(request):
        calls.append((request.url.path,request.url.params.get("skip")))
        if request.url.params.get("skip")=="0":
            return httpx.Response(200,json=[{"id":str(i)} for i in range(100)])
        return httpx.Response(200,json=[])
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        _,errors,count,statuses,_=ats.collect_ats(client,companies,3,day=0)
    assert not errors and count==3
    assert calls==[("/v0/postings/site1","0"),("/v0/postings/site2","0"),("/v0/postings/site1","100")]
    assert statuses["lev1"]=="queried_with_results" and statuses["lev2"]=="queried_with_results"


def test_temporary_error_and_malformed_json_are_not_empty_successes():
    def handler(request):
        if "/boards/gh/" in request.url.path: return httpx.Response(503,text="down")
        return httpx.Response(200,text="not json")
    companies=[company("greenhouse","gh","gh"),company("lever","badjson","badjson")]
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        _,errors,count,statuses,_=ats.collect_ats(client,companies,2)
    assert count==2
    assert statuses=={"gh":"temporary_server_failure","badjson":"malformed_response"}
    assert len(errors)==2


def test_missing_optional_fields_and_multiple_locations_keep_unknowns():
    empty_job=ats.normalize("greenhouse",{"id":1,"title":"Software Engineer","absolute_url":"https://example.test/job/1"},company("greenhouse","gh","gh"),"now")
    assert empty_job["description"] is None and empty_job["posting_date"] is None and empty_job["location"] is None
    lever=ats.normalize("lever",{"id":"m","text":"Backend Developer","categories":{"allLocations":["Jakarta","Bali"]},"workplaceType":"remote"},company("lever","lv","lv"),"now")
    assert lever["location"]=="Jakarta, Bali"
    assert lever["indonesia_eligibility"]=="remote with unknown eligibility"


def test_ashby_unlisted_postings_are_not_exposed():
    data={"jobs":[{"id":"listed","isListed":True},{"id":"hidden","isListed":False},{"id":"unspecified"}]}
    assert ats.response_items("ashby",data)==[{"id":"listed","isListed":True},{"id":"unspecified"}]


def test_ashby_provider_restriction_blocks_network_call():
    called = []
    def handler(request):
        called.append(request); return httpx.Response(200, json={"jobs": []})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        raw, errors, count, statuses, _ = ats.collect_ats(client, [company("ashby", "ashby-board", "name")], 1)
    assert not called and count == 0 and statuses["ashby-board"] == "provider_restriction"
    assert "does not support tools that aggregate" in errors[0]


def test_ats_only_collection_does_not_plan_brave_or_himalayas():
    def handler(request): return httpx.Response(200,json={"jobs":[]})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        raw,errors,requests,ats_count,statuses,plan=jr.collect_with_ats(
            client,None,[company("greenhouse","gh","board")],enable_ats=True,include_existing=False,max_ats_requests=1)
    assert requests=={"brave":0,"himalayas":0} and ats_count==1
    assert raw["ats"]["greenhouse"] and not errors and statuses["gh"]=="queried_zero_vacancies"


def test_plan_and_registry_commands_make_no_network_requests(monkeypatch, capsys):
    monkeypatch.setattr(jr.httpx,"Client",lambda **kw: (_ for _ in ()).throw(AssertionError("network used")))
    assert jr.main(["--plan-ats","--company","xendit"])==0
    assert "greenhouse [xendit-greenhouse]" in capsys.readouterr().out
    assert jr.main(["--list-companies"])==0


def test_ashby_cli_selection_reports_restriction_without_network(monkeypatch,capsys):
    monkeypatch.setattr(jr.httpx,"Client",lambda **kw: (_ for _ in ()).throw(AssertionError("network used")))
    assert jr.main(["--plan-ats","--ats-provider","ashby"])==0
    assert "Ashby discovery is blocked" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        jr.main(["--ats-only","--ats-provider","ashby"])
    assert "does not support tools that aggregate" in capsys.readouterr().err


def test_dry_run_does_not_make_requests_even_with_ats_flag(tmp_path, monkeypatch):
    calls=[]; original=jr.httpx.Client
    def handler(request): calls.append(request); return httpx.Response(200,json={})
    monkeypatch.setattr(jr.httpx,"Client",lambda **kw: original(transport=httpx.MockTransport(handler),**kw))
    assert jr.main(["--dry-run","--ats","--output-dir",str(tmp_path/"dry")])==0
    assert calls==[]
    assert json.loads((tmp_path/"dry"/"greenhouse.json").read_text())==[]


def test_offline_fixture_replay_runs_through_existing_pipeline_without_network(tmp_path, monkeypatch):
    inp = tmp_path / "input"; out = tmp_path / "out"; inp.mkdir()
    (inp / "brave.json").write_text("[]")
    (inp / "himalayas.json").write_text("[]")
    monkeypatch.setattr(jr.httpx, "Client", lambda **kw: (_ for _ in ()).throw(AssertionError("network used")))
    assert jr.main(["--replay", str(inp), "--ats-fixtures", str(FIXTURES), "--output-dir", str(out)]) == 0
    jobs = json.loads((out / "jobs.json").read_text())
    assert {j["source"][0] for j in jobs} >= {"greenhouse", "lever", "ashby"}
    assert all(j["vacancy_status"] == "individual vacancy" for j in jobs)
    assert all(j["description_completeness"]=="complete" for j in jobs if j.get("description"))
    report=(out/"report.md").read_text()
    assert "ATS requests this run: 0 / 10" in report
    assert "ATS companies planned: 0" in report
    assert "Raw vacancies | Unique records | Relevant vacancies" in report
    assert "greenhouse | 1 | 1 |" in report


def test_ats_record_deduplicates_by_canonical_url_and_keeps_provenance():
    entry = read_fixture("greenhouse")
    raw = {"brave": [{"response": {"web": {"results": [{"title": "Software Engineer", "url": "https://job-boards.greenhouse.io/xendit/jobs/987654", "description": "Build APIs with Python and Django."}]}}}],
           "himalayas": [], "ats": {"greenhouse": [entry], "lever": [], "ashby": []}}
    jobs, _ = jr.process(raw, "captured")
    assert len(jobs) == 1
    assert "greenhouse" in jobs[0]["source_ids"] and "domain:job-boards.greenhouse.io" in jobs[0]["source_ids"]
    assert jobs[0]["company_board_id"] == "xendit-greenhouse"
    assert jobs[0].get("data_conflicts")
    assert jobs[0]["title"] == "Backend Developer"

