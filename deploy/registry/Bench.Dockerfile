ARG BENCH_IMAGE
FROM ${BENCH_IMAGE}

WORKDIR /home/frappe/frappe-bench
COPY --chown=1000:0 . apps/open_practice/
RUN env/bin/pip install --disable-pip-version-check --no-deps -e apps/open_practice
