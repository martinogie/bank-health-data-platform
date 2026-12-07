#!/usr/bin/env bash
# Deploy the Databricks Asset Bundle (databricks.yml) to PROD from this machine (ADR 0011).
#
# Called by deploy.sh after the fast-forward and the Vault fetch, before the containers are rebuilt:
#     deploy/bundle_deploy.sh
# It uploads databricks/notebooks from this checkout (the commit being deployed) to the bundle's
# prod folder and points the prod job at them. The weekly run then only checks they are there: it
# makes no Git folder or Repos API call. See docs/runbooks/databricks_bundle.md.
#
#   - The Databricks CLI is pinned (version + SHA-256 of the release zip) and installed under
#     /srv/bank-health/tools on first use. A wrong checksum stops the deploy.
#   - Token: the prod Databricks token Airflow uses (OCI Vault prod-databricks-token, in RAM at
#     /run/bank-health/env/DATABRICKS_TOKEN; in .env mode, DATABRICKS_TOKEN from the secrets .env).
#     Host: DATABRICKS_HOST from the same secrets .env. Neither is ever printed.
#   - validate, then plan: it refuses a plan that would add or delete anything (the prod job is
#     bound to the bundle; a plan that adds a job would make a duplicate, one that deletes would
#     remove the real job). Only then deploy.
set -euo pipefail

main() {
    local app=/srv/bank-health/app
    local version=1.28.0
    local sha256=ebada2988bbf7396879b30e17001d5b0ed7673cf1c7013f4ce27ccb80710fa76  # linux_arm64.zip
    local zip="databricks_cli_${version}_linux_arm64.zip"
    local url="https://github.com/databricks/cli/releases/download/v${version}/${zip}"
    local tools=/srv/bank-health/tools/databricks-cli
    local cli="$tools/$version/databricks"

    fail() { echo "BUNDLE DEPLOY REFUSED: $*" >&2; exit 1; }

    [ "$(id -un)" = "deploy" ] || fail "must run as the deploy user, not $(id -un)"
    [ "$(uname -m)" = "aarch64" ] || fail "the pinned CLI is the linux_arm64 build; this machine is $(uname -m)"

    # --- the pinned CLI ---
    if [ ! -x "$cli" ] || [ "$("$cli" --version 2>/dev/null)" != "Databricks CLI v${version}" ]; then
        echo "installing Databricks CLI ${version} into $tools/$version"
        local tmp
        tmp="$(mktemp -d)"
        # shellcheck disable=SC2064  # expand now: tmp is local to main
        trap "rm -rf '$tmp'" EXIT
        curl -fsSL --proto '=https' --retry 3 -o "$tmp/$zip" "$url" || fail "could not download $url"
        echo "$sha256  $tmp/$zip" | sha256sum -c --quiet - \
            || fail "checksum mismatch for $zip: not installed"
        mkdir -p "$tmp/x"
        /srv/bank-health/venv/bin/python -I -m zipfile -e "$tmp/$zip" "$tmp/x" \
            || fail "could not unpack $zip"
        [ -f "$tmp/x/databricks" ] || fail "$zip has no databricks binary"
        mkdir -p "$tools/$version"
        install -m 0755 "$tmp/x/databricks" "$cli.new"
        mv -f "$cli.new" "$cli"
    fi
    "$cli" --version

    # --- host and token (values never printed) ---
    local env_file
    env_file="$(sed -n 's/^BANK_HEALTH_ENV_FILE=//p' "$app/airflow/.env" 2>/dev/null | tail -n 1)"
    env_file="${env_file:-$app/.env}"
    [ -r "$env_file" ] || fail "cannot read the secrets .env ($env_file)"
    DATABRICKS_HOST="$(sed -n 's/^DATABRICKS_HOST=//p' "$env_file" | tail -n 1 | tr -d '"'"'"'\r')"
    [ -n "$DATABRICKS_HOST" ] || fail "DATABRICKS_HOST is not set in $env_file"
    local token_file=/run/bank-health/env/DATABRICKS_TOKEN
    if grep -q '^BANK_HEALTH_RUNTIME_SECRETS_DIR=.' "$app/airflow/.env" 2>/dev/null; then
        [ -s "$token_file" ] || fail "no Databricks token in $token_file (Vault fetch first)"
        DATABRICKS_TOKEN="$(cat "$token_file")"
    else
        DATABRICKS_TOKEN="$(sed -n 's/^DATABRICKS_TOKEN=//p' "$env_file" | tail -n 1 | tr -d '"'"'"'\r')"
    fi
    [ -n "$DATABRICKS_TOKEN" ] || fail "no Databricks token found"
    # Only these two: no ~/.databrickscfg profile can take over.
    export DATABRICKS_HOST DATABRICKS_TOKEN
    export DATABRICKS_CONFIG_FILE=/dev/null

    # --- validate, plan (guarded), deploy ---
    cd "$app"
    "$cli" bundle validate -t prod >/dev/null || fail "bundle validate failed"
    local plan
    plan="$("$cli" bundle plan -t prod)" || fail "bundle plan failed"
    echo "$plan"
    grep -Eq "Plan: 0 to add, [0-9]+ to change, 0 to delete" <<<"$plan" \
        || fail "the plan would add or delete something (or its format changed); nothing deployed"
    "$cli" bundle deploy -t prod --auto-approve || fail "bundle deploy failed"
    echo "BUNDLE DEPLOYED (prod) from $(git rev-parse --short HEAD)"
}

main "$@"
exit $?
