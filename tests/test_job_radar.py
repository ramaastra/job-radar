import httpx
import job_radar as jr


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
    assert all('country' not in r.url.params for r in calls[8:])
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
    assert 'included' in eligibility(['Indonesia'])
    assert 'not listed' in eligibility(['United States'])
    assert 'No country restrictions' in eligibility([])
    assert eligibility(None) == 'unknown'
