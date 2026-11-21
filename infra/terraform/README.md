# Infraestructura de borde en Cloudflare (Terraform)

Esta configuración **está preparada, pero NO aplicada ni aprovisionada** (siguiendo [`docs/plan.md`](../../docs/plan.md)). Cuando el propietario decida desplegar en el VPS de Hetzner, aprovisiona:

1. **Cloudflare Tunnel (`cloudflare_zero_trust_tunnel_cloudflared` + configuración remota)**:
   - `mesh.jasato.com` → `http://console:8080` (consola HITL y tablón público `/avisos`).
   - `auth.mesh.jasato.com` → `http://keycloak:8080` (proveedor OIDC Keycloak).
   - Regla final obligatoria `http_status:404` para cualquier otro hostname.
2. **Registros DNS CNAME proxied (`cloudflare_dns_record`)** hacia `<tunnel_id>.cfargotunnel.com` para `mesh.jasato.com` y `auth.mesh.jasato.com`.
3. **Cloudflare Zero Trust Access**:
   - Protege `mesh.jasato.com` (rutas de consola `/incidents`, `/audit`, `/panel`) permitiendo únicamente los correos de `access_allowed_emails`.
   - Deja abiertas con política `bypass` las rutas públicas: `/avisos` (tablón al viajero sin login), `/static` (CSS y HTMX necesarios para `/avisos`) y `/.well-known/jwks.json` (clave pública de verificación de aprobaciones).
   - `auth.mesh.jasato.com` queda accesible para el flujo OIDC (Keycloak aplica protección contra fuerza bruta, PKCE S256 y TLS terminado en Cloudflare).

## Proveedores fijados

- `cloudflare/cloudflare = 5.28.1` (publicado el `2026-10-20`, ≥ 14 días de madurez).
- `hashicorp/random = 3.9.1` (publicado el `2026-09-11`).

## Uso manual por el propietario

```bash
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars   # rellena IDs reales; nunca la versiones
export CLOUDFLARE_API_TOKEN="..."              # permisos: Tunnel Write, DNS Write, Access Write

terraform init
terraform plan
terraform apply

# Extrae el token sensible del túnel para /etc/a2a-mesh/.env.prod (CLOUDFLARE_TUNNEL_TOKEN):
terraform output -raw tunnel_token
```

Para el procedimiento completo de despliegue, secretos y rotación en Hetzner consulta [`docs/runbook.md`](../../docs/runbook.md).
