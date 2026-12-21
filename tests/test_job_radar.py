import httpx
import job_radar as jr
import json
import socket
import subprocess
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
    assert all(r.url.params['country'] == 'ID' for r in calls[8:])
    assert all(set(r.url.params) == {'q','country','sort','page'} for r in calls[8:])
    assert all(r.url.params['sort'] == 'recent' and r.url.params['page'] == '1' for r in calls[8:])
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
    assert jobs[0]['description_completeness'] == 'complete' and jobs[0]['source'] == ['himalayas', 'domain:example.com']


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
    assert len(jr.plan_search(max_brave_requests=9, day=1)) == 8


def test_vacancy_classification_and_leads():
    assert jr.classify_vacancy('kalibrr', 'https://kalibrr.id/c/acme/jobs/123/backend-developer', 'Backend Developer', source_map={s['id']:s for s in jr.load_sources()}) == 'individual vacancy'
    assert jr.classify_vacancy('brave', 'https://example.com/jobs/search', 'Software Engineer') == 'generic job search or category page'
    assert jr.classify_vacancy('brave', 'https://example.com/careers', 'Careers') == 'company career page'
    assert jr.classify_vacancy('brave', 'https://example.com/blog/hiring', 'Hiring developers') == 'non-vacancy content'


def test_geography_and_seniority_classification():
    assert jr.classify_seniority('IT Programmer Staff', None)[0] == 'unknown'
    assert jr.classify_seniority('Backend Developer Staff', None)[0] == 'unknown'
    assert jr.classify_seniority('Principal Software Engineer', None)[0] == 'principal'
    assert jr.classify_seniority('Engineering Manager', None)[0] == 'management'
    assert jr.classify_role('Mechanical Engineer')[0] == 'non_development'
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
    assert len(result) == 3 and result[0]['potential_duplicate_group'] == result[1]['potential_duplicate_group']
    same = jr.deduplicate([{**base,'description':'Build backend APIs using Python and Django.'},{**dupe,'description':'Build backend APIs using Python and Django.'}])
    assert len(same) == 1 and same[0]['source_ids'] == ['jobstreet','himalayas']
    assert same[0]['alternative_urls'] == ['https://two.example/role/7']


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
    for section in ('Source performance','Primary recommendations','Relevant vacancies requiring verification','Exclusion summary','Company and career leads','Non-vacancy results','Known limitations'):
        assert section in text


def test_conflicting_residency_and_timezone_override_worldwide():
    base={'title':'Backend Developer','companyName':'Acme','guid':'https://himalayas.app/jobs/1','locationRestrictions':[],
          'description':'Remote worldwide. Candidates must be located within 3 hours of UK time.'}
    job=jr.normalize('himalayas',base,'now')
    assert job['indonesia_eligibility']=='explicitly ineligible'
    assert jr.score(job)['recommendation_category']=='Excluded'
    tz=jr.normalize('himalayas',{**base,'guid':'https://himalayas.app/jobs/2','description':'Global remote','timezoneRestrictions':[-5,-4]},'now')
    assert tz['indonesia_eligibility']=='explicitly ineligible'


def test_requirements_are_separated_from_context_and_unknown_candidate_skills():
    job=jr.normalize('himalayas',{'title':'Android Engineer','companyName':'Acme','guid':'https://himalayas.app/jobs/android',
      'locationRestrictions':[],'seniority':['Mid-level'],
      'description':'Required production Kotlin and Jetpack Compose. TypeScript is used in a separate web team.'},'now')
    assert job['role_category']=='native_mobile'
    requirements={x['technology']:x['level'] for x in job['qualification_requirements']}
    assert requirements['Kotlin']=='mandatory' and requirements['Jetpack Compose']=='mandatory'
    assert requirements['TypeScript']=='contextual'
    assert jr.score(job)['recommendation_category']=='Excluded'
    empty=jr.load_profile();empty['professional_technologies']=[];empty['personal_project_technologies']=[]
    unknown_job=jr.normalize('himalayas',{'title':'Android Engineer','companyName':'Acme','guid':'https://himalayas.app/jobs/android2','locationRestrictions':[],'description':'Required production Kotlin.'},'now',profile=empty)
    assert jr.score(unknown_job,empty)['qualification_alignment']=='unknown'


def test_ai_training_seniority_and_requirement_evidence_gate_recommendations():
    training=jr.normalize('himalayas',{'title':'Backend C#/.NET Developer','companyName':'Acme','guid':'https://himalayas.app/jobs/train',
      'locationRestrictions':[],'seniority':['Mid-level'],'description':'Help train next-generation AI systems. Expert-level proficiency in C# and .NET required.'},'now')
    assert training['role_category']=='ai_training'
    assert jr.score(training)['recommendation_category']=='Excluded'
    senior=jr.normalize('himalayas',{'title':'Senior Backend Developer','companyName':'Acme','guid':'https://himalayas.app/jobs/senior',
      'locationRestrictions':['Indonesia'],'description':'Python preferred.'},'now')
    assert senior['seniority_status']=='senior'
    assert jr.score(senior)['recommendation_category']=='Excluded'


def test_alternative_technology_and_experience_unknown_are_reported():
    reqs=jr.extract_requirements('Must have Java or Python. At least 5 years of experience preferred.')
    assert any('alternative_group' in r for r in reqs if r['technology'] in {'Java','Python'})
    j=jr.normalize('himalayas',{'title':'Junior Backend Developer','companyName':'Acme','guid':'https://himalayas.app/jobs/junior',
      'locationRestrictions':['Indonesia'],'seniority':['Junior'],'description':'Minimum 5 years of experience required. Python required.'},'now')
    scored=jr.score(j)
    assert 'verify mandatory minimum of 5 years' in ' '.join(scored['verification_requirements'])
    assert scored['recommendation_category']=='Requires verification'
    profile=jr.load_profile()
    profile['professional_technologies']=['Python']
    qualified=jr.normalize('himalayas',{'title':'Junior Backend Developer','companyName':'Acme','guid':'https://himalayas.app/jobs/alt',
      'locationRestrictions':['Indonesia'],'seniority':['Junior'],'description':'Java or Python is required.'},'now',profile=profile)
    assert jr.score(qualified,profile)['qualification_alignment']=='confirmed professional experience'


def test_distinct_role_types_do_not_enter_primary_recommendations():
    for title, expected in [('AI Training Specialist','ai_training'),('Not a Developer Job - Prompt Evaluator','ai_training'),('Mechanical Engineer','non_development')]:
        job=jr.normalize('brave',{'title':title,'url':'https://example.com/job/1','description':'evaluate model answers'},'now')
        assert job['role_category']==expected
        assert jr.score(job)['recommendation_category']=='Excluded'


def test_candidate_evidence_and_technology_aliases_are_separate():
    profile=jr.load_profile()
    profile['professional_technologies']=['Node.js','React']
    profile['personal_project_technologies']=['Spring Boot']
    profile['confirmed_qualification_gaps']=[]
    job=jr.normalize('himalayas',{'title':'Junior Software Engineer','companyName':'Acme','guid':'https://himalayas.app/jobs/evidence',
      'locationRestrictions':['Indonesia'],'seniority':['Junior'],
      'description':'NodeJS and React Native required. Spring Boot preferred. Expert Rust is a bonus.'},'now',profile=profile)
    result=jr.score(job,profile)
    assert 'Node.js' in result['professional_technology_matches']
    assert 'React' not in result['professional_technology_matches']  # React Native is a distinct framework
    assert 'Spring Boot' in result['personal_project_technology_matches']
    assert 'Rust' in result['unconfirmed_qualifications']
    assert result['qualification_gaps']==[]
    assert jr.canonical_technology('JS')=='JavaScript'
    assert jr.canonical_technology('Postgres')=='PostgreSQL'
    assert jr.canonical_technology('NestJS')=='NestJS'
    assert jr.canonical_technology('.NET MAUI')=='.NET MAUI'


def test_vacancy_nonvacancy_and_lead_classifications():
    examples=(
      ('brave','https://id.indeed.com/cmp/acme/salaries/Developer','Developer','non-vacancy content'),
      ('brave','https://www.apple.com/id/newsroom/2025/08/developer-academy/','Apple Developer Academy opens','non-vacancy content'),
      ('brave','https://wellfound.com/','Wellfound | Startup Careers','company profile'),
      ('linkedin_jobs','https://www.linkedin.com/company/acme/','Acme','company profile'),
      ('glints','https://glints.com/id/site/explore/tuas','Search Jobs','generic job search or category page'),
      ('brave','https://tasikhost.com/info/teknologi/best-hosting','Top Hosting Providers','non-vacancy content'),
      ('brave','https://globalnation.inquirer.net/news/123','Indonesia policy news','non-vacancy content'),
      ('brave','https://www.instagram.com/reel/abc/','Indonesian phrases','non-vacancy content'),
      ('brave','https://www.tiktok.com/discover/entertainment','Entertainment clips','non-vacancy content'),
      ('brave','https://example.com/careers','Careers','company career page'),
    )
    for source,url,title,expected in examples:
        assert jr.classify_vacancy(source,url,title)==expected
    assert jr.classify_vacancy('brave','https://www.linkedin.com/posts/acme_hiring-123','We are hiring Backend Developer')=='potential vacancy requiring verification'


def test_ai_application_backend_scope_and_unrelated_vacancy_roles():
    assert jr.classify_role('AI Engineer (LLM Applications)')[0]=='ai_application'
    assert jr.classify_role('Software Engineer',description='Uses Django, PostgreSQL, APIs, and cloud services.')[0]=='general_software'
    unrelated=jr.normalize('brave',{'title':'Assistant Driver Logistik (Kenek)','url':'https://karirhub.kemnaker.go.id/lowongan-dalam-negeri/lowongan/assistant-driver-kenek'},'now')
    assert unrelated['vacancy_status']=='potential vacancy requiring verification'
    assert unrelated['role_category']=='non_development'
    assert jr.score(unrelated)['recommendation_category']=='Excluded'


def test_performance_report_distinguishes_relevance_and_replay_batches():
    raw={'brave':[{'query':'Backend Developer Indonesia','query_source_id':None,'response':{'web':{'results':[
      {'title':'Backend Developer','url':'https://example.com/job/backend-123','description':'Hiring Backend Developer. Python required.'},
      {'title':'Hosting guide','url':'https://example.com/blog/hosting','description':'Hosting provider article'}]}}}],
      'himalayas':[{'query':'Software Engineer','response':{'jobs':[{'title':'Junior Backend Developer','companyName':'Acme','guid':'https://himalayas.app/jobs/acme/junior-backend','locationRestrictions':['Indonesia'],'seniority':['Junior'],'description':'Django APIs.'}]}}]}
    jobs,totals=jr.process(raw,'now')
    historical={'general':1,'himalayas':1}
    report=jr.report(jobs,totals,[],{'brave':0,'himalayas':0},0.1,'offline replay',queried_sources=historical)
    for text in ('Raw results: Brave 2, Himalayas 1','Individual vacancies: 1','Potential vacancies: 1',
                 'Requests made this run: Brave 0, Himalayas 0','Historical query batches represented in inputs: Brave 1, Himalayas 1',
                 'Non-vacancy results: 1','Relevant vacancies: 2'):
        assert text in report


def test_five_named_regression_vacancies_remain_available_for_assessment():
    examples=[
      ('Spotter Labs','Remote Backend Django Engineer','backend'),
      ('Spotter Labs','Remote FullStack Engineer – React + Django','full_stack'),
      ('BJAK','Full Stack Engineer','full_stack'),
      ('RemotePeople','Full Stack Engineer (China)','full_stack'),
      ('Wansom AI','AI Engineer (LLM Applications)','ai_application'),
    ]
    raw={'brave':[],'himalayas':[{'response':{'jobs':[
      {'title':title,'companyName':company,'guid':f'https://himalayas.app/jobs/{i}','locationRestrictions':['Indonesia'],
       'seniority':['Mid-level'],'description':'Build and maintain applications using Python, Django, React, and APIs.'}
      for i,(company,title,_) in enumerate(examples)]}}]}
    jobs,_=jr.process(raw,'now')
    for company,title,category in examples:
        job=next(j for j in jobs if j['company']==company and j['title']==title)
        assert job['role_category']==category
        assert job['relevant_vacancy'] is True
        assert job['recommendation_category']!='Excluded'


def test_himalayas_uses_minimal_v1_parameters():
    requests=[]
    def handler(request):
        requests.append(request)
        return httpx.Response(200,json={'jobs':[]})
    sources=jr.load_sources()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        _,errors,counts=jr.collect(client,None,sources=sources,max_brave_requests=0)
    assert not errors and counts == {'brave':0,'himalayas':3}
    assert all(dict(r.url.params) == {'q':q,'country':'ID','sort':'recent','page':'1'} for r,q in zip(requests,('Software Engineer','Backend Developer','Full Stack Developer')))


def test_himalayas_http_diagnostics_are_useful_and_redacted():
    body='{"error":"bad filter","token":"supersecret","details":"' + ('x'*600) + '"}'
    def handler(request): return httpx.Response(400,text=body)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        _,errors,_=jr.collect(client,None,max_brave_requests=0)
    assert len(errors)==3
    assert 'Himalayas HTTP 400' in errors[0]
    assert "query='Software Engineer'" in errors[0]
    assert "'country': 'ID'" in errors[0]
    assert 'bad filter' in errors[0] and '[REDACTED]' in errors[0]
    assert len(errors[0]) < 550 and 'supersecret' not in str(errors)


def test_default_allocation_rotates_sources_and_roles_for_14_days():
    sources=jr.load_sources()
    priority={s['id'] for s in sources if s['enabled'] and s.get('search_tier')=='priority'}
    secondary={s['id'] for s in sources if s['enabled'] and s.get('search_tier')=='secondary'}
    seen_priority=set();seen_secondary=set();roles_by_source={}
    for day in range(1,15):
        plan=jr.plan_search(sources,max_brave_requests=8,day=day)
        assert len(plan)==8
        assert sum(p['source_id'] is None for p in plan)==2
        assert sum(p['query_type']=='priority_platform' for p in plan)==5
        assert sum(p['query_type']=='secondary_platform' for p in plan)==1
        assert all(p['source_id'] is None or next(s for s in sources if s['id']==p['source_id'])['enabled'] for p in plan)
        seen_priority.update(p['source_id'] for p in plan if p['source_id'] in priority)
        seen_secondary.update(p['source_id'] for p in plan if p['source_id'] in secondary)
        for p in plan:
            if p['source_id']: roles_by_source.setdefault(p['source_id'],set()).add(p['query'].split(' site:')[0])
    assert seen_priority==priority
    assert seen_secondary==secondary
    assert all(len(roles_by_source[s]) > 1 for s in priority)


def test_default_allocation_covers_priority_within_seven_days_and_budget_edges():
    priority={s['id'] for s in jr.load_sources() if s['enabled'] and s.get('search_tier')=='priority'}
    seen=set()
    for day in range(1,8): seen.update(p['source_id'] for p in jr.plan_search(day=day) if p['source_id'] in priority)
    assert seen==priority
    assert len(jr.plan_search(max_brave_requests=3,day=1))==3
    assert jr.plan_search(max_brave_requests=0,day=1)==[]


def test_explicit_source_disabled_source_and_plan_are_offline(monkeypatch,capsys):
    sources=jr.load_sources()
    plan=jr.plan_search(source='kalibrr',day=1)
    assert len(plan)==8 and all(p['source_id']=='kalibrr' for p in plan)
    with pytest.raises(ValueError): jr.plan_search(source='topkarir',day=1)
    monkeypatch.setattr(jr.httpx,'Client',lambda **kw: (_ for _ in ()).throw(AssertionError('network used')))
    assert jr.main(['--plan','--source','kalibrr'])==0
    out=capsys.readouterr().out
    assert 'config/sources.toml' in out and 'config/candidate.toml' in out and 'site:kalibrr.id' in out


def test_bare_invocation_only_shows_live_authorization_guidance(monkeypatch,capsys):
    monkeypatch.setattr(jr,"collect",lambda *a,**k: (_ for _ in ()).throw(AssertionError("collector invoked")))
    monkeypatch.setattr(jr,"collect_with_ats",lambda *a,**k: (_ for _ in ()).throw(AssertionError("ATS invoked")))
    assert jr.main([])==0
    assert "requires explicit --live" in capsys.readouterr().out


def test_test_suite_network_and_gws_tripwires_are_active():
    with pytest.raises(AssertionError,match="outbound network"):
        socket.socket.connect(object(),("127.0.0.1",1))
    with pytest.raises(AssertionError,match="GWS subprocess"):
        subprocess.run(["gws","gmail","users","labels","list"])


@pytest.mark.parametrize("arguments", [
    ["--live","--offline"],
    ["--live","--replay","missing"],
    ["--gmail-fixtures","missing"],
    ["--ats-fixtures","missing"],
    ["--offline","--gmail-only"],
])
def test_invalid_execution_modes_fail_before_collectors(arguments,monkeypatch):
    def no_collect(*args,**kwargs):
        raise AssertionError("invalid invocation reached a collector")
    monkeypatch.setattr(jr,"collect",no_collect)
    monkeypatch.setattr(jr,"collect_with_ats",no_collect)
    with pytest.raises(SystemExit): jr.main(arguments)


def test_missing_replay_input_fails_before_collectors(tmp_path,monkeypatch):
    def no_collect(*args,**kwargs):
        raise AssertionError("invalid replay reached a collector")
    monkeypatch.setattr(jr,"collect",no_collect)
    source=tmp_path/"missing"
    with pytest.raises(SystemExit): jr.main(["--offline","--replay",str(source)])


def test_fixture_paths_require_replay_even_with_offline_flag(tmp_path,monkeypatch):
    monkeypatch.setattr(jr,"collect",lambda *a,**k: (_ for _ in ()).throw(AssertionError("collector invoked")))
    with pytest.raises(SystemExit): jr.main(["--offline","--gmail-fixtures",str(tmp_path)])


def test_source_classification_uses_verified_patterns_and_url_provenance():
    examples={
      'linkedin_jobs':'https://www.linkedin.com/jobs/view/backend-engineer-1234567890',
      'jobstreet':'https://id.jobstreet.com/job/93688546?origin=cardTitle&type=standard',
      'glints':'https://glints.com/id/opportunities/jobs/software-engineer/c10c8bd6-fa89-4148-95a4-1807e270f3f9',
      'kalibrr':'https://www.kalibrr.id/c/acme/jobs/277037/backend-developer',
      'dealls':'https://dealls.com/en/loker/backend-engineer-7~dealls-yc-w22',
      'indeed':'https://id.indeed.com/viewjob?jk=abc123',
    }
    smap={s['id']:s for s in jr.load_sources()}
    for source,url in examples.items():
        assert jr.classify_vacancy(source,url,'Backend Developer',source_map=smap)=='individual vacancy'
    raw={'brave':[{'source_id':'kalibrr','query_source_id':'kalibrr','response':{'web':{'results':[{'title':'Backend Developer','url':examples['linkedin_jobs']}]}}}], 'himalayas':[]}
    jobs,_=jr.process(raw,'now')
    assert jobs[0]['source_ids']==['linkedin_jobs']
    assert jobs[0]['discovery_query_source']=='kalibrr'


def test_source_coverage_report_separates_registry_query_and_actual_results():
    raw={'brave':[{'query':'Backend Developer Indonesia','query_source_id':None,'response':{'web':{'results':[{'title':'Junior Backend Developer','url':'https://www.linkedin.com/jobs/view/backend-1234567890'}]}}}], 'himalayas':[]}
    jobs,totals=jr.process(raw,'now')
    text=jr.report(jobs,totals,[],{'brave':1,'himalayas':0},0.1,'offline replay',sources=jr.load_sources(),queried_sources={'general':1})
    assert 'LinkedIn Jobs (`linkedin_jobs`; enabled) | 0 | 1 |' in text
    assert 'General role query target | 1' in text


def test_report_accounts_for_relevant_and_non_relevant_verification_vacancies():
    from copy import deepcopy
    jobs=[]
    for index in range(57):
        jobs.append({"title":f"Vacancy {index}","company":"Example","vacancy_status":"individual vacancy",
                     "recommendation_category":"Requires verification" if index < 16 else "Excluded",
                     "relevant_vacancy":index == 0,"verification_requirements":["check location"],
                     "exclusion_reasons":["not relevant"] if index >= 16 else [],"original_job_url":f"https://example.com/{index}"})
    text=jr.report(jobs,{"brave":0,"himalayas":0,"greenhouse":17,"lever":40,"ashby":0},[],{"brave":0,"himalayas":0,"ats":0},0,"offline replay")
    assert "Relevant opportunities requiring verification: 1" in text
    assert "Non-relevant vacancies requiring verification: 15" in text
    assert "Vacancy dispositions accounted for: 57 / 57" in text
    assert text.count("Vacancy 0 — Example") >= 1


def test_distinct_same_source_vacancy_ids_are_retained_as_potential_duplicates():
    base={"company":"Xperteez Technology","title":"Sr. Full-Stack Software Engineer | Remote - Contract",
          "location":"Global, remote","source":["himalayas"],"source_ids":["himalayas"],
          "description":"Full stack engineer. Build and maintain production systems with Python and React. Flexible contract role.",
          "vacancy_status":"individual vacancy"}
    first={**base,"vacancy_id":"https://himalayas.app/jobs/111","original_job_url":"https://himalayas.app/jobs/111"}
    second={**base,"vacancy_id":"https://himalayas.app/jobs/222","original_job_url":"https://himalayas.app/jobs/222"}
    result=jr.deduplicate([first,second])
    assert len(result)==2
    assert result[0]["potential_duplicate_group"] == result[1]["potential_duplicate_group"]
