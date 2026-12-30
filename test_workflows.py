"""The scheduled workflows target the real deployment branch, safely."""
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

WORKFLOWS = Path(__file__).parent / ".github" / "workflows"
# Confirmed by the owner from the Streamlit Cloud app settings.
DEPLOYED_BRANCH = "integration/postgres-on-live"


def load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def text(name):
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def triggers(workflow):
    return workflow[True]  # YAML reads the bare key "on" as True


def steps(workflow, job):
    return {s["name"]: s for s in workflow["jobs"][job]["steps"]}


def scripts(workflow, job):
    return "\n".join(s.get("run", "") for s in workflow["jobs"][job]["steps"])


SETTLE = "settle-predictions.yml"
REFRESH = "refresh-statistics.yml"


COORD = "coordinated-nba-workers.yml"
PROBE = "automation-preflight.yml"
WATCH = "watch-nba-workers.yml"


def test_unique_writer():
    assert not (WORKFLOWS / "generate-predictions.yml").exists()
    for path in WORKFLOWS.glob("*.yml"):
        if path.name not in {REFRESH, COORD}:
            assert "--apply" not in text(path.name)
        if "schedule" in triggers(load(path.name)):
            assert path.name in {COORD, WATCH, REFRESH}
    w = load(COORD)
    assert triggers(w) == {"schedule": [{"cron": "5,20,35,50 * * * *"}]}
    assert w["concurrency"] == {"group": "courtvision-production-writers", "cancel-in-progress": False}
    job = w["jobs"]["coordinated"]
    for key in ("github.event_name == 'schedule'", "github.ref == 'refs/heads/main'",
                "github.run_attempt == 1", "vars.COURTVISION_SCHEDULED_WRITES == 'true'"):
        assert key in job["if"]
    step = next(s for s in job["steps"] if s.get("id") == "workers")
    assert "run_coordinated_workers.py --apply" in step["run"]
    from worker_safety import SWITCHES
    for key in SWITCHES:
        name = "COURTVISION_" + key
        assert step["env"][name] == "${{ vars." + name + " }}"
    assert "COURTVISION_HEALTHCHECK_URL" in step["env"]


@pytest.mark.parametrize("name", [SETTLE, COORD, WATCH])
def test_pinned_worker(name):
    w = load(name)
    checkout = next(s for s in next(iter(w["jobs"].values()))["steps"]
                    if s.get("uses", "").startswith("actions/checkout"))
    assert checkout["with"] == {"ref": "${{ vars.COURTVISION_WORKER_SHA }}", "persist-credentials": False}
    assert w["permissions"] == {"contents": "read"}
    assert "{40}" in text(name)


def test_monitor_and_watchdog():
    job = load(COORD)["jobs"]["coordinated"]
    step = next(s for s in job["steps"] if s.get("name") == "Signal external uptime monitor")
    assert "always()" in step["if"] and "/fail" in step["run"] and "^2" in step["run"]
    assert " --location" not in step["run"]
    assert "check_worker_health.py" in text(WATCH)
    assert "schedule" in triggers(load(WATCH))
    assert "COURTVISION_COORDINATED_WORKERS" not in text(WATCH)


def test_preflight():
    w = load(PROBE)
    for gate in ("migration_07", "prior_dates", "prior_boxes", "audited_starts", "samples"):
        assert gate in text(PROBE)
    assert set(triggers(w)) == {"workflow_dispatch"}
    assert w["permissions"] == {} and "vars." not in w["jobs"]["compare"]["if"]
    body = scripts(w, "compare")
    assert "BEGIN READ ONLY" in body and "ROLLBACK;" in body and "verify-full" in body
    assert "actions/checkout" not in text(PROBE) and "curl " not in body and "secrets." not in body
    for line in text(PROBE).splitlines():
        if any(k + "_DB_" in line for k in ("INGEST", "PREDICT", "PLAYER", "RECONCILE")):
            assert " != ''" in line
    compile(body.split("\n", 1)[1].split("\nPY", 1)[0], PROBE, "exec")


def test_manual_canonical_only():
    w = load(SETTLE)
    assert set(triggers(w)) == {"workflow_dispatch"}
    assert set(triggers(w)["workflow_dispatch"]["inputs"]) == {"since"}
    body = scripts(w, "settle")
    assert "publish_canonical_games" not in body and "--canonical-db" in body
    assert "--write-status" not in body and "git push" not in body and "secrets." not in body
    assert "SINCE_INPUT" in body and "${{ inputs.since }}" not in body
    assert "COURTVISION_RECONCILE_DB_USER" in text(SETTLE)
    assert "COURTVISION_DB_PASSWORD" not in text(SETTLE)


def test_file_refresh_is_independent():
    w = load(REFRESH)
    assert set(w["jobs"]) == {"refresh"}
    assert triggers(w)["schedule"] == [{"cron": "11 */4 * * *"}]
    assert w["env"]["TARGET_BRANCH"] == DEPLOYED_BRANCH
    assert w["permissions"] == {"contents": "write"}
    assert w["concurrency"]["group"] == "refresh-statistics"
    assert "COURTVISION_" not in text(REFRESH)
    body = scripts(w, "refresh")
    assert "HEAD:$TARGET_BRANCH" in body and "PIPESTATUS[@]" in body
    assert "--skip-legacy-player-cache" not in body
    job_steps = steps(w, "refresh")
    decide = job_steps["Decide mode"]["run"]
    assert '"$FILE_WRITES" = "true"' in decide
    assert 'EVENT_NAME" = "schedule"' in decide and decide.count("mode=apply") == 1
    condition = job_steps["Commit and push validated statistics"]["if"]
    assert "== '0'" in condition and "== '10'" in condition and "== 'apply'" in condition
    assert list(job_steps).index("Run tests") < list(job_steps).index("Refresh statistics")


def test_ci_scope():
    w = load("release-regression.yml")
    for key in ("push", "pull_request"):
        assert {DEPLOYED_BRANCH, "main"} <= set(triggers(w)[key]["branches"])
    script = scripts(w, "regression")
    assert "test_automation_safety" in script and "438" not in script
    assert "127.0.0.1" in script and "secrets." not in text("release-regression.yml")


def test_the_fragile_legacy_workflows_are_gone():
    assert not (WORKFLOWS / "update-nba-player-cache.yml").exists()
    assert not (WORKFLOWS / "refresh-nba-team-results.yml").exists()


def test_no_workflow_writes_to_the_old_test_branch():
    for path in WORKFLOWS.glob("*.yml"):
        body = path.read_text(encoding="utf-8")
        assert "git push" not in body or "nba-game-predictor" not in body, path.name


def test_statistics_refresh_stages_results_schedule_status_and_player_files():
    run = steps(load(REFRESH), "refresh")["Commit and push validated statistics"]["run"]
    assert run.count("git add") == 1
    for path in ("data/historical/nba_games_2026-27.csv",
                 "data/nba_schedule_2026-27.csv",
                 "data/refresh_status.json",
                 "data/nba_cache/2026-27/*.csv"):
        assert path in run
    guard = run.index("--check-staged")
    assert guard < run.index("git commit") < run.index("git push")


def test_the_staging_guard_accepts_the_schedule_file_and_nothing_else_new():
    from scripts import refresh_statistics as rs

    assert rs.unexpected_changes(["M  data/nba_schedule_2026-27.csv"]) == []
    assert rs.unexpected_changes(["M  data/nba_schedule_2026-28.csv"])
    assert rs.unexpected_changes(["M  data/settlement_status.json"])
    assert rs.unexpected_changes(["D  data/nba_schedule_2026-27.csv"])
