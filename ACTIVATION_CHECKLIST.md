# CourtVision Pro production activation checklist

**HOLD.** This is a release plan. Production changes require separate authorization. No historical forecast generation is part of this plan.

## 1. Before any write

- [ ] Confirm the database project, the Streamlit deployment branch and current GitHub heads. The tested integration base is 62b2d2a23aab5cd87ba3db565f2954866aadc9e6. Preserve newer data commits and rerun regression and the disposable rehearsal on any rebase.
- [ ] Locate and verify the December 12 V-drive archive. Obtain a fresh encrypted direct PostgreSQL dump or managed backup. Prove independent restricted restoration, including schema, grants, identities, sequences and all 17 application tables. The December 20 DPAPI reconstruction alone cannot prove disaster recovery.
- [ ] Verify 82 settled games, 74 original and 8 recovered, ordered display hash ab62ada9e2eed1080c8182af0e5ceebb. Preserve and investigate any legitimate newer entries. Never delete data to satisfy the baseline.
- [ ] Pause the existing file refresh, legacy settlement and all external writers. Inspect running and queued jobs. Hold the shared writer lock for each approved maintenance operation. Do not assume an unrelated writer honors it.
- [ ] Confirm separate least-privilege app, ingest, reconcile, player-ingest and predict logins using read-only transactions, the correct pooler and database, TLS verify-full, no inherited administrative rights and no app writes. Verify monitor ownership, failure alerts and recovery routing without exposing secrets.
- [ ] Keep the file-only NBA_FILE_WRITES variable off and the five repository variables beginning COURTVISION_ off or unset for SCHEDULED_WRITES, COORDINATED_WORKERS, CANONICAL_SETTLEMENT, VERIFIED_PLAYER_STATS and AUTOMATIC_PREDICTIONS. Keep database switches off.

## 2. Stage the reviewed release

- [ ] Preserve worker commit c57acfc9f52f0f731dd1f446f4e1f819b8ec638c as a reachable immutable GitHub object. Review the integration candidate separately from the main workflow branch. Do not squash away the pinned commit. If repinning, update the repository variable COURTVISION_WORKER_SHA and the four workflow pins together. Verify checkout SHA and run CI on the intended Linux runner with PostgreSQL 16.
- [ ] Confirm migrations 01 through 06 are installed and match the reviewed definitions. Apply only pending migrations in order under owner control. Migration 07 atomically replaces two checks, permits one reviewed zero-duration line and preserves the played and DNP checks. Validate grants, RLS, the clock guard and all database constraints in a restored copy first.
- [ ] Promote the application to integration/postgres-on-live and only reviewed workflows to main. Confirm the former generation schedule is absent, standalone settlement is preview only, file writes remain off, watchdog uses read-only access and no other database writer can start.

## 3. Separately approved data bootstrap

- [ ] Set both audited starts to October 20, 2026. Preview schedule ingestion from that date through the current Eastern date. Review each batch and quarantine. Use the restricted ingestion command for approved writes. Verify every date including empty slates, compare the inventory against dated NBA pages, and never import old receipts as current.
- [ ] Preview canonical settlement and inspect all existing historical rows. The canonical apply path requires enforce_canonical. Enable only this database switch during authorized reconciliation with schedulers off. Reconcile in bounded passes through yesterday and then return the switch to off for preflight. Require zero unresolved prior dates or disputed results and recheck the 82-row fingerprint.
- [ ] Refresh verified player boxes in bounded batches under the player role. Verify canonical keys, scores, team totals and source freshness. Require zero missing prior eligible boxes and zero uncovered dates. Inspect eligibility by roster and player. Empty samples and affected zero-duration windows must remain withheld. Never force a universal ready percentage.
- [ ] Review the independent backup again after bootstrap. Keep all worker switches off. Require empty automatic run ledgers before first activation. A prior rollout requires a separately reviewed baseline.

## 4. Release gate and first scheduled cycle

- [ ] During a genuine pregame window, refresh today's slate. Run automation-preflight.yml on main with the app role, a future scheduled game and a receipt under ten minutes old. Require every check to pass. A secret-presence check alone cannot validate a login. Stop on SQL error, wrong SHA, wrong project, missing or stale coverage or history mismatch.
- [ ] Only after authorization, enable canonical reconciliation and player statistics in the database, leaving automatic publication and the scheduler off. Verify the matching app configuration. Run scripts/generate_predictions.py without --apply under the prediction role. Check would_publish, real pregame status, dated team inputs, prior-day samples, roster provenance and explicit exceptions. Recheck the receipt and project before continuing.
- [ ] After sign-off, enable database prediction publication and align the application and worker flags. Set the four stage variables COORDINATED_WORKERS, CANONICAL_SETTLEMENT, VERIFIED_PLAYER_STATS and AUTOMATIC_PREDICTIONS with the COURTVISION_ prefix. Set COURTVISION_SCHEDULED_WRITES last. Leave NBA_FILE_WRITES off unless separately approved. Never rerun a past scheduled write.
- [ ] Observe one complete cycle within its 14-minute timeout. Check lock ownership, four stage outcomes, immutable manifests, one row per game, created_at strictly before tipoff, rejected players, and monitor success. Investigate incomplete or failed stages. Watch for a run stuck over 20 minutes or missing for 40 minutes.
- [ ] After an official final and the settlement delay, verify a single settled winner, unmodified original inputs and idempotent retries. Compare the original historical cohort separately once new forecasts exist.

## 5. Stop and rollback

- [ ] On wrong target, missing inputs, drift, duplication, stale evidence or monitor failure, turn scheduled writes off first. Stop competing jobs and disable database prediction publication. Confirm any in-flight worker has exited before changing versions.
- [ ] Preserve logs and immutable ledgers. Restore the last reviewed compatible app and worker pins with writers disabled. Never reinstate legacy write grants. Do not drop migration 07 while zero-duration rows exist. Investigate in a separate restore before any owner-approved data recovery. Never overwrite production or manufacture a missed prediction.
