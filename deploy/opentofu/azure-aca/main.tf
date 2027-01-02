terraform {
  required_version = ">= 1.9.0"
}

variable "board_image" {
  type = string
  validation {
    condition     = can(regex("^.+@sha256:[a-f0-9]{64}$", var.board_image))
    error_message = "Use an immutable registry image digest."
  }
}

variable "key_vault_name" {
  type = string
}

variable "tailscale_authkey_secret_id" {
  type = string
  validation {
    condition     = startswith(var.tailscale_authkey_secret_id, "https://${var.key_vault_name}.vault.azure.net/secrets/") && length(var.key_vault_name) > 0
    error_message = "Reference a Tailscale secret in the selected Key Vault."
  }
}

module "peer" {
  source                      = "../../azure-container-apps"
  resource_group_name         = "board"
  expected_location           = "germanywestcentral"
  name_prefix                 = "board4"
  board_image                 = var.board_image
  key_vault_name              = var.key_vault_name
  tailscale_authkey_secret_id = var.tailscale_authkey_secret_id
  ingress_mode                = "tailscale"
  federation_peer             = "board-4"
}

output "storage_account" {
  value = module.peer.storage_account
}

output "app_name" {
  value = module.peer.app_name
}
