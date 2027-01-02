# Board on Azure Container Apps: one replica, state on an Azure Files share at /data, secrets read through a
# user-assigned managed identity (akv:// references and the optional Tailscale auth key). No secret is in this folder.

locals {
  peer       = var.federation_peer != ""
  serve_port = local.peer ? 7830 : 7820
  tailscale  = var.ingress_mode == "tailscale"
  vault      = var.key_vault_name != ""
  suffix     = substr(md5("${data.azurerm_resource_group.this.id}/${var.name_prefix}"), 0, 10)
  storage    = "${var.name_prefix}${local.suffix}"
}

data "azurerm_resource_group" "this" {
  name = var.resource_group_name
  lifecycle {
    postcondition {
      condition     = var.expected_location == "" || self.location == var.expected_location
      error_message = "Resource group location differs from expected_location."
    }
  }
}

data "azurerm_key_vault" "this" {
  count               = local.vault ? 1 : 0
  name                = var.key_vault_name
  resource_group_name = var.resource_group_name
}

resource "azurerm_user_assigned_identity" "board" {
  name                = "${var.name_prefix}-id"
  resource_group_name = data.azurerm_resource_group.this.name
  location            = data.azurerm_resource_group.this.location
}

resource "azurerm_role_assignment" "vault_secrets" {
  count                = local.vault ? 1 : 0
  scope                = data.azurerm_key_vault.this[0].id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.board.principal_id
}

resource "azurerm_storage_account" "board" {
  name                            = local.storage
  resource_group_name             = data.azurerm_resource_group.this.name
  location                        = data.azurerm_resource_group.this.location
  account_tier                    = "Standard"
  account_replication_type        = "LRS"
  min_tls_version                 = "TLS1_2"
  https_traffic_only_enabled      = true
  allow_nested_items_to_be_public = false
}

resource "azurerm_storage_share" "data" {
  name               = "board-data"
  storage_account_id = azurerm_storage_account.board.id
  quota              = 20
}

resource "azurerm_log_analytics_workspace" "board" {
  name                = "${var.name_prefix}-logs"
  resource_group_name = data.azurerm_resource_group.this.name
  location            = data.azurerm_resource_group.this.location
  sku                 = "PerGB2018"
  retention_in_days   = 30
}

resource "azurerm_container_app_environment" "board" {
  name                       = "${var.name_prefix}-env"
  resource_group_name        = data.azurerm_resource_group.this.name
  location                   = data.azurerm_resource_group.this.location
  log_analytics_workspace_id = azurerm_log_analytics_workspace.board.id
}

resource "azurerm_container_app_environment_storage" "data" {
  name                         = "boarddata"
  container_app_environment_id = azurerm_container_app_environment.board.id
  account_name                 = azurerm_storage_account.board.name
  share_name                   = azurerm_storage_share.data.name
  access_key                   = azurerm_storage_account.board.primary_access_key
  access_mode                  = "ReadWrite"
}

resource "azurerm_container_app" "board" {
  name                         = var.name_prefix
  resource_group_name          = data.azurerm_resource_group.this.name
  container_app_environment_id = azurerm_container_app_environment.board.id
  revision_mode                = "Single"

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.board.id]
  }

  dynamic "secret" {
    for_each = local.tailscale ? [1] : []
    content {
      name                = "ts-authkey"
      key_vault_secret_id = var.tailscale_authkey_secret_id
      identity            = azurerm_user_assigned_identity.board.id
    }
  }

  dynamic "ingress" {
    for_each = local.tailscale ? [] : [1]
    content {
      external_enabled           = true
      target_port                = 8080
      transport                  = "http"
      allow_insecure_connections = false
      traffic_weight {
        latest_revision = true
        percentage      = 100
      }
    }
  }

  template {
    # One writer: the board locks its data folder, so a second replica would refuse to start.
    min_replicas = 1
    max_replicas = 1

    volume {
      name         = "data"
      storage_type = "AzureFile"
      storage_name = azurerm_container_app_environment_storage.data.name

      # Grant the rootless peer exclusive access to its files.
      mount_options = local.peer ? "uid=10001,file_mode=0600,dir_mode=0700" : null
    }

    container {
      name   = "board"
      image  = var.board_image
      cpu    = 1.0
      memory = "2Gi"

      env {
        name  = "BOARD_DATA"
        value = "/data"
      }
      env {
        name  = "BOARD_BIND_HOST"
        value = "127.0.0.1"
      }
      dynamic "env" {
        for_each = local.peer ? { BOARD_NAME = var.federation_peer, BOARD_REMOTE_PORT = tostring(local.serve_port) } : {}
        content {
          name  = env.key
          value = env.value
        }
      }
      env {
        name  = "BOARD_PORT"
        value = "7820"
      }
      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.board.client_id
      }
      env {
        name  = "BOARD_TAILNET_HOST"
        value = var.tailnet_host
      }
      env {
        name  = "BOARD_TAILNET_USERS"
        value = var.tailnet_users
      }
      volume_mounts {
        name = "data"
        path = "/data"
      }
    }

    # The board answers on 127.0.0.1 only, which the platform's ingress cannot reach: this container shares the
    # replica's network and forwards 8080 to it.
    dynamic "container" {
      for_each = local.tailscale ? [] : [1]
      content {
        name   = "relay"
        image  = var.relay_image
        args   = ["TCP-LISTEN:8080,fork,reuseaddr", "TCP:127.0.0.1:7820"]
        cpu    = 0.25
        memory = "0.5Gi"
      }
    }

    # GET /healthz on 8081 answers 200 only while the board answers /api/health (healthz.py, run by the board
    # image's own Python), and 503 when it does not; the three probes call it.
    container {
      name    = "health"
      image   = var.board_image
      command = ["python3", "-c"]
      args    = [file("${path.module}/healthz.py")]
      cpu     = 0.25
      memory  = "0.5Gi"

      startup_probe {
        transport               = "HTTP"
        port                    = 8081
        path                    = var.health_path
        interval_seconds        = 5
        failure_count_threshold = 30
      }
      readiness_probe {
        transport               = "HTTP"
        port                    = 8081
        path                    = var.health_path
        interval_seconds        = 10
        failure_count_threshold = 3
      }
      liveness_probe {
        transport               = "HTTP"
        port                    = 8081
        path                    = var.health_path
        interval_seconds        = 30
        failure_count_threshold = 5
      }
    }

    dynamic "container" {
      for_each = local.tailscale ? [1] : []
      content {
        name    = "tailscale"
        image   = var.tailscale_image
        command = ["/bin/sh", "-c"]
        args = [<<-SH
          containerboot &
          pid=$!
          trap 'kill "$pid"' TERM INT
          until tailscale --socket=/tmp/tailscaled.sock serve --bg http://127.0.0.1:${local.serve_port}; do
            kill -0 "$pid" || exit 1
            sleep 3
          done
          wait "$pid"
        SH
        ]
        cpu    = 0.25
        memory = "0.5Gi"

        dynamic "env" {
          for_each = local.peer ? [var.federation_peer] : []
          content {
            name  = "TS_HOSTNAME"
            value = env.value
          }
        }
        env {
          name  = "TS_SOCKET"
          value = "/tmp/tailscaled.sock"
        }
        env {
          name        = "TS_AUTHKEY"
          secret_name = "ts-authkey"
        }
        env {
          name  = "TS_USERSPACE"
          value = "true"
        }
        env {
          name  = "TS_STATE_DIR"
          value = "/var/lib/tailscale"
        }
      }
    }
  }

  depends_on = [azurerm_role_assignment.vault_secrets]
}
