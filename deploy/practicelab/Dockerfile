ARG FRAPPE_BASE_IMAGE=frappe/erpnext:v15.127.0@sha256:5892977201bf5c40146f39f5ecaa84c43a626d1652153c2187ef3b645f859f67
FROM ${FRAPPE_BASE_IMAGE}

USER frappe
WORKDIR /home/frappe/frappe-bench
ARG INCLUDE_OPENHR=0
ARG INCLUDE_REGISTRY_STAFF=0
RUN if [ "$INCLUDE_OPENHR" = "1" ]; then \
      git init -q apps/hrms && \
      git -C apps/hrms fetch --depth 1 https://github.com/opensoft/openHR.git 0a54d2c7b8b6043e2705b6f557b6ed65260670dd && \
      git -C apps/hrms checkout -q --detach FETCH_HEAD && \
      env/bin/pip install -e apps/hrms; \
    fi
COPY --chown=1000:1000 pyproject.toml apps/open_practice/
COPY --chown=1000:1000 src/open_practice/ apps/open_practice/src/open_practice/
COPY --chown=1000:1000 src/claimlab/ apps/open_practice/src/claimlab/
COPY --chown=1000:1000 integrations/openhr_ext/ apps/open_practice/integrations/openhr_ext/
COPY --chown=0:0 scripts/setup_openhr_t26.py apps/open_practice/scripts/
USER root
RUN chown 1000:1000 apps/open_practice/src apps/open_practice/integrations/openhr_ext \
    && chmod 0444 apps/open_practice/scripts/setup_openhr_t26.py
USER frappe
RUN env/bin/pip install --no-deps -e apps/open_practice \
    && ln -s open_practice/integrations/openhr_ext apps/openhr_ext \
    && env/bin/pip install --no-deps -e apps/openhr_ext \
    && env/bin/pip install "jsonschema==4.26.0" "rfc3339-validator==0.1.4" \
    && ln -s /home/frappe/frappe-bench/apps/open_practice/src/open_practice/public assets/open_practice

RUN if [ "$INCLUDE_REGISTRY_STAFF" = "1" ]; then \
      for asset in index.html flutter_bootstrap.js main.dart.js; do \
        if [ ! -s "assets/open_practice/registry_staff/$asset" ]; then \
          printf 'Missing registry staff asset: %s. Run deploy/registry/build-staff-web.sh first.\n' "$asset" >&2; \
          exit 1; \
        fi; \
      done && \
      env/bin/pip install --only-binary=:all: "cryptography==50.0.0"; \
    fi
