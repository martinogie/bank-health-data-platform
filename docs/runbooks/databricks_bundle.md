# Runbook: the Databricks jobs and notebooks as code (Asset Bundle)

Phase 4, PR 9, and [ADR 0011](../adr/0011-deploy-notebooks-with-the-bundle.md). `databricks.yml`
defines the two Databricks jobs and deploys their notebooks; the bundle **owns** them:

| Target | Job | Deployed by |
|---|---|---|
| dev | `bank_health_pipeline_dev` | Martins' PC: `databricks bundle deploy -t dev --profile bank-health` |
| prod | `bank_health_pipeline` | every VM deploy (`deploy/bundle_deploy.sh`, run by `deploy.sh`), after the `production` approval |

Both existing jobs were **bound** to the bundle (6 Nov 2026), so deploys update them; nothing is
recreated and no duplicate appears. Bundle-managed jobs are locked in the Databricks UI
(`UI_LOCKED`): change them in `databricks.yml`, not by hand.

How the notebooks reach the workspace ([ADR 0011](../adr/0011-deploy-notebooks-with-the-bundle.md)):

- **dev:** the bundle uploads `databricks/notebooks` from the checkout to
  `/Workspace/Users/<me>/.bundle/bank_health/dev/files/databricks/notebooks`, and the dev job runs
  them from there. Deploy before every dev run: `databricks bundle deploy -t dev --profile bank-health`.
- **prod:** the same, to `.bundle/bank_health/prod/files`, from the commit the VM is deploying
  (details in [deploy.md](deploy.md), "The Databricks step").

In both, `sync_databricks_job` only **checks** the notebooks and the job are there (and says how to
deploy if not); it makes no Git folder or Repos API call and never rewrites the job. The job's tag
`deployed_commit` shows which commit its notebooks came from.

The old prod Git folder (`/Users/<me>/bank-health-data-platform`) is no longer used. It stays, untouched,
for two weekly runs as the fallback (revert the ADR 0011 prod-step PR and deploy: the job goes back
to it). Removing it afterwards is Martins' decision.

## Change the job definition

1. Edit `databricks.yml` (and `ingestion/databricks_jobs.py`'s `NOTEBOOK_TASKS` /
   `ENVIRONMENT_VERSION`: a unit test keeps the two the same).
2. Dev: `databricks bundle plan -t dev --profile bank-health`, then `databricks bundle deploy -t dev
   --profile bank-health`.
3. Prod: merge to main and approve the VM deploy. `bundle_deploy.sh` runs `validate`, `plan` (it
   **refuses** any plan that would add or delete a job: only updates may go through), then deploys.

## Credentials

- **dev:** the CLI login profile `bank-health` on the PC (`databricks auth login --profile bank-health`
  when it expires).
- **prod:** the VM uses the token Airflow already uses (OCI Vault `prod-databricks-token`) and
  `DATABRICKS_HOST` from the secrets `.env`; no separate deploy token.

Until 7 Dec 2026 prod was deployed by a GitHub workflow ("Databricks bundle (prod)") with its own
token. That workflow is retired. After the first prod deploy from the VM has passed, Martins
revokes that token in Databricks (Settings → Developer → Access tokens: `bank-health bundle deploy
(GitHub)`) and deletes the `production` environment secrets `DATABRICKS_TOKEN_BUNDLE` and
`DATABRICKS_HOST` in GitHub.

## Done on 6 Nov 2026

- `databricks bundle validate`: dev and prod OK (warning "no files to sync": expected).
- Dev: bound; plan **0 to add, 1 to change, 0 to delete**; **one dev deploy** (0 created, 1 changed,
  0 deleted; still 2 jobs). The dev job's settings before and after differ only in the bundle
  marker (`deployment`, `edit_mode`) and the order Databricks lists the tasks in; 0 field
  differences in any task.
- Prod: bound (the prod job unchanged by it); plan **0 to add, 1 to change, 0 to delete**. The prod
  deploy itself goes through the GitHub approval.

## If something goes wrong

| You see | Do this |
|---|---|
| `sync_databricks_job` fails: `no job named ... deploy the bundle` | the job was deleted or renamed; deploy the bundle for that target |
| `sync_databricks_job` fails: `no notebooks deployed at ...` | prod: re-run the latest *Deploy* workflow run (deploy.md, "First deploy of ADR 0011"); dev: `databricks bundle deploy -t dev --profile bank-health`. Then clear the task with downstream |
| The deploy log says `BUNDLE DEPLOY REFUSED: checksum mismatch` | the downloaded CLI isn't the pinned release: nothing was installed or deployed. Don't change the checksum to make it pass; check the release page and the `sha256` in `bundle_deploy.sh` |
| The deploy log says `BUNDLE DEPLOY REFUSED: the plan would add or delete something` | the binding is lost (e.g. the bundle state folder was deleted): bind again, `databricks bundle deployment bind pipeline <job id> -t prod`, then re-run |
| A job must be changed urgently by hand | `databricks bundle deployment unbind pipeline -t <target>` unlocks it; bind again afterwards |
