# Keycloak 26.x pre-built for Postgres + health endpoints so production `start --optimized` runs
# cleanly on a read-only root filesystem (ADR-0009). Base image is digest-pinned in docker/versions.env.
ARG KEYCLOAK_IMAGE
FROM ${KEYCLOAK_IMAGE}

COPY docker/keycloak/realm-mesh.json /opt/keycloak/conf/realm-mesh.json.tpl
COPY --chmod=0755 docker/keycloak/entrypoint.sh /opt/keycloak/bin/mesh-entrypoint.sh
COPY --chmod=0755 docker/keycloak/healthcheck.sh /opt/keycloak/bin/mesh-healthcheck.sh

RUN /opt/keycloak/bin/kc.sh build --db=postgres --health-enabled=true

ENTRYPOINT ["/opt/keycloak/bin/mesh-entrypoint.sh"]
CMD ["start", "--optimized", "--import-realm"]
