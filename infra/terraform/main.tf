locals {
  console_hostname = "${var.console_subdomain}.${var.domain_root}"
  auth_hostname    = "${var.auth_subdomain}.${var.domain_root}"
}

resource "random_bytes" "tunnel_secret" {
  length = 32
}

resource "cloudflare_zero_trust_tunnel_cloudflared" "mesh" {
  account_id    = var.cloudflare_account_id
  name          = var.tunnel_name
  config_src    = "cloudflare"
  tunnel_secret = random_bytes.tunnel_secret.base64
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "mesh" {
  account_id = var.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.mesh.id

  config = {
    ingress = [
      {
        hostname = local.console_hostname
        service  = "http://console:8080"
      },
      {
        hostname = local.auth_hostname
        service  = "http://keycloak:8080"
      },
      {
        service = "http_status:404"
      },
    ]
  }
}

data "cloudflare_zero_trust_tunnel_cloudflared_token" "mesh" {
  account_id = var.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.mesh.id
}

resource "cloudflare_dns_record" "console" {
  zone_id = var.cloudflare_zone_id
  name    = local.console_hostname
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.mesh.id}.cfargotunnel.com"
  ttl     = 1
  proxied = true
  comment = "a2a-mesh HITL console and public /avisos board via Cloudflare Tunnel"
}

resource "cloudflare_dns_record" "auth" {
  zone_id = var.cloudflare_zone_id
  name    = local.auth_hostname
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.mesh.id}.cfargotunnel.com"
  ttl     = 1
  proxied = true
  comment = "a2a-mesh Keycloak OIDC provider via Cloudflare Tunnel"
}

resource "cloudflare_zero_trust_access_policy" "operators_allow" {
  account_id = var.cloudflare_account_id
  name       = "a2a-mesh operators allow"
  decision   = "allow"
  include = [
    for email in var.access_allowed_emails : {
      email = {
        email = email
      }
    }
  ]
}

resource "cloudflare_zero_trust_access_policy" "public_bypass" {
  account_id = var.cloudflare_account_id
  name       = "a2a-mesh public notice board bypass"
  decision   = "bypass"
  include = [
    {
      everyone = {}
    },
  ]
}

# Protects operator console routes (/incidents, /audit, /panel, /auth/*) at Cloudflare's edge.
resource "cloudflare_zero_trust_access_application" "console" {
  account_id                 = var.cloudflare_account_id
  name                       = "a2a-mesh HITL Console"
  domain                     = local.console_hostname
  type                       = "self_hosted"
  session_duration           = var.access_session_duration
  http_only_cookie_attribute = true
  enable_binding_cookie      = true
  same_site_cookie_attribute = "lax"
  app_launcher_visible       = true
  policies = [
    {
      id         = cloudflare_zero_trust_access_policy.operators_allow.id
      precedence = 1
    },
  ]
}

# Protects Keycloak (/admin, /realms/master and browser OIDC login) behind the same operator Access
# policy: service-to-service OAuth2/JWKS uses http://keycloak:8080 on the private Docker network,
# and /avisos requires no login, so no unauthenticated public user needs direct edge access here.
resource "cloudflare_zero_trust_access_application" "auth" {
  account_id                 = var.cloudflare_account_id
  name                       = "a2a-mesh Keycloak OIDC & Admin"
  domain                     = local.auth_hostname
  type                       = "self_hosted"
  session_duration           = var.access_session_duration
  http_only_cookie_attribute = true
  enable_binding_cookie      = true
  same_site_cookie_attribute = "lax"
  app_launcher_visible       = false
  policies = [
    {
      id         = cloudflare_zero_trust_access_policy.operators_allow.id
      precedence = 1
    },
  ]
}

# Keeps the passenger-facing public notice board (/avisos) accessible without Cloudflare Access.
resource "cloudflare_zero_trust_access_application" "public_notices" {
  account_id           = var.cloudflare_account_id
  name                 = "a2a-mesh Public Notice Board (/avisos)"
  domain               = "${local.console_hostname}/avisos"
  type                 = "self_hosted"
  app_launcher_visible = false
  policies = [
    {
      id         = cloudflare_zero_trust_access_policy.public_bypass.id
      precedence = 1
    },
  ]
}

# Allows static assets (CSS/HTMX) needed to render /avisos without an Access login.
resource "cloudflare_zero_trust_access_application" "public_static" {
  account_id           = var.cloudflare_account_id
  name                 = "a2a-mesh Console Static Assets (/static)"
  domain               = "${local.console_hostname}/static"
  type                 = "self_hosted"
  app_launcher_visible = false
  policies = [
    {
      id         = cloudflare_zero_trust_access_policy.public_bypass.id
      precedence = 1
    },
  ]
}

# Exposes the console's public ES256 approval verification JWKS without an Access gate.
resource "cloudflare_zero_trust_access_application" "public_jwks" {
  account_id           = var.cloudflare_account_id
  name                 = "a2a-mesh Console Public JWKS"
  domain               = "${local.console_hostname}/.well-known/jwks.json"
  type                 = "self_hosted"
  app_launcher_visible = false
  policies = [
    {
      id         = cloudflare_zero_trust_access_policy.public_bypass.id
      precedence = 1
    },
  ]
}
