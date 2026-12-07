# Runbook: deploying to the prod VM

Production changes reach the Oracle VM in one way only: a pull request is merged into `main`,
CI passes on `main`, **you approve the deployment in GitHub**, and a GitHub Actions runner on the
VM runs `deploy/deploy.sh`. No one deploys by copying files or editing code on the VM.

```
merge PR -> CI on main (all 8 checks) -> Deploy workflow waits -> you approve ("production")
        -> runner on the VM -> sudo -u deploy deploy.sh <sha>
        -> fast-forward to that sha -> docker compose build -> up -d -> smoke check
```

| Piece | Where |
|---|---|
| Workflow | [.github/workflows/deploy.yml](../../.github/workflows/deploy.yml) |
| Deploy script | [deploy/deploy.sh](../../deploy/deploy.sh), run as `deploy` |
| Smoke check | [deploy/smoke_check.sh](../../deploy/smoke_check.sh): services healthy, `environment=prod`, DAG loaded with no import errors |
| sudo rule | [deploy/sudoers.bank-health-deploy](../../deploy/sudoers.bank-health-deploy) |

`deploy.sh` refuses unless:
- it runs as `deploy`;
- the commit is exactly the current `main`;
- the checkout has no local changes;
- it can fast-forward;
- **no `bank_health_weekly` run is in progress** (restarting the scheduler would kill running
  tasks). Re-run the deploy afterwards.

## One-time setup

### A. GitHub settings (you, in the browser)

1. **Never run fork workflows without your approval.** Settings → Actions → General →
   *Approval for running fork pull request workflows from contributors* →
   **Require approval for all external contributors** → Save.
2. **The `production` environment.** Settings → Environments → New environment → `production`:
   - **Required reviewers:** add `martinogie`. Leave *Prevent self-review* **off**, so you can
     approve your own deploys.
   - **Deployment branches and tags:** *Selected branches and tags* → add the rule `main`.
   - **Untick** *Allow administrators to bypass configured protection rules*: you are the only
     admin, so with it ticked approval is optional, not required.
   - Click **Save protection rules**, then check it was saved (a missed save once let a deploy
     run without approval):
     ```bash
     gh api repos/martinogie/bank-health-data-platform/environments/production \
       -q '"bypass=\(.can_admins_bypass)", (.protection_rules[] | "\(.type) \([.reviewers[]?.reviewer.login] | join(","))")'
     # expect: bypass=false, branch_policy, required_reviewers martinogie
     ```
3. Leave the switch off until the runner exists: the repository variable `DEPLOY_ENABLED` is
   created in step C.4.

### B. The runner user on the VM (as `ubuntu`)

```bash
# Its own user: no password, NOT in the docker group (docker access = root on this machine)
sudo adduser --disabled-password --gecos "" gh-runner
id gh-runner   # groups: gh-runner only

# The one command it may run as deploy
sudo visudo -f /etc/sudoers.d/bank-health-deploy
#   paste the line from deploy/sudoers.bank-health-deploy, save
sudo visudo -c                                    # "parsed OK"
sudo -u gh-runner sudo -n -l                      # lists only the deploy.sh rule
sudo -u gh-runner sudo -n -H -u deploy /srv/bank-health/app/deploy/deploy.sh not-a-sha
#   DEPLOY REFUSED: usage: deploy.sh <40-character commit sha>   <- the rule works, the script checks
```

The secrets stay unreadable to the runner:

```bash
sudo -u gh-runner cat /srv/bank-health/secrets/.env   # Permission denied (expected)
```

### C. Register the runner (you; the token is shown once)

1. GitHub → Settings → Actions → Runners → **New self-hosted runner** → **Linux**, **ARM64**.
   The page shows download, checksum and configure commands, with a one-time registration
   token. The token is for that page only: don't paste it anywhere else.
2. On the VM, as the runner user (`sudo -iu gh-runner`), run the page's **Download** commands
   (including the checksum check) in `~/actions-runner`. Then configure:
   ```bash
   cd ~/actions-runner
   ./config.sh --url https://github.com/martinogie/bank-health-data-platform \
     --token <token from the page> --name oracle-vm --labels prod --unattended
   ```
   GitHub adds `self-hosted`, `Linux` and `ARM64` itself; `--labels prod` adds the fourth label.
3. Install it as a service that starts on boot (back as `ubuntu`):
   ```bash
   cd /home/gh-runner/actions-runner
   sudo ./svc.sh install gh-runner
   sudo ./svc.sh start
   sudo ./svc.sh status    # active (running)
   ```
   GitHub → Settings → Actions → Runners shows `oracle-vm` as **Idle**, with labels
   `self-hosted, Linux, ARM64, prod`.
4. **Switch deploys on:** Settings → Secrets and variables → Actions → **Variables** → New
   repository variable `DEPLOY_ENABLED` = `true`.

## Deploying

- **After a merge:** CI runs on `main`. When it is green, the *Deploy* run appears in the Actions
  tab, "Waiting for review". Open it → **Review deployments** → tick `production` → **Approve and
  deploy**. The log shows `BUNDLE DEPLOYED (prod)` and ends with `smoke check passed` and
  `DEPLOYED <sha>`.
- **By hand** (e.g. after the VM was rebuilt): Actions → *Deploy* → **Run workflow** on `main`,
  then approve as above.
- **Don't approve on a Monday morning** before the weekly run has finished: the deploy would be
  refused anyway while the run is in progress.
- **A deploy failed?** The log says why (`DEPLOY REFUSED: ...` or `SMOKE CHECK FAILED: ...`).
  The stack keeps running the previous image if the build failed. If the smoke check failed,
  fix forward with a pull request, or roll back (below). `BUNDLE DEPLOY REFUSED: ...`: see
  [databricks_bundle.md](databricks_bundle.md), "If something goes wrong"; the containers were
  not touched.

## The Databricks step (ADR 0011)

Every deploy also deploys the Databricks Asset Bundle to prod: `deploy.sh` runs
`deploy/bundle_deploy.sh` after the Vault fetch and before the containers. It uploads
`databricks/notebooks` from the commit being deployed to the bundle's prod folder
(`/Workspace/Users/<me>/.bundle/bank_health/prod/files`) and points the job `bank_health_pipeline`
at it, so the Monday run uses exactly the approved commit's notebooks and makes no Git call.

- **CLI:** Databricks CLI 1.28.0 (`linux_arm64`), installed by the script on first use into
  `/srv/bank-health/tools/databricks-cli/1.28.0/`, after checking the release zip's SHA-256. To
  upgrade: change `version` and `sha256` in `bundle_deploy.sh` (the checksum from the release's
  `SHA256SUMS` file), test a plan from the PC, merge.
- **Credentials:** the prod Databricks token Airflow already uses (OCI Vault `prod-databricks-token`,
  read from RAM) and `DATABRICKS_HOST` from the secrets `.env`. Never printed; no extra secret.
- **Guard:** `bundle plan -t prod` must say `0 to add, N to change, 0 to delete`, or nothing is
  deployed.
- **Order:** if the bundle step fails, the deploy stops before the containers are rebuilt: the
  stack and the job's previous notebooks stay as they were. Re-running the deploy is safe.

### First deploy of ADR 0011 (once)

`deploy.sh` is read into memory before the fast-forward, so the deploy that **adds** the bundle
step still runs the old script: it updates the containers but doesn't deploy the bundle. The new
code then expects notebooks that aren't there yet. So, the day it's merged (not a Monday morning):

1. Approve the *Deploy* run as usual. It ends with `DEPLOYED <sha>`, but no `BUNDLE DEPLOYED` line.
2. Open the same run → **Re-run all jobs** → approve again. This time the new `deploy.sh` runs:
   the log shows the CLI install, the plan (`0 to add, 1 to change, 0 to delete`) and
   `BUNDLE DEPLOYED (prod)`, then `DEPLOYED <sha>`. (If `main` moved in between, approve the newer
   run instead.)
3. Check in Databricks → *Jobs & Pipelines* → `bank_health_pipeline` → *Tasks*: the notebook paths
   are under `.bundle/bank_health/prod/files/databricks/notebooks`, and the job's tags include
   `deployed_commit` = the deployed commit. Still one job of that name.

If step 2 is forgotten, the Monday run fails at `sync_databricks_job` with "no notebooks deployed
at ...: ... re-run the latest Deploy workflow run"; do that, then clear the task with downstream.

## Upgrading Airflow (a new version in the Dockerfile's FROM line)

An Airflow upgrade also **migrates the metadata database** when the containers start
(`airflow-init` runs `db migrate`), and that can't be undone by deploying the old image. So:

1. **Test first:** the new image's migration and apiserver against a copy of a real metadata
   database (done for 3.3.2 → 3.4.0 on 30 Nov 2026, with a copy of the dev database).
2. **Back up the prod database just before approving the deploy** (as `deploy` on the VM, no run in
   progress):
   ```bash
   cd /srv/bank-health/app/airflow
   docker compose exec -T postgres pg_dump -U airflow -d airflow -Fc -f /tmp/airflow-before-upgrade.dump
   docker compose cp postgres:/tmp/airflow-before-upgrade.dump /srv/bank-health/var/
   ls -l /srv/bank-health/var/airflow-before-upgrade.dump
   ```
   It holds encrypted values and the admin password hash: treat it like a secret; delete it once the
   next weekly run has passed.
3. **Approve the deploy**, and check the log ends with `DEPLOYED <sha>`.
4. **Rollback** (only if the new version can't be fixed forward): revert the upgrade PR and deploy
   it, then restore the dump (`pg_restore --clean --if-exists --no-owner`, Airflow services
   stopped, as in [cutover_and_rollback.md](cutover_and_rollback.md) step 5), because the old
   version can't read the migrated database.

The Airflow version is written only in the `FROM` line; `ingestion/tests/test_airflow_image.py`
keeps it that way (on 30 Nov 2026 a Dependabot bump changed `FROM` but not a second version line,
and the mixed image's apiserver failed to start in prod).

## Rolling back a bad deploy

Preferred: revert the pull request on GitHub (*Revert* button), merge the revert, approve the
deploy. In an emergency, as `deploy` on the VM:

```bash
cd /srv/bank-health/app
git log --oneline -5                       # find the last good commit
git reset --hard <good sha>                # the next normal deploy fast-forwards from here
deploy/bundle_deploy.sh                    # the notebooks and job of that commit (ADR 0011)
cd airflow && docker compose build && docker compose up -d --wait && ../deploy/smoke_check.sh
```

Then fix `main` by a pull request, as usual.

## Security: why the runner never runs on pull requests

The repository is public, and GitHub advises using self-hosted runners only with private
repositories. A pull request from a fork can contain *its own* workflow file that asks for
`runs-on: [self-hosted, prod]`. If that ran, a stranger's code would run on the prod VM. The
defences:

1. **Never approve a workflow run from a fork.** With setting A.1, fork pull requests from
   external contributors don't run any workflow until you approve them. If you ever see
   "Approve and run" on someone else's pull request, don't click it. Close the pull request if
   it touches `.github/`.
2. **Our deploy workflow has no `pull_request` trigger.** `workflow_run` always uses the workflow
   file on `main`, and the job checks that the trigger was a push to `main`.
3. **The `production` environment needs your approval** and allows only `main`.
4. **The runner has almost no power.** User `gh-runner` isn't in the docker group, can't read
   `/srv/bank-health/secrets`, and can run exactly one program as `deploy`: `deploy.sh`, which
   only fast-forwards to the current `main`. Everything it deploys has passed CI and review.

What remains: someone who controls `main` (i.e. your GitHub account) controls the VM. Protect the
account with two-factor authentication.

## If the runner or the VM may be compromised: remove it fast

Do the first two steps at once. They take about two minutes.

1. **GitHub (stop new jobs):**
   - Settings → Secrets and variables → Actions → Variables → set `DEPLOY_ENABLED` to `false`.
   - Settings → Actions → Runners → `oracle-vm` → **Remove runner** (use *force remove* if it
     says the runner is busy).
   - If you suspect more: Settings → Actions → General → **Disable actions** for the
     repository until you're done.
2. **VM (as `ubuntu`):**
   ```bash
   sudo systemctl stop 'actions.runner.*'
   cd /home/gh-runner/actions-runner && sudo ./svc.sh uninstall
   sudo pkill -u gh-runner || true
   sudo rm -f /etc/sudoers.d/bank-health-deploy
   sudo deluser --remove-home gh-runner
   ```
3. **Look around:**
   - `last -a | head`
   - `sudo journalctl -u ssh --since "-7 days" | grep Accepted`
   - `sudo crontab -l; sudo -u deploy crontab -l`
   - `cat /home/*/.ssh/authorized_keys`
   - `docker ps -a` (anything you don't recognise?)
4. **Rotate the secrets** if anything beyond the runner user might have been reached:
   - the Snowflake prod key pair (new pair; `ALTER USER SVC_BANK_PIPELINE SET RSA_PUBLIC_KEY_2`,
     switch, then `UNSET RSA_PUBLIC_KEY`);
   - the Databricks token;
   - the Slack and Discord webhooks;
   - the Airflow admin password.
5. **When in doubt, rebuild:** terminate the VM and set up a new one with
   [oracle_vm_setup.md](oracle_vm_setup.md). The PC rollback stack can run prod meanwhile (the cutover runbook, added with the cutover
   step, covers switching back).
