# Custom Airflow image for the Bank Health pipeline.
#
# The Airflow version is written ONCE, in this FROM line (Dependabot updates it). The official image
# sets AIRFLOW_VERSION itself, so the pip install and the constraints file below always follow it.
# (On 30 Nov 2026 a second version line here was missed by a Dependabot bump: a 3.4.0 base image
# got Airflow 3.3.2 pip-installed on top.) ingestion/tests/test_airflow_image.py checks that no
# other Airflow version creeps in and that the compose image tags match this line.
FROM apache/airflow:3.4.0-python3.12

# 1. Providers + libraries, pinned by Airflow's tested constraints file for this exact version.
#    The last line fails the build if pip ever installed a different Airflow than the base image's.
COPY requirements.txt /tmp/requirements.txt
RUN PY="$(python -c 'import sys; print("%d.%d" % sys.version_info[:2])')" \
 && pip install --no-cache-dir "apache-airflow==${AIRFLOW_VERSION}" -r /tmp/requirements.txt \
        --constraint "https://raw.githubusercontent.com/apache/airflow/constraints-${AIRFLOW_VERSION}/constraints-${PY}.txt" \
 && python -c "import airflow, os; assert airflow.__version__ == os.environ['AIRFLOW_VERSION'], airflow.__version__"

# 2. dbt in its own virtualenv so its dependencies can't clash with Airflow's.
#    Cosmos is pointed at /home/airflow/dbt_venv/bin/dbt. Same versions as requirements-dbt.txt
#    (CI's dbt); ingestion/tests/test_airflow_image.py keeps the two equal.
RUN python -m venv /home/airflow/dbt_venv \
 && /home/airflow/dbt_venv/bin/pip install --no-cache-dir dbt-core==1.12.7 dbt-snowflake==1.12.5

# 3. Startup wrapper that turns plain .env values into Airflow connections
COPY --chmod=755 include/entrypoint.sh /opt/airflow/include/entrypoint.sh
COPY --chmod=644 include/load_secrets.sh /opt/airflow/include/load_secrets.sh
COPY --chmod=755 include/db_conn.sh /opt/airflow/include/db_conn.sh
COPY include/connections_from_env.py /opt/airflow/include/connections_from_env.py

ENV PYTHONPATH=/opt/airflow \
    DBT_EXECUTABLE=/home/airflow/dbt_venv/bin/dbt

ENTRYPOINT ["/usr/bin/dumb-init", "--", "/opt/airflow/include/entrypoint.sh"]
