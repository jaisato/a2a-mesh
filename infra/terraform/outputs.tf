output "tunnel_id" {
  description = "Cloudflare Tunnel UUID."
  value       = cloudflare_zero_trust_tunnel_cloudflared.mesh.id
}

output "tunnel_cname" {
  description = "Target CNAME of the Cloudflare Tunnel."
  value       = "${cloudflare_zero_trust_tunnel_cloudflared.mesh.id}.cfargotunnel.com"
}

output "console_url" {
  description = "Public HTTPS URL of the HITL operator console."
  value       = "https://${local.console_hostname}"
}

output "public_notices_url" {
  description = "Public HTTPS URL of the unauthenticated passenger notice board."
  value       = "https://${local.console_hostname}/avisos"
}

output "auth_url" {
  description = "Public HTTPS URL of the Keycloak OIDC identity provider."
  value       = "https://${local.auth_hostname}"
}

output "tunnel_token" {
  description = "Tunnel connector token to place in CLOUDFLARE_TUNNEL_TOKEN inside /etc/a2a-mesh/.env.prod."
  value       = data.cloudflare_zero_trust_tunnel_cloudflared_token.mesh.token
  sensitive   = true
}
