variable "resource_group_name" {
  description = "Existing resource group to deploy into; its location is used."
  type        = string
  default     = "board"
}

variable "name_prefix" {
  description = "Prefix for every resource name."
  type        = string
  default     = "board"

  validation {
    condition     = can(regex("^[a-z][a-z0-9]{2,14}$", var.name_prefix))
    error_message = "name_prefix: 3-15 lowercase letters or digits, starting with a letter."
  }
}

variable "board_image" {
  description = "Board image (registry/name:tag), built from this repository."
  type        = string
}

variable "tailscale_image" {
  description = "Tailscale image used when ingress_mode is tailscale."
  type        = string
  default     = "ghcr.io/tailscale/tailscale:v1.78.1"
}

variable "ingress_mode" {
  description = "external: public HTTPS ingress straight to the board, which asks every caller for the mobile credentials. tailscale: no ingress; a Tailscale sidecar serves the board on the tailnet."
  type        = string
  default     = "tailscale"

  validation {
    condition     = contains(["external", "tailscale"], var.ingress_mode)
    error_message = "ingress_mode must be external or tailscale."
  }
}

variable "health_path" {
  description = "Route the probes call on the health container (healthz.py), which asks the board's /api/health."
  type        = string
  default     = "/healthz"
}

variable "key_vault_name" {
  description = "Existing Key Vault the managed identity may read secrets from (empty: no vault access is granted)."
  type        = string
  default     = ""
}

variable "tailscale_authkey_secret_id" {
  description = "Versionless secret id in that vault holding the Tailscale auth key (tailscale mode), https://<vault>.vault.azure.net/secrets/<name>."
  type        = string
  default     = ""

  validation {
    condition     = var.ingress_mode != "tailscale" || var.tailscale_authkey_secret_id != ""
    error_message = "tailscale mode needs tailscale_authkey_secret_id."
  }
}

variable "tailnet_host" {
  description = "BOARD_TAILNET_HOST: the board's tailnet name (tailscale mode)."
  type        = string
  default     = ""
}

variable "tailnet_users" {
  description = "BOARD_TAILNET_USERS: comma separated tailnet logins allowed in (tailscale mode)."
  type        = string
  default     = ""
}

variable "mobile_bearer_secret_id" {
  description = "Versionless secret id in that vault holding BOARD_MOBILE_BEARER_TOKEN, https://<vault>.vault.azure.net/secrets/<name>. external mode needs it: every ingress caller must present it."
  type        = string
  default     = ""

  validation {
    condition     = var.ingress_mode != "external" || var.mobile_bearer_secret_id != ""
    error_message = "external mode needs mobile_bearer_secret_id: the board refuses every outside caller without the mobile credentials."
  }
}
