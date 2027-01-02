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
  description = "Board image (registry/name:tag), built from this repository. The board listens on 127.0.0.1 only."
  type        = string
}

variable "relay_image" {
  description = "Forwards the replica's 0.0.0.0:8080 to the board on 127.0.0.1:7820."
  type        = string
  default     = "docker.io/alpine/socat:1.8.0.0"
}

variable "tailscale_image" {
  description = "Tailscale image used when ingress_mode is tailscale."
  type        = string
  default     = "ghcr.io/tailscale/tailscale:v1.78.1"
}

variable "ingress_mode" {
  description = "external: public HTTPS ingress. tailscale: no ingress; a Tailscale sidecar serves the board on the tailnet."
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

variable "expected_location" {
  description = "When supplied, refuse to deploy into a group in any other location."
  type        = string
  default     = ""
}

variable "federation_peer" {
  description = "Optional peer name. Serve only the signed federation listener on the tailnet."
  type        = string
  default     = ""

  validation {
    condition     = var.federation_peer == "" || (var.ingress_mode == "tailscale" && can(regex("^[a-z][a-z0-9-]*[a-z0-9]$", var.federation_peer)))
    error_message = "A federation peer needs a valid tailnet hostname and tailscale ingress."
  }
}
