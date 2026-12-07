# ADR 0011: Deploy the notebooks with the bundle, not a Git folder

- **Status:** accepted (7 Dec 2026; proposed 30 Nov 2026)
- **Incidents:** prod `bank_health_weekly` failed at `sync_databricks_job` on 6 Nov and 30 Nov 2026
  (`PATCH /api/2.0/repos/<id>`: 429 RESOURCE_EXHAUSTED)
- **Related:** [ADR 0003](0003-databricks-free-edition-limits.md) (Free Edition limits),
  `docs/runbooks/databricks_bundle.md`, `docs/runbooks/deploy.md`, the stopgap in PR #75

## Context

The prod Databricks job `bank_health_pipeline` runs its notebooks from a **Git folder**: a copy
of this repository inside the workspace, at `/Users/<me>/bank-health-data-platform`. A Git folder
doesn't update itself, so every Monday `sync_databricks_job` asks Databricks to pull `main` into it
(`PATCH /api/2.0/repos/<id>`), and only then starts the job.

That one call has failed the weekly run twice: Databricks answered 429 RESOURCE_EXHAUSTED
("Cannot create the resource, please try again later") three times in a row, with no compute used
that day. A **Pull** in the browser worked straight after. Databricks doesn't document a Free
Edition limit for this; it behaves like a limit on Git pulls made through the API, separate from the
daily compute quota. Whatever the cause, the weekly run depends on a Git operation that we can't
make reliable from our side.

The Git folder also has a quieter problem: it pulls the **newest** `main`, not the commit deployed
on the VM. Between a merge and its approved deploy, the job can run notebooks that the VM's DAG
code hasn't caught up with, without anyone approving that.

Since Phase 4 the job **definition** is already deployed as code by the Databricks Asset Bundle
(`databricks.yml`, its own workflow, after the `production` approval). Only the notebooks still
come from the Git folder.

## Decision

1. **The bundle deploys the notebooks.** The prod target syncs `databricks/notebooks/**` into the
   bundle's workspace folder (`/Workspace/Users/<me>/.bundle/bank_health/prod/files`), and the job's
   `notebook_root` points there. The files are notebooks already (`# Databricks notebook source`),
   and `%run ./_common` keeps working because the layout is kept.
2. **The weekly run stops touching Git.** `sync_databricks_job` no longer pulls the Git folder in
   prod; it only checks that the job exists and is bundle-managed, as it does now. The weekly run
   makes no Repos API calls at all.
3. **One approval deploys everything.** The bundle deploy becomes a step of the existing VM deploy
   (`deploy.yml` → `deploy/deploy.sh`), on the same approved commit, behind the same single
   `production` approval. The separate "Databricks bundle (prod)" workflow is retired. The VM's DAG
   code, the job definition and the notebooks then always change together, and only when you
   approve.
4. **The plan guard stays.** Before deploying, the step runs `databricks bundle plan -t prod` and
   refuses any plan that would add or delete a job; only updates may go through (as today).
5. **Dev first, the same way.** The dev target also deploys its notebooks with the bundle
   (`databricks bundle deploy -t dev --profile bank-health` from the PC before a dev run), and the
   dev pipeline stops uploading them itself. So the prod pattern is tested in dev before prod.

## How it would roll out

1. **Dev:** switch the dev target, deploy from the PC, run one dev pipeline (small slice, not on a
   Monday). Check: the job runs from `.bundle/.../files`, `%run` works, the run passes.
2. **Prod deploy step:** add the bundle step to `deploy.sh` (the Databricks CLI pinned on the VM,
   its token from OCI Vault), with the plan guard. Merge, approve the deploy on a day that isn't
   Monday, and confirm the job's notebook paths changed and nothing was added or deleted.
3. **Two weekly runs** from bundle files. The Git folder stays untouched as a fallback: if
   something is wrong, pointing `notebook_root` back to it is a one-line revert.
4. **Then remove the Git folder** (your decision when the time comes; it can be re-created from
   GitHub in a minute).

## Alternatives considered

- **Keep the Git folder, with the stopgap (PR #75).** Skip the pull when the folder is already at
  the deployed commit, back off for minutes on a 429, then ask for a manual pull. This makes most
  weeks safe, but any week with notebook changes still depends on the Repos API at 06:00. It is
  the right bridge, not the end state.
- **A separate bundle workflow on merge to main** (the first idea). Two approvals per change, or
  notebooks going live while the VM is still on the old DAG code (or the reverse). Rejected in
  favour of the single deploy.
- **Let the job check out the code itself** (`git_source` on the job, branch `main`). Databricks
  clones the repository at the start of every run: still a Git operation inside the weekly run,
  likely under the same Free Edition limits, and it runs whatever is on `main`, deployed or not.
- **Upload the notebooks from Airflow at run time** (what dev does now). No Repos API, but the
  notebooks would still change during the weekly run instead of at deploy time, outside the
  approval.

## Consequences

- **Good:** the weekly run no longer depends on Databricks' Git integration; the job runs exactly
  the approved commit's notebooks; one approval covers the whole deploy; the stopgap code in
  `sync_databricks_job` (the deployed-commit check and the 429 back-off) can be removed.
- **Cost:** the VM needs the Databricks CLI (pinned version) and a token for it. The bundle token
  expires every 90 days and is already tracked in `ops/credentials.yml`; it would move into OCI
  Vault with the other prod secrets. A notebook-only fix now needs a VM deploy, which is a few
  minutes and already the normal path.
- **Lost:** "open the Git folder and see which commit runs". Replaced by the bundle's deployment
  record and a `deployed_commit` tag on the job, to be confirmed in the dev step.
- **Risk:** the bundle uploads files through the workspace API, which may have its own Free
  Edition limits. If it fails, it fails during a deploy you are watching, and re-running the
  deploy is safe; it can no longer stop a Monday run.

## Implementation

- **Dev step:** PR #84 (7 Dec 2026). The dev target deploys its notebooks; the dev pipeline only
  checks them.
- **Prod step:** `deploy/bundle_deploy.sh`, run by `deploy.sh` after the Vault fetch and before the
  containers. Two details differ from the text above: the VM reuses the prod Databricks token
  Airflow already uses (`prod-databricks-token` in OCI Vault), so no deploy token moves into Vault;
  and the script installs the pinned CLI (1.28.0, SHA-256 checked) itself. The job carries a
  `deployed_commit` tag. The stopgap code from PR #75 and the "Databricks bundle (prod)" workflow
  are removed. Runbooks: `docs/runbooks/deploy.md` ("The Databricks step", including the one-time
  re-run of the first deploy) and `docs/runbooks/databricks_bundle.md`.

## Conclusion

_To be written by Martins._
