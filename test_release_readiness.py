"""Release checks using exact migrations and a disposable PostgreSQL cluster."""
from pathlib import Path
import subprocess

import psycopg
import pytest

import db
from test_verified_player_stats import role_connection

SCHEMA = Path(__file__).parent / "supabase"


def history(conn):
    return conn.execute("""
        SELECT 'exact', to_jsonb(p) FROM public.predictions p
        UNION ALL
        SELECT 'recovered', to_jsonb(p) FROM public.predictions_recovered p
        ORDER BY 1, 2
    """).fetchall()


def test_populated_01_upgrades_through_06_and_restores(tmp_path):
    pgserver = pytest.importorskip("pgserver")
    pg = pgserver.get_server(tmp_path / "pg", cleanup_mode="delete")
    uri = pg.get_uri()
    try:
        with psycopg.connect(uri, autocommit=True) as owner:
            owner.execute("CREATE ROLE anon NOLOGIN")
            owner.execute("CREATE ROLE authenticated NOLOGIN")
            scripts = sorted(SCHEMA.glob("0[123456]_*.sql"))
            owner.execute(scripts[0].read_text(encoding="utf-8"))
            owner.execute("""
                INSERT INTO public.predictions VALUES
                  ('0022501001','2026-03-01','2026-03-02 00:00Z','1','Home','2','Away',
                   'Home',.6,.4,.6,'2026-03-01 22:00Z','legacy','archived',NULL,NULL),
                  ('0022501002','2026-03-02','2026-03-03 00:00Z','1','Home','2','Away',
                   'Away',.4,.6,.6,'2026-03-02 22:00Z','legacy','archived','2','2026-03-03 03:00Z');
                INSERT INTO public.predictions_recovered
                  (game_date,away_team,home_team,predicted_winner,home_win_probability,
                   away_win_probability,created_at,created_at_displayed,tipoff_displayed_utc,
                   tipoff_displayed,model_version,recovered_from)
                VALUES ('2026-03-03','Away','Home','Home',.6,.4,'2026-03-03 22:00Z',
                        'original created','2026-03-04 00:00Z','original tipoff','legacy','archive')
            """)
            before = history(owner)
            for script in scripts[1:]:
                owner.execute(script.read_text(encoding="utf-8"))
            assert history(owner) == before
            assert owner.execute("SELECT active FROM public.nba_prediction_config").fetchone() == (False,)

            for role, table in [
                ("courtvision_app", "nba_player_predictions"),
                ("courtvision_ingest", "predictions"),
                ("courtvision_reconcile", "nba_player_predictions"),
                ("courtvision_player_ingest", "predictions"),
                ("courtvision_predict", "nba_games"),
            ]:
                with role_connection(uri, role) as restricted:
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        restricted.execute(f"DELETE FROM public.{table}")
            assert history(owner) == before

            binary = Path(pgserver.__file__).parent / "pginstall" / "bin"
            suffix = ".exe" if (binary / "pg_dump.exe").exists() else ""
            backup = tmp_path / "history.dump"
            subprocess.run([str(binary / ("pg_dump" + suffix)), "--format=custom", "--file", backup, uri],
                           check=True, capture_output=True)
            owner.execute("CREATE DATABASE restored_release_history")
            restore_uri = uri.rsplit("/", 1)[0] + "/restored_release_history"
            subprocess.run([str(binary / ("pg_restore" + suffix)), "--exit-on-error",
                            "--dbname", restore_uri, backup], check=True, capture_output=True)
            with psycopg.connect(restore_uri) as restored:
                assert history(restored) == before
    finally:
        pg.cleanup()
