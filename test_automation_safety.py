"""Isolated automation admission, replay, crash recovery and read-only tests."""
from datetime import timedelta
from itertools import product
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest

import test_automatic_predictions as a
from test_automatic_predictions import server, owner
from test_phase_5b import pg, role_connection, slate, cycle, worker
from scripts import check_worker_health as health, settle_predictions
import worker_safety as safety

FLAGS = dict.fromkeys(cycle.VARIABLES, True)
URL = "https://hc-ping.com/00000000-0000-0000-0000-000000000000"


def environment():
    return dict(GITHUB_EVENT_NAME="schedule", GITHUB_REF="refs/heads/main",
                GITHUB_REPOSITORY="Jimmygparrot/courtvision-pro", GITHUB_RUN_ATTEMPT="1",
                COURTVISION_CODE_VERSION="a"*40, COURTVISION_WORKER_SHA="a"*40,
                COURTVISION_HEALTHCHECK_URL=URL,
                **{"COURTVISION_" + k: "true" for k in safety.SWITCHES})


@pytest.mark.parametrize("switches", product(("true", "false"), repeat=5))
def test_every_switch_combination(switches):
    env = environment()
    env.update({"COURTVISION_" + k: v for k, v in zip(safety.SWITCHES, switches)})
    if all(v == "true" for v in switches):
        safety.allow_schedule(env)
    else:
        with pytest.raises(ValueError):
            safety.allow_schedule(env)


@pytest.mark.parametrize("key,value", [
    ("GITHUB_REF","refs/heads/other"), ("GITHUB_EVENT_NAME","workflow_dispatch"),
    ("GITHUB_EVENT_NAME","push"), ("GITHUB_RUN_ATTEMPT","2"),
    ("GITHUB_REPOSITORY","other/fork"), ("COURTVISION_WORKER_SHA","b"*40),
    ("COURTVISION_SCHEDULED_WRITES",""), ("COURTVISION_HEALTHCHECK_URL",""),
    ("COURTVISION_HEALTHCHECK_URL",URL + "/fail"), ("COURTVISION_HEALTHCHECK_URL",URL+"?extra"),
    ("COURTVISION_HEALTHCHECK_URL",URL.replace("https:", "http:")),
    ("COURTVISION_HEALTHCHECK_URL",URL.replace(".com/", ".com.invalid/"))])
def test_no_connection_before_admission(monkeypatch, key, value):
    for k,v in environment().items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv(key, value)
    monkeypatch.setattr(cycle, "connect", lambda _: pytest.fail("unexpected database access"))
    assert cycle.main(["--apply"]) == 1


def test_absent_gate_and_wrong_target():
    env = environment()
    del env["COURTVISION_SCHEDULED_WRITES"]
    with pytest.raises(ValueError):
        safety.allow_schedule(env)
    with pytest.raises(ValueError):
        safety.validate_target(SimpleNamespace(user="courtvision_predict.other"))


def test_post_commit_interrupt_retry(owner, server, monkeypatch):
    target = a.seed(owner, server)
    original = worker.publish

    def stop_after_first(*args, **kwargs):
        original(*args, **kwargs)
        raise KeyboardInterrupt()

    with monkeypatch.context() as patch:
        patch.setattr(worker, "publish", stop_after_first)
        with pytest.raises(KeyboardInterrupt):
            a.run(server, target)
    assert a.one(owner,"select count(*) n from public.predictions")["n"] == 1
    replay = a.run(server,target)["games"][a.TARGET]
    assert replay["winner"] == "already_exists" and replay["players_written"] == 1
    assert a.one(owner,"select count(*) n from public.predictions")["n"] == 1
    assert a.one(owner,"select count(*) n from public.nba_prediction_runs where state='running'")["n"] == 0
    assert a.one(owner,"select count(*) n from public.nba_prediction_runs where state='failed'")["n"] == 1


def role(pg, stage):
    return role_connection(pg, cycle.WORKER_ROLES[stage][0])


def launch(pg):
    with role(pg,"ingestion") as lock, role(pg,"ingestion") as write:
        return cycle.run(lock, write, lambda stage: role(pg,stage), FLAGS, True, "test")


def test_06_abort_and_retry(pg, monkeypatch):
    def stop(*args):
        raise KeyboardInterrupt()

    monkeypatch.setattr(cycle,"run_stages",stop)
    with pytest.raises(KeyboardInterrupt):
        launch(pg)
    with role(pg,"ingestion") as ingest:
        last = ingest.execute("SELECT * FROM public.nba_worker_runs ORDER BY started_at DESC LIMIT 1").fetchone()
        assert last["state"] == "failed" and last["finished_at"] and "interruption" in last["stages"]
    monkeypatch.setattr(cycle,"run_stages",lambda *args: "incomplete")
    assert launch(pg)["state"] == "incomplete"


def test_06_disabled_no_run(pg):
    with role(pg,"prediction") as pred:
        before = pred.execute("SELECT count(*) FROM public.nba_prediction_runs").fetchone()
        assert worker.run(pred,apply=True,code_version="audit")["state"] == "failed"
        assert pred.execute("SELECT count(*) FROM public.nba_prediction_runs").fetchone() == before


def test_orphans_hidden_by_new_heartbeat_recovered(pg,monkeypatch):
    ids = [uuid4(), uuid4()]
    with role(pg,"ingestion") as write, role(pg,"prediction") as pred:
        for c, table, key in zip([write,pred],["nba_worker_runs","nba_prediction_runs"],ids):
            c.execute(f"INSERT INTO public.{table}(run_id,started_at) VALUES (%s,now()-interval '22 minutes')",(key,))
        write.execute("INSERT INTO public.nba_worker_runs(run_id,state) VALUES (%s,'complete')",(uuid4(),))
    with role_connection(pg,"courtvision_app") as app:
        assert health.inspect_history(app) == "stuck_run"
    monkeypatch.setattr(cycle,"run_stages",lambda *args: "incomplete")
    launch(pg)
    with role_connection(pg,"courtvision_app") as app:
        for table,key in zip(["nba_worker_runs","nba_prediction_runs"],ids):
            record = app.execute(f"SELECT * FROM public.{table} WHERE run_id=%s",(key,)).fetchone()
            assert record["state"] == "failed" and record["finished_at"]
        assert health.inspect_history(app) == "incomplete"


def test_lost_lock_stops_work(pg):
    with role(pg,"ingestion") as lock, lock.transaction():
        with pytest.raises(safety.LeaseLost):
            with safety.lease(lock):
                pytest.fail("no lock")
        assert slate.acquire_cycle(lock)
        with safety.lease(lock):
            safety.check_lease()
            lock.close()
            with pytest.raises(psycopg.Error):
                safety.check_lease()


@pytest.mark.parametrize("age,refreshed,expected,calls", [
    (1, None, True, 0), (8, 0, True, 1), (10, 10, False, 1),
    (-1, -1, False, 1), (None,None,False,1)])
def test_receipt_refresh(monkeypatch, age, refreshed, expected, calls):
    current = [age]
    attempts = []
    def read():
        delta = current[0]
        return None if delta is None else {"ready":True,"verified_at":a.NOW - timedelta(minutes=delta)}
    conn = SimpleNamespace(execute=lambda *args: SimpleNamespace(fetchone=read))
    def backfill(*args, **kwargs):
        assert kwargs["limit"] == kwargs["refresh_recent"] == 1
        attempts.append(1)
        current[0] = refreshed
    monkeypatch.setattr(worker,"db_now",lambda _:a.NOW)
    monkeypatch.setattr(slate,"backfill",backfill)
    assert cycle.ensure_receipt(conn,a.DAY,None) is expected
    assert len(attempts) == calls


def test_canonical_preview_autocommit_read_only(pg,monkeypatch):
    monkeypatch.setattr(cycle.db,"load_settings",lambda **kw: None)
    monkeypatch.setattr(cycle.db,"connect",lambda _:role(pg,"settlement"))
    def preview(connection,apply,*args):
        assert not apply and slate.installed(connection)
        connection.autocommit=True
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            connection.execute("CREATE TABLE should_not_write(i integer)")
        assert connection.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        return {"incomplete": False}
    monkeypatch.setattr(cycle.reconciliation,"run",preview)
    code,_=settle_predictions.run(False,canonical=True,env={})
    assert code == 0
