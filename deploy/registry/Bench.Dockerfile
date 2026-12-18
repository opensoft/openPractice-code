ARG BENCH_IMAGE
FROM ${BENCH_IMAGE}

WORKDIR /home/frappe/frappe-bench
COPY --chown=1000:0 pyproject.toml apps/open_practice/
COPY --chown=1000:0 src/open_practice/ apps/open_practice/src/open_practice/
COPY --chown=1000:0 src/claimlab/ apps/open_practice/src/claimlab/
RUN env/bin/pip install --disable-pip-version-check --no-deps -e apps/open_practice
