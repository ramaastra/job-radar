import hashlib
import json
import sqlite3
from pathlib import Path
from datetime import datetime,timezone

import pytest

import job_radar as jr
import job_radar_db as db
import job_radar_review as review


def _job(**changes):
    value={"title":"Synthetic Backend Developer","company":"Example Test Employer","location":"Jakarta, Indonesia",
      "description":"Synthetic vacancy details with stable evidence suitable for exact observation matching in offline tests only.",
      "source":["himalayas"],"source_ids":["himalayas"],"vacancy_id":"synthetic-provider-id",
      "vacancy_status":"individual vacancy","recommendation_category":"Requires verification","relevant_vacancy":True,
      "role_category":"backend","verification_requirements":["verify location eligibility"],
      "scoring_reasons":["role relevance: backend","professional technology evidence: SecretProfileValue"],
      "exclusion_reasons":[],"relevance_score":55,"information_confidence":66,"role_relevance_score":30,
      "qualification_alignment_score":6,"geographic_eligibility_score":0}
    value.update(changes)
    return value


def _persist(path, job, output, *, when="2026-12-20T00:01:00+00:00"):
    run=db.begin_run(path,mode="offline replay",started_at="2026-12-20T00:00:00+00:00",output_directory=output)
    return db.persist_run(path,run,[job],completed_at=when,mode="offline replay",metrics={},errors=[],output_directory=output)


def _evidence_report(source_path, run_id, output, job, vacancy_id, change_type="new"):
    saved=dict(job,persistent_vacancy_id=vacancy_id,discovery_status=change_type)
    (output/"jobs.json").write_text(json.dumps([saved]))
    (output/"report.md").write_text("## SQLite persistence\n\n"+f"- Database: {source_path.resolve()}\n- Run ID: {run_id}\n- Persistence status: succeeded\n")


def _backfill_pair(tmp_path, job=None):
    job=job or _job()
    source=tmp_path/"source.sqlite3"; db.initialize(source)
    output=tmp_path/"run"; output.mkdir()
    result=_persist(source,job,str(output))
    vacancy_id=result["outcomes"][0]["vacancy_id"]
    run_id=1
    _evidence_report(source,run_id,output,job,vacancy_id)
    target=tmp_path/"copy.sqlite3"
    src=sqlite3.connect(f"file:{source}?mode=ro",uri=True); dst=sqlite3.connect(target)
    src.backup(dst); dst.execute("UPDATE observations SET classification_snapshot_json=NULL"); dst.commit(); dst.close(); src.close()
    return source,target,output,job,vacancy_id


def test_fresh_schema_v3_and_persisted_snapshot_leave_content_hash_semantics_unchanged(tmp_path):
    path=tmp_path/"snapshot.sqlite3";db.initialize(path)
    assert db.schema_version(path)==3
    record=db.sanitized_record(_job())
    expected_hash=db.content_hash(record)
    _persist(path,_job(),str(tmp_path/"run"))
    with db.connect(path,create=False) as c:
        row=c.execute("SELECT content_hash,change_type,disposition,classification_snapshot_json FROM observations").fetchone()
        snapshot=json.loads(row["classification_snapshot_json"])
    assert row["content_hash"]==expected_hash and row["change_type"]=="new"
    assert row["disposition"]==snapshot["recommendation_category"]
    assert snapshot["format_version"]==1 and snapshot["relevant_vacancy"] is True
    assert snapshot["verification_requirements"]==["verify location eligibility"]
    assert snapshot["relevance_score"]==55 and snapshot["information_confidence"]==66
    assert snapshot["role_category"]=="backend"
    assert "SecretProfileValue" not in json.dumps(snapshot)


def test_snapshot_preserves_available_vacancy_qualification_evidence_without_candidate_match_data(tmp_path):
    path=tmp_path/"qualification-snapshot.sqlite3";db.initialize(path)
    item=_job(qualification_requirements=[{"technology":"Python","level":"mandatory"},{"technology":"PostgreSQL","level":"preferred"}],
      experience_requirement={"minimum_years":3,"type":"mandatory"},seniority="Mid-level",
      indonesia_eligibility="remote and explicitly eligible from Indonesia",professional_technology_matches=["CandidateOnlySecret"])
    _persist(path,item,str(tmp_path/"run"))
    with db.connect(path,create=False) as c:
        saved=json.loads(c.execute("SELECT classification_snapshot_json FROM observations").fetchone()[0])
    assert saved["qualification_requirements"]==item["qualification_requirements"]
    assert saved["qualification_requirements_status"]=="extracted"
    assert saved["experience_requirement"]==item["experience_requirement"]
    assert saved["seniority"]=="Mid-level"
    assert saved["indonesia_eligibility"]=="remote and explicitly eligible from Indonesia"
    assert "CandidateOnlySecret" not in json.dumps(saved)


def test_unknown_relevance_is_persisted_explicitly_and_classification_only_rediscovery_is_unchanged(tmp_path):
    path=tmp_path/"unknown.sqlite3";db.initialize(path)
    item=_job();item.pop("relevant_vacancy")
    first=_persist(path,item,str(tmp_path/"run-a"))
    vacancy_id=first["outcomes"][0]["vacancy_id"]
    with db.connect(path,create=False) as c:
        snapshot=json.loads(c.execute("SELECT classification_snapshot_json FROM observations").fetchone()[0])
    assert snapshot["relevant_vacancy"] is None
    changed=dict(item,relevant_vacancy=True)
    second=_persist(path,changed,str(tmp_path/"run-b"),when="2026-12-21T00:01:00+00:00")
    assert second["outcomes"][0]["change_type"]=="unchanged"
    with db.connect(path,create=False) as c:
        rows=c.execute("SELECT content_hash,change_type,classification_snapshot_json FROM observations WHERE vacancy_id=? ORDER BY id",(vacancy_id,)).fetchall()
    assert rows[0]["content_hash"]==rows[1]["content_hash"]
    assert json.loads(rows[1]["classification_snapshot_json"])["relevant_vacancy"] is True


@pytest.mark.parametrize("snapshot",[
    {"format_version":99,"recommendation_category":"Requires verification","relevant_vacancy":True},
    {"format_version":1,"recommendation_category":"Excluded","relevant_vacancy":True},
])
def test_unsupported_or_disposition_conflicting_snapshot_remains_unknown(tmp_path,snapshot):
    path=tmp_path/"snapshot-validation.sqlite3";db.initialize(path)
    result=_persist(path,_job(),str(tmp_path/"run"))
    with db.connect(path,create=False) as c:
        c.execute("UPDATE observations SET classification_snapshot_json=?",(json.dumps(snapshot),))
    report=review.build_report(path,window_days=30)
    assert report["baseline_classification_counts"]["relevance_unknown"]==1
    assert report["entries"]==[]


def test_dry_run_and_evidence_backfill_are_repeatable_and_database_only_report_works(tmp_path):
    source,target,output,item,vacancy_id=_backfill_pair(tmp_path)
    before=hashlib.sha256(target.read_bytes()).hexdigest()
    dry=db.backfill_classification(target,evidence_db_path=source,dry_run=True)
    assert dry["eligible"]==1 and dry["matched"]==1 and dry["backfilled"]==0
    assert hashlib.sha256(target.read_bytes()).hexdigest()==before
    applied=db.backfill_classification(target,evidence_db_path=source)
    assert applied["backfilled"]==1 and applied["already_populated"]==0
    fixed=datetime(2026,12,22,tzinfo=timezone.utc)
    report_before=review.build_report(target,window_days=30,limit=10,as_of=fixed)
    assert report_before["baseline_classification_counts"]["relevant_verification"]==1
    (output/"jobs.json").unlink();(output/"report.md").unlink()
    report_after=review.build_report(target,window_days=30,limit=10,as_of=fixed)
    assert report_after==report_before
    repeat=db.backfill_classification(target,evidence_db_path=source)
    assert repeat["already_populated"]==1 and repeat["backfilled"]==0


@pytest.mark.parametrize("mutate,expected",[
    ("missing",("missing",1)),("wrong_database",("conflicting",1)),("wrong_run",("conflicting",1)),
    ("wrong_hash",("conflicting",1)),("wrong_disposition",("conflicting",1)),("ambiguous",("ambiguous",1)),
])
def test_backfill_rejects_missing_ambiguous_and_conflicting_evidence(tmp_path,mutate,expected):
    source,target,output,item,vacancy_id=_backfill_pair(tmp_path)
    jobs=json.loads((output/"jobs.json").read_text())
    if mutate=="missing":
        (output/"report.md").unlink()
    elif mutate=="wrong_database":
        (output/"report.md").write_text((output/"report.md").read_text().replace(str(source.resolve()),str(tmp_path/"other.sqlite3")))
    elif mutate=="wrong_run":
        (output/"report.md").write_text((output/"report.md").read_text().replace("Run ID: 1","Run ID: 99"))
    elif mutate=="wrong_hash":
        jobs[0]["title"]="Unrelated title";(output/"jobs.json").write_text(json.dumps(jobs))
    elif mutate=="wrong_disposition":
        jobs[0]["recommendation_category"]="Excluded";(output/"jobs.json").write_text(json.dumps(jobs))
    elif mutate=="ambiguous":
        (output/"jobs.json").write_text(json.dumps(jobs*2))
    result=db.backfill_classification(target,evidence_db_path=source,dry_run=True)
    assert result[expected[0]]==expected[1]
    assert result["backfilled"]==0
    with db.connect(target,create=False) as c:
        assert c.execute("SELECT classification_snapshot_json FROM observations").fetchone()[0] is None


def test_backfill_transaction_rolls_back_and_never_overwrites_populated_snapshot(tmp_path):
    source,target,output,item,vacancy_id=_backfill_pair(tmp_path)
    with db.connect(target,create=False) as c:
        c.execute("CREATE TRIGGER reject_snapshot BEFORE UPDATE OF classification_snapshot_json ON observations BEGIN SELECT RAISE(ABORT,'blocked'); END")
    with pytest.raises(db.DatabaseError): db.backfill_classification(target,evidence_db_path=source)
    with db.connect(target,create=False) as c:
        assert c.execute("SELECT classification_snapshot_json FROM observations").fetchone()[0] is None
        c.execute("DROP TRIGGER reject_snapshot")
        c.execute("UPDATE observations SET classification_snapshot_json=?",(json.dumps(db.classification_snapshot(item,db.sanitized_record(item))),))
    result=db.backfill_classification(target,evidence_db_path=source)
    assert result["already_populated"]==1 and result["backfilled"]==0


def test_read_only_daily_report_rejects_schema_v2_without_migrating(tmp_path):
    path=tmp_path/"schema-v2.sqlite3"
    connection=sqlite3.connect(path);connection.executescript("BEGIN;"+db.SCHEMA+db.APPLICATION_SCHEMA+"PRAGMA user_version=2; COMMIT;");connection.close()
    with pytest.raises(db.DatabaseError,match="Run --db-init explicitly"):
        review.build_report(path)
    with sqlite3.connect(path) as c: assert c.execute("PRAGMA user_version").fetchone()[0]==2


def test_backfill_cli_is_local_explicit_and_dry_run_is_read_only(tmp_path,monkeypatch):
    source,target,output,item,vacancy_id=_backfill_pair(tmp_path)
    def forbidden(*args,**kwargs): raise AssertionError("discovery collector was invoked")
    monkeypatch.setattr(jr,"collect",forbidden)
    monkeypatch.setattr(jr,"collect_with_ats",forbidden)
    before=hashlib.sha256(target.read_bytes()).hexdigest()
    assert jr.main(["--offline","--backfill-classification","--dry-run","--db-path",str(target),"--evidence-db-path",str(source)])==0
    assert hashlib.sha256(target.read_bytes()).hexdigest()==before
    assert jr.main(["--offline","--backfill-classification","--db-path",str(target),"--evidence-db-path",str(source)])==0
    with db.connect(target,create=False) as c:
        assert c.execute("SELECT classification_snapshot_json FROM observations").fetchone()[0] is not None
