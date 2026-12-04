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


# --- retired workflows ---------------------------------------------------------

def test_the_fragile_legacy_workflows_are_gone():
    assert not (WORKFLOWS / "update-nba-player-cache.yml").exists()
    assert not (WORKFLOWS / "refresh-nba-team-results.yml").exists()


def test_no_workflow_writes_to_the_old_test_branch():
    for path in WORKFLOWS.glob("*.yml"):
        body = path.read_text(encoding="utf-8")
        assert "git push" not in body or "nba-game-predictor" not in body, path.name


# --- no exact-hour scheduling ---------------------------------------------------

@pytest.mark.parametrize("name", [SETTLE, REFRESH])
def test_scheduled_runs_do_not_depend_on_the_hour(name):
    body = text(name)
    assert "date +%H" not in body
    assert "TZ=America/New_York" not in body
    assert "not 11" not in body
    schedule = triggers(load(name))["schedule"]
    assert len(schedule) >= 1
    # Several runs a day, so a late or skipped start is retried soon.
    assert any("*/4" in item["cron"] for item in schedule)


# --- target branch -------------------------------------------------------------

@pytest.mark.parametrize("name,job", [(SETTLE, "settle"), (REFRESH, "refresh")])
def test_workflows_check_out_and_push_only_the_deployed_branch(name, job):
    workflow = load(name)
    assert workflow["env"]["TARGET_BRANCH"] == DEPLOYED_BRANCH
    checkout = next(s for s in workflow["jobs"][job]["steps"]
                    if s.get("uses", "").startswith("actions/checkout"))
    assert checkout["with"]["ref"] == "${{ env.TARGET_BRANCH }}"
    body = scripts(workflow, job)
    assert 'HEAD:$TARGET_BRANCH' in body
    assert "main" not in body.replace("remaining", "")
    assert workflow["permissions"] == {"contents": "write"}
    assert workflow["concurrency"]["cancel-in-progress"] is False


# --- apply mode ----------------------------------------------------------------

@pytest.mark.parametrize("name,job", [(SETTLE, "settle"), (REFRESH, "refresh")])
def test_apply_only_for_schedule_or_an_explicit_manual_choice(name, job):
    workflow = load(name)
    decide = steps(workflow, job)["Decide mode"]["run"]
    assert 'EVENT_NAME" = "schedule"' in decide
    assert 'EVENT_NAME" = "workflow_dispatch"' in decide
    assert decide.count("mode=apply") == 2
    assert "push" not in decide
    inputs = triggers(workflow)["workflow_dispatch"]["inputs"]
    assert inputs["apply"]["default"] is False


def test_settlement_has_no_push_or_pull_request_trigger():
    assert set(triggers(load(SETTLE))) == {"schedule", "workflow_dispatch"}


def test_settlement_writes_only_when_the_mode_is_apply():
    run = steps(load(SETTLE), "settle")["Settle predictions"]["run"]
    assert run.count("--apply") == 1
    assert 'if [ "$MODE" = "apply" ]' in run
    assert run.index("--apply") > run.index('if [ "$MODE" = "apply" ]')


def test_connection_diagnosis_is_read_only_and_runs_on_failure_or_request():
    workflow = load(SETTLE)
    run = steps(workflow, "settle")["Settle predictions"]["run"]

    assert "scripts/diagnose_db_connection.py" in run
    assert '"$code" = "1"' in run and '"$DIAGNOSE" = "true"' in run
    assert run.count("--apply") == 1  # diagnosis never adds a write flag
    assert "diagnose" in workflow[True]["workflow_dispatch"]["inputs"]
    assert "${{ inputs.diagnose }}" not in scripts(workflow, "settle")
    assert "test_db_diagnostics.py" in scripts(workflow, "settle")


def test_dry_runs_only_fail_on_errors_and_applied_runs_fail_when_incomplete():
    step = steps(load(REFRESH), "refresh")["Fail the run if the refresh was not complete"]
    condition = step["if"]

    assert "steps.refresh.outputs.code == '1'" in condition  # a real error always fails
    assert "steps.mode.outputs.mode == 'apply'" in condition  # incompleteness: apply only
    assert "!= '0'" in condition


def test_the_statistics_workflow_is_scheduled_several_times_a_day_and_targets_the_deployed_branch():
    workflow = load(REFRESH)
    cron = [item["cron"] for item in workflow[True]["schedule"]]

    assert cron == ["11 */4 * * *"]  # six runs a day, no exact-hour gate
    assert workflow["env"]["TARGET_BRANCH"] == "integration/postgres-on-live"


def test_the_settlement_workflow_is_scheduled_daily_and_targets_the_deployed_branch():
    workflow = load(SETTLE)
    cron = [item["cron"] for item in workflow[True]["schedule"]]

    assert cron == ["23 */4 * * *"]
    assert workflow["env"]["TARGET_BRANCH"] == "integration/postgres-on-live"


def test_the_since_input_is_validated_before_use():
    decide = steps(load(SETTLE), "settle")["Decide mode"]["run"]
    assert "[0-9]{4}-[0-9]{2}-[0-9]{2}" in decide
    assert "SINCE_INPUT" in decide
    # The raw input only reaches the shell through an environment variable.
    assert "${{ inputs.since }}" not in scripts(load(SETTLE), "settle")


# --- secrets -------------------------------------------------------------------

def test_database_secrets_are_used_only_where_needed_and_never_echoed():
    body = text(SETTLE)
    workflow = load(SETTLE)
    for step in workflow["jobs"]["settle"]["steps"]:
        uses_secret = "secrets." in str(step.get("env", {}))
        assert uses_secret == (step["name"] in {
            "Check database secrets are configured", "Settle predictions"}), step["name"]
    assert "secrets." not in scripts(workflow, "settle")  # never inside a script
    assert "set -x" not in body and "set -o xtrace" not in body
    for name in ("PASSWORD", "HOST", "USER_NAME", "CERT"):
        assert f'echo "${name}' not in body and f"echo ${name}" not in body


def test_missing_secrets_fail_with_names_only():
    run = steps(load(SETTLE), "settle")["Check database secrets are configured"]["run"]
    assert "Missing repository secrets:" in run
    for name in ("COURTVISION_DB_HOST", "COURTVISION_DB_USER",
                 "COURTVISION_DB_PASSWORD", "COURTVISION_DB_SSLROOTCERT_PEM"):
        assert name in run


# --- what gets committed ----------------------------------------------------------

def test_settlement_commits_only_its_status_file():
    run = steps(load(SETTLE), "settle")["Commit the settlement status when it changed"]["run"]
    assert run.count("git add") == 1
    assert "git add -- data/settlement_status.json" in run
    assert 'data/settlement_status.json"' in run  # the second check on staged files
    assert run.index("git add") < run.index("git commit") < run.index("git push")
    assert "git diff --cached --quiet" in run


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


# --- tests run before anything is applied ------------------------------------------

def test_the_new_logic_is_tested_before_it_runs():
    refresh = scripts(load(REFRESH), "refresh")
    for module in ("test_espn_schedule_mismatch.py", "test_schedule_refresh.py",
                   "test_refresh_statistics.py"):
        assert module in refresh
    settle = scripts(load(SETTLE), "settle")
    assert "test_settle_predictions.py" in settle
    assert "test_espn_schedule_mismatch.py" in settle
    for name, job in ((SETTLE, "settle"), (REFRESH, "refresh")):
        order = [s["name"] for s in load(name)["jobs"][job]["steps"]]
        assert order.index("Run tests") < order.index(
            "Settle predictions" if job == "settle" else "Refresh statistics")
