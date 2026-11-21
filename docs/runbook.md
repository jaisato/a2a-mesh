# Runbook de producción — a2a-mesh

Guía operativa para desplegar, actualizar, rotar claves, respaldar y diagnosticar **a2a-mesh** en un único VPS (por ejemplo Hetzner Cloud, ≥ 4 GB RAM / 2 vCPU) usando `compose.yaml` + `compose.prod.yaml`, imágenes publicadas en GHCR por tag de versión (`v*.*.*`) y Cloudflare Tunnel + Access (`infra/terraform/`).

> **Estado del despliegue**: la configuración de producción, Terraform y el workflow de release están preparados y probados en local (`make prod-smoke`), pero **no se ha aprovisionado ningún entorno remoto ni se ha empujado ningún tag de release**. El propietario decide cuándo ejecutar `terraform apply` y `git tag v0.1.0 && git push origin v0.1.0`.

---

## 1. Presupuesto de memoria y requisitos del VPS

Cifras medidas tras la suite de caos en vivo de 350 incidencias (PR 14) y topes endurecidos configurados en `compose.prod.yaml` (`memswap_limit == mem_limit`, `read_only: true`, `cap_drop: [ALL]`, rotación de logs `json-file` 3 × 10 MiB):

| Servicio | `mem_limit` | RSS medido (350 inc.) | `pids_limit` | Puerto expuesto al host |
|---|---:|---:|---:|---|
| `postgres` (7 BD) | 384 MiB | 300,5 MiB | 256 | Ninguno |
| `keycloak` | 768 MiB | 591,5 MiB | 256 | Ninguno (vía `cloudflared`) |
| `comms-agent` (Java 25) | 512 MiB | 288,4 MiB | 256 | Ninguno |
| `diagnosis-worker` (Python) | 320 MiB | 233,1 MiB | 192 | Ninguno |
| `diagnosis-agent` (Python) | 320 MiB | 165,2 MiB | 192 | Ninguno |
| `temporal` | 320 MiB | 216,6 MiB | 256 | Ninguno |
| `console` (Python) | 256 MiB | 94,1 MiB | 128 | Ninguno (vía `cloudflared`) |
| `mesh-tools` (Python) | 128 MiB | 73,7 MiB | 128 | Ninguno |
| `ops-agent` (Go scratch) | 64 MiB | 10,8 MiB | 128 | Ninguno |
| `cloudflared` | 64 MiB | ~25 MiB | 64 | Ninguno (solo salida HTTPS/QUIC) |
| **Total** | **3 136 MiB (~3,06 GiB)** | **~2,00 GiB** | — | **0 puertos abiertos** |

Requisitos en el VPS:
- Linux x86_64 con Docker Engine + Docker Compose v2, `openssl` y `uv` (solo para ejecutar `scripts/prepare-prod-secrets.sh` una vez).
- Cortafuegos del VPS (Hetzner Firewall / `ufw`): **ningún puerto entrante** salvo SSH restringido (todo tráfico web llega por el túnel saliente de `cloudflared`).

---

## 2. Primer despliegue paso a paso

### 2.1 Publicar las imágenes de release en GHCR (propietario)

El workflow [`.github/workflows/release.yml`](../.github/workflows/release.yml) construye las 4 imágenes (`python`, `comms-agent`, `ops-agent`, `keycloak`), exige paso limpio de **Trivy (`CRITICAL,HIGH`, `exit-code: 1`) antes de subir**, genera el SBOM SPDX y firma atestaciones SLSA + SBOM en GHCR:

```bash
git checkout main && git pull --ff-only
git tag -s v0.1.0 -m "release v0.1.0"
git push origin v0.1.0
```

Para comprobar el pipeline sin publicar nada, lanza `workflow_dispatch` en GitHub Actions con `dry_run=true`.

### 2.2 Aprovisionar Cloudflare Tunnel, DNS y Access (propietario)

```bash
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars   # edita IDs y correos autorizados; nunca la versiones
export CLOUDFLARE_API_TOKEN="..."              # Tunnel Write, DNS Write, Access Write
terraform init
terraform plan
terraform apply
terraform output -raw tunnel_token             # guarda en CLOUDFLARE_TUNNEL_TOKEN de .env.prod
```

Esto expone:
- `https://mesh.jasato.com` (protegido por Cloudflare Access + OIDC Keycloak) → `console:8080`.
- `https://mesh.jasato.com/avisos`, `/static` y `/.well-known/jwks.json` (política `bypass`, públicos sin login).
- `https://auth.mesh.jasato.com` → `keycloak:8080`.

### 2.3 Preparar secretos y `.env.prod` en el VPS

```bash
sudo mkdir -p -m 750 /etc/a2a-mesh
sudo cp .env.prod.example /etc/a2a-mesh/.env.prod
sudo chmod 600 /etc/a2a-mesh/.env.prod
# Rellena cada secreto (openssl rand -hex 24 para contraseñas; openssl rand -hex 32 para MESH_TEMPORAL_CODEC_KEY),
# MESH_IMAGE_TAG=v0.1.0, CLOUDFLARE_TUNNEL_TOKEN, MESH_LLM_* y MESH_RODALIES_URL.
sudo $EDITOR /etc/a2a-mesh/.env.prod

# Genera claves ES256, trust.json y console-approver.jwks.json con propietario 10001:10001 (0600 privadas):
sudo bash scripts/prepare-prod-secrets.sh /etc/a2a-mesh/secrets
```

Verifica los permisos antes de arrancar:
- `/etc/a2a-mesh/secrets/*.pem`: propietario `10001:10001`, modo `0600`.
- `/etc/a2a-mesh/secrets/trust.json` y `console-approver.jwks.json`: propietario `10001:10001`, modo `0644`.
- **Nunca** debe existir `approver-test.pem` ni `approver-local.jwks.json` en `/etc/a2a-mesh/secrets`.

### 2.4 Arrancar la pila de producción

```bash
# Autenticación en GHCR si el repositorio es privado (PAT con read:packages):
echo "$GHCR_READ_TOKEN" | docker login ghcr.io -u jaisato --password-stdin

export PROD_COMPOSE="docker compose --env-file docker/versions.env --env-file /etc/a2a-mesh/.env.prod -f compose.yaml -f compose.prod.yaml"

$PROD_COMPOSE pull
$PROD_COMPOSE up --no-build --detach --wait --wait-timeout 300
$PROD_COMPOSE ps
```

### 2.5 Alta de operadores reales en Keycloak

No ejecutes `scripts/keycloak-users.sh` en producción (crea cuentas de demostración locales). Crea los usuarios nominales de operación desde la consola de administración de Keycloak (`https://auth.mesh.jasato.com/admin`, realm `mesh`) con MFA obligatorio y asigna exactamente uno de los dos roles de realm:
- `incident-approver` (y `incident-viewer`): operadores autorizados a lanzar diagnósticos y aprobar/editar/rechazar efectos laterales.
- `incident-viewer`: acceso de solo lectura a incidencias, revisiones y auditoría.

---

## 3. Actualizaciones y rollback

```bash
# Actualizar MESH_IMAGE_TAG en /etc/a2a-mesh/.env.prod (por ejemplo v0.2.0), luego:
$PROD_COMPOSE pull
$PROD_COMPOSE up --no-build --detach --wait --wait-timeout 300

# Comprobar integridad post-despliegue:
$PROD_COMPOSE exec -T console mesh-audit-verify
$PROD_COMPOSE exec -T diagnosis-agent mesh-reconcile --dry-run --json
```

**Rollback**: vuelve al tag anterior en `MESH_IMAGE_TAG` dentro de `/etc/a2a-mesh/.env.prod` y ejecuta `$PROD_COMPOSE up --no-build --detach --wait --wait-timeout 300`. Los esquemas de Postgres son aditivos y Temporal mantiene el historial cifrado con la misma clave AES-256-GCM.

---

## 4. Rotación de claves y secretos

### 4.1 Clave de cifrado de Temporal (AES-256-GCM, sin caída)

1. Genera una clave nueva de 32 bytes: `NEW_KEY=$(openssl rand -hex 32)`.
2. En `/etc/a2a-mesh/.env.prod`, mueve la clave anterior a `MESH_TEMPORAL_CODEC_LEGACY_KEYS` y activa la nueva:
   ```bash
   MESH_TEMPORAL_CODEC_KEY_ID=k2
   MESH_TEMPORAL_CODEC_KEY=<NEW_KEY>
   MESH_TEMPORAL_CODEC_LEGACY_KEYS=k1:<OLD_KEY>
   ```
3. Recrea `diagnosis-agent` y `diagnosis-worker`:
   ```bash
   $PROD_COMPOSE up --no-build --detach --no-deps --wait diagnosis-agent diagnosis-worker
   ```
4. Pasado el periodo de retención del namespace de Temporal (`72h`, cuando no quede ningún historial cifrado con `k1`), retira `k1` de `MESH_TEMPORAL_CODEC_LEGACY_KEYS` y vuelve a recrear ambos servicios.

### 4.2 Clave de firma de aprobaciones de la consola (`console-approver.pem`)

Las aprobaciones caducan en 10 minutos (`MESH_APPROVAL_TTL_SECONDS=600`), pero las revisiones abiertas fijan su JWKS al abrirse (ADR-0007). Para rotar sin rechazar revisiones en curso:

1. Genera la clave nueva `/etc/a2a-mesh/secrets/console-approver-next.pem` (`0600`, `10001:10001`).
2. Combina ambas claves públicas (antigua + nueva) en `/etc/a2a-mesh/secrets/console-approver.jwks.json` (sin marcar ninguna como `mesh_test_only`) y reinicia `comms-agent`, `ops-agent` y `diagnosis-worker`.
3. Sustituye `console-approver.pem` por `console-approver-next.pem` y reinicia `console` (empieza a firmar con el nuevo `kid`).
4. Cuando cierren todas las revisiones abiertas antes del cambio (máximo 8 h en incidencias `INFO`), deja solo la clave nueva en `console-approver.jwks.json` y reinicia `comms-agent`, `ops-agent` y `diagnosis-worker`.

### 4.3 Claves de firma de Agent Cards (`comms-agent`, `diagnosis-agent`, `ops-agent`)

1. Sustituye `/etc/a2a-mesh/secrets/<agente>.pem` (`0600`, `10001:10001`) y regenera `trust.json` con `scripts/prepare-prod-secrets.sh`.
2. Recrea el agente rotado y `diagnosis-worker` (`$PROD_COMPOSE up --no-build --detach --no-deps --wait <agente> diagnosis-worker`).

### 4.4 Contraseñas de Postgres y secretos de clientes OAuth2 en Keycloak

- **Postgres**: actualiza las variables `*_DB_PASSWORD` en `/etc/a2a-mesh/.env.prod` y ejecuta `$PROD_COMPOSE up --no-build --detach --wait` (`postgres-init` actualiza los roles idempotentemente en cada arranque).
- **Keycloak**: rota el secreto en la consola de administración de Keycloak (o en el realm) y actualiza la variable `KEYCLOAK_*_CLIENT_SECRET` correspondiente en `/etc/a2a-mesh/.env.prod`, reiniciando el cliente afectado (`console`, `diagnosis-worker`, `mesh-tools`).

---

## 5. Copias de seguridad y restauración de Postgres

Postgres aloja las 7 bases lógicas (`temporal`, `temporal_visibility`, `mesh_diagnosis`, `mesh_comms`, `mesh_ops`, `mesh_console`, `keycloak`):

```bash
# Backup diario lógico cifrado (ejemplo con gpg o age; guarda fuera del VPS):
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p -m 700 /var/backups/a2a-mesh
for db in temporal temporal_visibility mesh_diagnosis mesh_comms mesh_ops mesh_console keycloak; do
  $PROD_COMPOSE exec -T postgres pg_dump -U postgres -Fc "$db" \
    > "/var/backups/a2a-mesh/${STAMP}-${db}.dump"
done
chmod 600 /var/backups/a2a-mesh/${STAMP}-*.dump
```

Respalda aparte (cifrado, nunca en el mismo archivo que la BD) `/etc/a2a-mesh/.env.prod` y `/etc/a2a-mesh/secrets/`: sin `MESH_TEMPORAL_CODEC_KEY` los historiales cifrados de Temporal no se pueden descifrar.

**Restauración**:
```bash
$PROD_COMPOSE stop console diagnosis-worker diagnosis-agent comms-agent ops-agent keycloak temporal
for db in temporal temporal_visibility mesh_diagnosis mesh_comms mesh_ops mesh_console keycloak; do
  $PROD_COMPOSE exec -T postgres pg_restore -U postgres --clean --if-exists -d "$db" \
    < "/var/backups/a2a-mesh/${STAMP}-${db}.dump"
done
$PROD_COMPOSE up --no-build --detach --wait --wait-timeout 300
$PROD_COMPOSE exec -T console mesh-audit-verify
$PROD_COMPOSE exec -T diagnosis-agent mesh-reconcile --json
```

---

## 6. Mantenimiento rutinario y resolución de incidencias

| Tarea / Síntoma | Comando / Acción |
|---|---|
| Verificar integridad de auditoría encadenada (`mesh_console.audit_events`) | `$PROD_COMPOSE exec -T console mesh-audit-verify` |
| Inspeccionar / reconciliar tareas atascadas en `mesh_diagnosis` frente a Temporal | `$PROD_COMPOSE exec -T diagnosis-agent mesh-reconcile --dry-run --json` y luego sin `--dry-run` |
| Reciclar caché `ActiveTask` de `a2a-sdk` en `diagnosis-agent` (seguimiento PR 6) | `$PROD_COMPOSE restart diagnosis-agent` (sin pérdida de tareas: Postgres es la fuente de verdad; además `mem_limit=320m` + `restart: unless-stopped` recicla automáticamente si llega al tope) |
| Comprobar estado del túnel Cloudflare | `$PROD_COMPOSE exec -T cloudflared cloudflared tunnel --metrics 127.0.0.1:2000 ready` y `$PROD_COMPOSE logs --tail 50 cloudflared` |
| `comms-agent` o `ops-agent` devuelven `401` tras reinicio de Keycloak | Verificar que `MESH_AUTH_ISSUER` coincide con `KC_HOSTNAME` (`https://auth.mesh.jasato.com/realms/mesh`) y que `keycloak` está `healthy`; los agentes refrescan el JWKS con rate-limit de 5 s |
| `mesh-tools` falla al arrancar con `ProductionGuardError` | En producción `MESH_WORLD=rodalies-pulse` y `MESH_RODALIES_URL` son obligatorios; el mundo sintético grabado está prohibido |
| Activar trazas hacia Observatory (P3) | Definir `OTEL_EXPORTER_OTLP_ENDPOINT` en `/etc/a2a-mesh/.env.prod` y recrear los 6 servicios de aplicación |

---

## 7. Validación en local sin despliegue remoto

Antes de liberar un tag, valida el stack standalone de producción (`compose.yaml` + `compose.prod.yaml`, sin `compose.local.yaml`, secretos `0600` propiedad de `10001:10001`, cero puertos publicados y `MESH_ENV=production`) en tu máquina local:

```bash
make prod-smoke
```
