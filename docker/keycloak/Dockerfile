# Keycloak 26.x pre-built for Postgres + health endpoints so production `start --optimized` runs
# cleanly on a read-only root filesystem (ADR-0009). Base images are digest-pinned in docker/versions.env.
ARG KEYCLOAK_IMAGE
ARG UBI_IMAGE

FROM ${KEYCLOAK_IMAGE} AS keycloak

# KEYCLOAK_IMAGE is UBI 9 micro (no package manager) and is rebuilt only now and then, so the RHEL
# fixes published since are installed into a copy of its root with the dnf of a full UBI 9. The
# upgrade runs against Keycloak's own RPM database, which is what image scanners read.
FROM ${UBI_IMAGE} AS os-updates
COPY --from=keycloak / /mnt/rootfs
RUN dnf --installroot /mnt/rootfs --releasever 9 --setopt install_weak_deps=false --nodocs -y upgrade \
 && dnf --installroot /mnt/rootfs clean all

FROM scratch
COPY --from=os-updates /mnt/rootfs/ /
# The runtime settings of KEYCLOAK_IMAGE, which `FROM scratch` does not inherit.
ENV LANG=en_US.UTF-8 KC_RUN_IN_CONTAINER=true
USER 1000
EXPOSE 8080 8443 9000

COPY docker/keycloak/realm-mesh.json /opt/keycloak/conf/realm-mesh.json.tpl
COPY --chmod=0755 docker/keycloak/entrypoint.sh /opt/keycloak/bin/mesh-entrypoint.sh
COPY --chmod=0755 docker/keycloak/healthcheck.sh /opt/keycloak/bin/mesh-healthcheck.sh

RUN /opt/keycloak/bin/kc.sh build --db=postgres --health-enabled=true

ENTRYPOINT ["/opt/keycloak/bin/mesh-entrypoint.sh"]
CMD ["start", "--optimized", "--import-realm"]
