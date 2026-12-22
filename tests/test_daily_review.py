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


def test_markdown_escapes_untrusted_vacancy_text():
    assert "![remote]" not in review._md("![remote](https://example.invalid/pixel)")


def test_daily_review_cli_is_read_only_and_writes_both_formats(tmp_path):
    path=tmp_path/"db.sqlite3"; db.initialize(path)
    before=hashlib.sha256(path.read_bytes()).hexdigest()
    output=tmp_path/"reports"
    assert jr.main(["--offline","--daily-review","--db-path",str(path),"--output-dir",str(output)])==0
    assert (output/"review.md").is_file() and (output/"review.json").is_file()
    assert hashlib.sha256(path.read_bytes()).hexdigest()==before
    with sqlite3.connect(path) as connection:
        assert connection.execute("select count(*) from discovery_runs").fetchone()[0]==0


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

