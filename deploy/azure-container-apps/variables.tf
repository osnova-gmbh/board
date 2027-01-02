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
    # the storage account name is the prefix and a 10 character suffix, and Azure allows at most 24 characters
    condition     = can(regex("^[a-z][a-z0-9]{2,13}$", var.name_prefix))
    error_message = "name_prefix: 3-14 lowercase letters or digits, starting with a letter."
  }
}

variable "board_image" {
  description = "Board image (registry/name:tag), built from this repository."
  type        = string

  validation {
    condition     = trimspace(var.board_image) != ""
    error_message = "board_image: name the board image."
  }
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

  validation {
    condition     = var.health_path == "/healthz"
    error_message = "health_path: healthz.py answers /healthz only (any other path is a 404 and the probes never pass)."
  }
}

variable "key_vault_name" {
  description = "Existing Key Vault holding the ingress secret (Tailscale auth key or mobile bearer); the managed identity may read its secrets. Use a vault dedicated to this board: the grant covers the whole vault."
  type        = string
  default     = ""

  validation {
    condition     = can(regex("^[a-zA-Z][a-zA-Z0-9-]{1,22}[a-zA-Z0-9]$", var.key_vault_name)) && !strcontains(var.key_vault_name, "--")
    error_message = "key_vault_name: name the existing vault that holds the ingress secret."
  }
}

variable "tailscale_authkey_secret_id" {
  description = "Versionless secret id in that vault holding the Tailscale auth key (tailscale mode), https://<vault>.vault.azure.net/secrets/<name>."
  type        = string
  default     = ""

  validation {
    condition     = var.ingress_mode != "tailscale" || can(regex("^https://${lower(var.key_vault_name)}[.]vault[.]azure[.]net/secrets/[a-zA-Z0-9-]{1,127}$", var.tailscale_authkey_secret_id))
    error_message = "tailscale mode needs tailscale_authkey_secret_id: a versionless secret URL in key_vault_name."
  }
}

variable "tailnet_host" {
  description = "BOARD_TAILNET_HOST: the board's tailnet name (tailscale mode)."
  type        = string
  default     = ""

  validation {
    condition     = var.ingress_mode != "tailscale" || can(regex("^[a-z0-9-]+[.][a-z0-9-]+[.]ts[.]net$", var.tailnet_host))
    error_message = "tailscale mode needs tailnet_host, the board's full name on the tailnet (<board>.<tailnet>.ts.net)."
  }
}

variable "tailnet_users" {
  description = "BOARD_TAILNET_USERS: comma separated tailnet logins allowed in (tailscale mode)."
  type        = string
  default     = ""

  validation {
    condition     = var.ingress_mode != "tailscale" || length(compact([for user in split(",", var.tailnet_users) : trimspace(user)])) > 0
    error_message = "tailscale mode needs at least one login in tailnet_users."
  }
}

variable "mobile_bearer_secret_id" {
  description = "Versionless secret id in that vault holding BOARD_MOBILE_BEARER_TOKEN, https://<vault>.vault.azure.net/secrets/<name>. external mode needs it: every ingress caller must present it."
  type        = string
  default     = ""

  validation {
    condition     = var.ingress_mode != "external" || can(regex("^https://${lower(var.key_vault_name)}[.]vault[.]azure[.]net/secrets/[a-zA-Z0-9-]{1,127}$", var.mobile_bearer_secret_id))
    error_message = "external mode needs mobile_bearer_secret_id, a versionless secret URL in key_vault_name: the board refuses every outside caller without the mobile credentials."
  }
}

variable "federation_node" {
  description = "Run as a federation node for a Master on the tailnet: the board's signed listener goes to 127.0.0.1:7822 and tailscale serve publishes it on https://<tailnet_host>:8443. tailscale mode only; switch Settings to node to turn it on."
  type        = bool
  default     = false

  validation {
    condition     = !var.federation_node || var.ingress_mode == "tailscale"
    error_message = "federation_node needs tailscale mode: the signed listener is never published on the public ingress."
  }
}
