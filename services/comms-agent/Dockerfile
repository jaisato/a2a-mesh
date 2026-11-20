# comms-agent image. Build context: the repository root, so Maven can copy contracts/ into the
# classpath (see the root .dockerignore). Both base images are digest-pinned in docker/versions.env
# and passed as build args; Compose reads that file through `make` (--env-file).
ARG MAVEN_IMAGE
ARG JRE_IMAGE

FROM ${MAVEN_IMAGE} AS build
WORKDIR /src
COPY contracts/ contracts/
COPY services/comms-agent/pom.xml services/comms-agent/
COPY services/comms-agent/.mvn/ services/comms-agent/.mvn/
COPY services/comms-agent/src/main/ services/comms-agent/src/main/
# Tests, Spotless and JaCoCo run in `make ci`; the image only packages. The extracted layout runs
# on a plain classpath (faster start, and HealthCheck needs no Spring).
RUN --mount=type=cache,target=/root/.m2 \
    mvn -B -ntp -f services/comms-agent/pom.xml -Dmaven.test.skip=true -Dspotless.check.skip=true \
      -Djacoco.skip=true package \
 && cp services/comms-agent/target/comms-agent-*.jar /tmp/app.jar \
 && java -Djarmode=tools -jar /tmp/app.jar extract --destination /app

FROM ${JRE_IMAGE}
RUN groupadd --system --gid 10001 comms \
 && useradd --system --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin comms
COPY --from=build /app/ /app/
USER 10001:10001
# Container-aware heap, leaving room for metaspace, threads and the health check JVM; the root
# filesystem can be read-only because the JVM and Tomcat only write to /tmp.
ENV JAVA_TOOL_OPTIONS="-XX:MaxRAMPercentage=60 -XX:+ExitOnOutOfMemoryError -Djava.io.tmpdir=/tmp" \
    MESH_AGENT_PORT=8080
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=5s --start-period=60s --retries=3 \
  CMD ["java", "-Xmx16m", "-Xss256k", "-XX:+UseSerialGC", "-XX:TieredStopAtLevel=1", "-cp", "/app/app.jar", "com.jasato.mesh.comms.HealthCheck"]
ENTRYPOINT ["java", "-jar", "/app/app.jar"]
