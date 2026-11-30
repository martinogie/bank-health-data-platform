"""The Airflow image has ONE Airflow version (the Dockerfile's FROM line), and CI's dbt matches the image's.

On 30 Nov 2026 Dependabot bumped `FROM apache/airflow:3.3.2` to 3.4.0 but left a second version
line (`ARG AIRFLOW_VERSION=3.3.2`), so the image pip-installed Airflow 3.3.2 on a 3.4.0 base. CI
still passed. These checks stop that, and an image tag or dbt pin drifting, from happening again.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = (ROOT / "airflow" / "Dockerfile").read_text(encoding="utf-8")


def from_version() -> str:
    froms = re.findall(r"^FROM\s+apache/airflow:(\d+\.\d+\.\d+)-python\d+\.\d+\s*$", DOCKERFILE, re.M)
    assert len(froms) == 1, f"expected one 'FROM apache/airflow:<version>-python<x.y>' line, found {froms}"
    return froms[0]


def test_the_airflow_version_is_written_only_in_the_from_line():
    from_version()
    assert not re.search(r"^\s*ARG\s+AIRFLOW_VERSION", DOCKERFILE, re.M), (
        "use the base image's AIRFLOW_VERSION"
    )
    # pip must install the base image's own version, never a literal one
    assert not re.search(r"apache-airflow==\d", DOCKERFILE)
    assert "apache-airflow==${AIRFLOW_VERSION}" in DOCKERFILE
    assert "constraints-${AIRFLOW_VERSION}/" in DOCKERFILE


def test_compose_image_tags_follow_the_from_line():
    version = from_version()
    prod = (ROOT / "airflow" / "docker-compose.yaml").read_text(encoding="utf-8")
    dev = (ROOT / "airflow" / "docker-compose.dev.yaml").read_text(encoding="utf-8")
    assert re.findall(r"^\s*image:\s*bank-health-airflow:(\S+)", prod, re.M) == [version]
    assert set(re.findall(r"bank-health-airflow:(\S+?)-dev\b", dev)) == {version}


def test_ci_dbt_matches_the_image_dbt():
    image = dict(re.findall(r"\b(dbt-core|dbt-snowflake)==([\w.]+)", DOCKERFILE))
    ci_text = (ROOT / "requirements-dbt.txt").read_text(encoding="utf-8")
    ci = dict(re.findall(r"^(dbt-core|dbt-snowflake)==([\w.]+)", ci_text, re.M))
    assert set(image) == {"dbt-core", "dbt-snowflake"}
    assert image == ci, f"airflow/Dockerfile {image} != requirements-dbt.txt {ci}"
