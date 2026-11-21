variable "cloudflare_account_id" {
  description = "Cloudflare account ID owning the Zero Trust tunnel and Access policies."
  type        = string
}

variable "cloudflare_zone_id" {
  description = "Cloudflare DNS zone ID for domain_root."
  type        = string
}

variable "domain_root" {
  description = "Root DNS domain managed in Cloudflare."
  type        = string
  default     = "jasato.com"
}

variable "console_subdomain" {
  description = "Subdomain serving the HITL console and public /avisos notice board."
  type        = string
  default     = "mesh"
}

variable "auth_subdomain" {
  description = "Subdomain serving the Keycloak OIDC identity provider."
  type        = string
  default     = "auth.mesh"
}

variable "tunnel_name" {
  description = "Human-readable name for the Cloudflare Tunnel connector."
  type        = string
  default     = "a2a-mesh-prod"
}

variable "access_allowed_emails" {
  description = "Operator email addresses allowed through Cloudflare Access to reach the HITL console."
  type        = list(string)

  validation {
    condition     = length(var.access_allowed_emails) > 0
    error_message = "access_allowed_emails must contain at least one operator email address."
  }
}

variable "access_session_duration" {
  description = "Cloudflare Access session duration for operators."
  type        = string
  default     = "12h"
}
