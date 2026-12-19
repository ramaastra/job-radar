import httpx
import job_radar as jr
import json
import pytest


def test_requests_are_bounded_and_localized():
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"web": {"results": []}} if 'brave' in request.url.host else {"jobs": []})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        raw, errors, counts = jr.collect(client, "secret")
    assert counts == {"brave": 8, "himalayas": 3}
    assert not errors and len(raw['brave']) == 8
    assert all(r.url.params['country'] == 'ID' for r in calls[:8])
    assert all(r.url.params['country'] == 'Indonesia' for r in calls[8:])
    assert all(r.url.params['freshness'] == 'pw' for r in calls[:8])
    assert 'secret' not in str(raw)


def test_dry_run_and_missing_key_do_not_call_brave():
    def handler(request):
        assert 'brave' not in request.url.host
        return httpx.Response(200, json={"jobs": []})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert jr.collect(client, 'key', True)[2] == {'brave': 0, 'himalayas': 0}
        _, errors, counts = jr.collect(client, None)
    assert counts == {'brave': 0, 'himalayas': 3} and errors


def test_normalization_preserves_uncertainty_and_deduplicates():
    raw = {'brave': [{'response': {'web': {'results': [{'title': 'Software Engineer', 'url': 'https://example.com/job?tracking=1', 'description': 'A snippet', 'age': '2 days ago'}]}}}], 'himalayas': [{'response': {'jobs': [{'title': 'Junior Software Engineer', 'companyName': 'Example', 'guid': 'https://example.com/job', 'description': '<p>Full details</p>', 'pubDate': 1700000000, 'locationRestrictions': [], 'employmentType': 'Full Time'}]}}]}
    jobs, totals = jr.process(raw, 'now')
    assert totals == {'brave': 1, 'himalayas': 1} and len(jobs) == 1
    assert jobs[0]['posting_date'] is None and jobs[0]['updated_at']
    assert jobs[0]['description_completeness'] == 'complete' and jobs[0]['source'] == ['himalayas', 'brave']


def test_errors_are_bounded_and_do_not_expose_credentials():
    def handler(request):
        return httpx.Response(401, text='secret')
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        _, errors, counts = jr.collect(client, 'secret')
    assert len(errors) == 11 and counts['brave'] == 8
    assert 'secret' not in str(errors)


def test_excludes_unrelated_and_senior_roles():
    for title in ('Senior Software Engineer', 'IT Support Engineer', 'Engineering Manager'):
        assert not jr.normalize('brave', {'title': title}, 'now')['relevant']


def test_remote_eligibility_reflects_location_restrictions():
    def eligibility(restrictions):
        return jr.normalize('himalayas', {'title': 'Developer', 'locationRestrictions': restrictions}, 'now')['indonesia_eligibility']
    assert 'eligible from Indonesia' in eligibility(['Indonesia'])
    assert eligibility(['United States']) == 'explicitly ineligible'
    assert 'worldwide' in eligibility([])
    assert eligibility(None) == 'remote with unknown eligibility'


def test_config_validation_and_candidate_registry():
    sources = jr.load_sources()
    assert len(sources) >= 45
    assert {s['id'] for s in sources} >= {'jobstreet', 'kalibrr', 'himalayas', 'greenhouse', 'telegram_jobs'}
    bad = jr.DEFAULT_SOURCE_CONFIG.parent / 'invalid-test.toml'
    bad.write_text('[[sources]]\nid="x"\nname="X"\ndomain="x.com"\ncategory="x"\ngeographic_focus="x"\npriority=1\nenabled=true\ndiscovery_method="magic"\n')
    try:
        with pytest.raises(ValueError): jr.load_sources(bad)
    finally: bad.unlink()


def test_plan_rotates_is_bounded_and_supports_explicit_source():
    p1 = jr.plan_search(max_brave_requests=8, day=1)
    p2 = jr.plan_search(max_brave_requests=8, day=2)
    assert len(p1) == len(p2) == 8
    assert [x['query'] for x in p1] != [x['query'] for x in p2]
    assert jr.plan_search(max_brave_requests=0, day=1) == []
    one = jr.plan_search(max_brave_requests=8, source='kalibrr', day=1)
    assert one and all('kalibrr.id' in x['query'] for x in one)
    with pytest.raises(ValueError): jr.plan_search(max_brave_requests=9)


def test_vacancy_classification_and_leads():
    assert jr.classify_vacancy('kalibrr', 'https://kalibrr.com/c/jobs/123', 'Backend Developer') == 'individual vacancy'
    assert jr.classify_vacancy('brave', 'https://example.com/jobs/search', 'Software Engineer') == 'generic job search page'
    assert jr.classify_vacancy('brave', 'https://example.com/careers', 'Careers') == 'company career listing page'
    assert jr.classify_vacancy('brave', 'https://example.com/blog/hiring', 'Hiring developers') == 'recruitment-related content'


def test_geography_and_seniority_classification():
    assert jr.classify_seniority('IT Programmer Staff', None)[0] == 'compatible'
    assert jr.classify_seniority('Backend Developer Staff', None)[0] == 'compatible'
    assert jr.classify_seniority('Principal Software Engineer', None)[0] == 'ambiguous'
    assert jr.classify_seniority('Engineering Manager', None)[0] == 'excluded'
    assert jr.classify_role('Mechanical Engineer')[0] == 'excluded'
    raw = {'brave': [], 'himalayas': [{'response': {'jobs': [
        {'title':'Developer','guid':'https://himalayas.app/jobs/1','locationRestrictions':['United States']},
        {'title':'Developer','guid':'https://himalayas.app/jobs/2','locationRestrictions':[]},
    ]}}]}
    jobs, _ = jr.process(raw, 'now')
    assert jobs[0]['exclusion_reasons']
    assert jobs[1]['indonesia_eligibility'].startswith('worldwide remote')


def test_scoring_is_explainable_and_separates_confidence():
    j = jr.normalize('himalayas', {'title':'Junior Backend Developer', 'companyName':'Acme', 'guid':'https://himalayas.app/jobs/backend', 'description':'Python Django', 'locationRestrictions':['Indonesia'], 'seniority':['Junior'], 'employmentType':'Full Time'}, 'now')
    result = jr.score(j)
    assert result['relevance_score'] > 50
    assert result['information_confidence'] > 0
    assert result['scoring_reasons'] and not result['exclusion_reasons']


def test_url_normalization_and_conservative_fingerprint_dedup():
    assert jr.url_key('HTTPS://EXAMPLE.COM/job/42?utm_source=x&id=42&fbclid=abc') == 'https://example.com/job/42?id=42'
    base = {'title':'Backend Developer','company':'Acme','location':'Jakarta','source':['brave'],'source_ids':['jobstreet'],'original_job_url':'https://one.example/jobs/1?utm_source=a','application_url':None}
    dupe = {**base,'source':['himalayas'],'source_ids':['himalayas'],'original_job_url':'https://two.example/role/7'}
    unrelated = {**base,'company':'Other Co','original_job_url':'https://three.example/jobs/9'}
    result = jr.deduplicate([base,dupe,unrelated])
    assert len(result) == 2 and result[0]['source_ids'] == ['jobstreet','himalayas']
    assert result[0]['alternative_urls'] == ['https://two.example/role/7']


def test_offline_replay_reprocesses_without_network(tmp_path, monkeypatch):
    inp = tmp_path/'input'; out = tmp_path/'output'; inp.mkdir()
    (inp/'brave.json').write_text(json.dumps([]))
    (inp/'himalayas.json').write_text(json.dumps([{'query':'x','response':{'jobs':[{'title':'Junior Software Engineer','companyName':'Acme','guid':'https://himalayas.app/jobs/acme/engineer','locationRestrictions':['Indonesia'],'seniority':['Junior'],'description':'Python'}]}}]))
    monkeypatch.setattr(jr.httpx, 'Client', lambda **kw: (_ for _ in ()).throw(AssertionError('network used')))
    assert jr.main(['--replay',str(inp),'--output-dir',str(out)]) == 0
    assert len(json.loads((out/'jobs.json').read_text())) == 1
    assert (out/'report.md').exists() and (inp/'himalayas.json').exists()


def test_report_has_actionable_sections():
    jobs, totals = jr.process({'brave': [], 'himalayas': []}, 'now')
    text = jr.report(jobs, totals, [], {'brave':0,'himalayas':0}, 0.1, 'offline replay')
    for section in ('Source coverage','Recommended opportunities','Opportunities requiring verification','Exclusions','Generic career-page leads','Limitations'):
        assert section in text
