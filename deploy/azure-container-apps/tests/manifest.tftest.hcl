# `tofu test` (no Azure account): plans both ingress modes against a mocked azurerm provider and checks the app the
# plan would create. Run from deploy/azure-container-apps: tofu init -backend=false && tofu test.

mock_provider "azurerm" {
  mock_data "azurerm_resource_group" {
    defaults = {
      id       = "/subscriptions/placeholder/resourceGroups/board"
      location = "placeholder-region"
    }
  }
  mock_data "azurerm_key_vault" {
    defaults = {
      id = "/subscriptions/placeholder/resourceGroups/board/providers/Microsoft.KeyVault/vaults/vault"
    }
  }
  mock_resource "azurerm_user_assigned_identity" {
    defaults = {
      id = "/subscriptions/placeholder/resourceGroups/board/providers/Microsoft.ManagedIdentity/userAssignedIdentities/board-id"
    }
  }
  mock_resource "azurerm_container_app_environment" {
    defaults = {
      id = "/subscriptions/placeholder/resourceGroups/board/providers/Microsoft.App/managedEnvironments/board-env"
    }
  }
  mock_resource "azurerm_log_analytics_workspace" {
    defaults = {
      id = "/subscriptions/placeholder/resourceGroups/board/providers/Microsoft.OperationalInsights/workspaces/board-logs"
    }
  }
  mock_resource "azurerm_storage_account" {
    defaults = {
      id = "/subscriptions/placeholder/resourceGroups/board/providers/Microsoft.Storage/storageAccounts/boardstore"
    }
  }
}

variables {
  board_image                 = "registry.example.test/board:test"
  key_vault_name              = "vault"
  tailnet_host                = "board.example.ts.net"
  tailnet_users               = "owner@example.invalid"
  tailscale_authkey_secret_id = "https://vault.vault.azure.net/secrets/ts"
}

run "tailscale_mode_keeps_the_board_on_loopback_without_ingress" {
  command = plan

  variables {
    ingress_mode = "tailscale"
  }

  assert {
    condition     = length(azurerm_container_app.board.ingress) == 0
    error_message = "tailscale mode opens no Container Apps ingress"
  }
  assert {
    condition     = one([for e in azurerm_container_app.board.template[0].container[0].env : e.value if e.name == "BOARD_BIND_HOST"]) == "127.0.0.1"
    error_message = "tailscale mode binds the board to loopback"
  }
  assert {
    condition     = [for c in azurerm_container_app.board.template[0].container : c.name] == ["board", "health", "tailscale"]
    error_message = "board, health and tailscale containers, and no relay"
  }
}

run "external_mode_sends_ingress_straight_to_the_board_which_asks_for_the_bearer" {
  command = plan

  variables {
    ingress_mode            = "external"
    mobile_bearer_secret_id = "https://vault.vault.azure.net/secrets/bearer"
  }

  assert {
    condition     = azurerm_container_app.board.ingress[0].target_port == 7820 && azurerm_container_app.board.ingress[0].allow_insecure_connections == false
    error_message = "external ingress goes to the board's own port over HTTPS"
  }
  assert {
    condition     = one([for e in azurerm_container_app.board.template[0].container[0].env : e.value if e.name == "BOARD_BIND_HOST"]) == "0.0.0.0"
    error_message = "external mode: the board listens where the ingress connects, so callers are outside peers"
  }
  assert {
    condition     = one([for e in azurerm_container_app.board.template[0].container[0].env : e.secret_name if e.name == "BOARD_MOBILE_BEARER_TOKEN"]) == "mobile-bearer"
    error_message = "the bearer comes from the Key Vault secret"
  }
  assert {
    condition     = one([for s in azurerm_container_app.board.secret : s.key_vault_secret_id if s.name == "mobile-bearer"]) == "https://vault.vault.azure.net/secrets/bearer"
    error_message = "the bearer secret is a Key Vault reference"
  }
  assert {
    condition     = [for c in azurerm_container_app.board.template[0].container : c.name] == ["board", "health"]
    error_message = "no relay container in front of the board"
  }
}

run "the_board_container_carries_the_probes_so_liveness_restarts_the_board" {
  command = plan

  variables {
    ingress_mode            = "external"
    mobile_bearer_secret_id = "https://vault.vault.azure.net/secrets/bearer"
  }

  assert {
    condition = alltrue([for p in concat(
      azurerm_container_app.board.template[0].container[0].startup_probe,
      azurerm_container_app.board.template[0].container[0].readiness_probe,
      azurerm_container_app.board.template[0].container[0].liveness_probe,
    ) : p.port == 8081 && p.path == "/healthz"])
    error_message = "the board container's probes call healthz.py on 8081"
  }
  assert {
    condition = alltrue([for probes in [
      azurerm_container_app.board.template[0].container[0].startup_probe,
      azurerm_container_app.board.template[0].container[0].readiness_probe,
      azurerm_container_app.board.template[0].container[0].liveness_probe,
    ] : length(probes) == 1])
    error_message = "the board container has all three probes"
  }
  assert {
    condition     = length(azurerm_container_app.board.template[0].container[1].liveness_probe) == 0
    error_message = "the health container has none: restarting it would leave a hung board running"
  }
}

run "external_mode_without_the_bearer_secret_is_refused" {
  command = plan

  variables {
    ingress_mode = "external"
  }

  expect_failures = [var.mobile_bearer_secret_id]
}

run "the_share_is_mounted_for_the_rootless_image_user" {
  command = plan

  assert {
    condition     = azurerm_container_app.board.template[0].volume[0].mount_options == "uid=10001,dir_mode=0700,file_mode=0600"
    error_message = "the Azure Files share belongs to the image's UID 10001 and nobody else"
  }
}

run "a_federation_node_listens_on_loopback_and_is_served_to_the_tailnet_on_8443" {
  command = plan

  variables {
    federation_node = true
  }

  assert {
    condition     = one([for e in azurerm_container_app.board.template[0].container[0].env : e.value if e.name == "BOARD_REMOTE_PORT"]) == "7822"
    error_message = "the node's signed listener port"
  }
  assert {
    condition     = one([for e in azurerm_container_app.board.template[0].container[0].env : e.value if e.name == "BOARD_REMOTE_HOST"]) == "127.0.0.1"
    error_message = "the signed listener stays on loopback; only tailscale serve reaches it"
  }
  assert {
    condition     = one([for e in azurerm_container_app.board.template[0].container[2].env : e.value if e.name == "SERVE_FEDERATION"]) == "true"
    error_message = "the tailscale sidecar publishes the listener"
  }
  assert {
    condition     = strcontains(azurerm_container_app.board.template[0].container[2].args[0], "--https=8443 http://127.0.0.1:$FEDERATION_PORT")
    error_message = "tailscale serve maps tailnet HTTPS 8443 to the listener"
  }
  assert {
    condition     = one([for e in azurerm_container_app.board.template[0].container[2].env : e.value if e.name == "TS_HOSTNAME"]) == "board"
    error_message = "the device joins the tailnet under the host name the board expects"
  }
}

run "no_federation_listener_without_federation_node" {
  command = plan

  assert {
    condition     = length([for e in azurerm_container_app.board.template[0].container[0].env : e if e.name == "BOARD_REMOTE_PORT"]) == 0
    error_message = "no listener port unless asked"
  }
}

run "federation_on_the_public_ingress_is_refused" {
  command = plan
  variables {
    ingress_mode            = "external"
    mobile_bearer_secret_id = "https://vault.vault.azure.net/secrets/bearer"
    federation_node         = true
  }
  expect_failures = [var.federation_node]
}

run "a_secret_in_another_vault_is_refused" {
  command = plan
  variables {
    tailscale_authkey_secret_id = "https://other.vault.azure.net/secrets/ts"
  }
  expect_failures = [var.tailscale_authkey_secret_id]
}

run "a_bearer_in_another_vault_is_refused" {
  command = plan
  variables {
    ingress_mode            = "external"
    mobile_bearer_secret_id = "https://other.vault.azure.net/secrets/bearer"
  }
  expect_failures = [var.mobile_bearer_secret_id]
}

run "an_empty_tailnet_allowlist_is_refused" {
  command = plan
  variables {
    tailnet_users = " , "
  }
  expect_failures = [var.tailnet_users]
}

run "a_missing_tailnet_host_is_refused" {
  command = plan
  variables {
    tailnet_host = ""
  }
  expect_failures = [var.tailnet_host]
}

run "a_probe_path_healthz_does_not_answer_is_refused" {
  command = plan
  variables {
    health_path = "/other"
  }
  expect_failures = [var.health_path]
}

run "a_prefix_that_makes_the_storage_name_longer_than_24_is_refused" {
  command = plan
  variables {
    name_prefix = "aaaaaaaaaaaaaaa"
  }
  expect_failures = [var.name_prefix]
}

run "a_blank_image_is_refused" {
  command = plan
  variables {
    board_image = " "
  }
  expect_failures = [var.board_image]
}

run "a_missing_vault_is_refused" {
  command = plan
  variables {
    key_vault_name = ""
  }
  expect_failures = [var.key_vault_name]
}
