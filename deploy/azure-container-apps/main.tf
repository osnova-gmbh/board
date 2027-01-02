# Board on Azure Container Apps: one replica, state on an Azure Files share at /data, secrets read through a
# user-assigned managed identity (akv:// references and the optional Tailscale auth key). No secret is in this folder.

locals {
  tailscale = var.ingress_mode == "tailscale"
  # tailscale: only the local `tailscale serve` talks to the board, so it listens on loopback. external: the platform's
  # ingress connects from another address, so the board listens on every interface and, because that peer is not
  # loopback, asks it for the mobile credentials (board/mobile_auth.py). Never forward outside traffic to 127.0.0.1:
  # the board trusts a loopback caller with a local Host header and hands it the owner's sign-in cookie.
  bind_host = local.tailscale ? "127.0.0.1" : "0.0.0.0"
  # The board image's user (Dockerfile: useradd --uid 10001): the share is mounted as that user, so the rootless
  # board can write its data folder, and nobody else in the replica can read it.
  board_uid = 10001
  # The node's signed federation listener (board/federation_http.py) on loopback; tailscale serve publishes it on the
  # tailnet's HTTPS port 8443 for the Master. Only when federation_node is set.
  federation_port = 7822
  suffix          = substr(md5("${data.azurerm_resource_group.this.id}/${var.name_prefix}"), 0, 10)
  storage         = "${var.name_prefix}${local.suffix}"
}

data "azurerm_resource_group" "this" {
  name = var.resource_group_name
}

data "azurerm_key_vault" "this" {
  name                = var.key_vault_name
  resource_group_name = var.resource_group_name
}

resource "azurerm_user_assigned_identity" "board" {
  name                = "${var.name_prefix}-id"
  resource_group_name = data.azurerm_resource_group.this.name
  location            = data.azurerm_resource_group.this.location
}

resource "azurerm_role_assignment" "vault_secrets" {
  scope                = data.azurerm_key_vault.this.id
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

  dynamic "secret" {
    for_each = local.tailscale ? [] : [1]
    content {
      name                = "mobile-bearer"
      key_vault_secret_id = var.mobile_bearer_secret_id
      identity            = azurerm_user_assigned_identity.board.id
    }
  }

  dynamic "ingress" {
    for_each = local.tailscale ? [] : [1]
    content {
      external_enabled           = true
      target_port                = 7820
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
      name          = "data"
      storage_type  = "AzureFile"
      storage_name  = azurerm_container_app_environment_storage.data.name
      mount_options = "uid=${local.board_uid},dir_mode=0700,file_mode=0600"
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
        name  = "BOARD_PORT"
        value = "7820"
      }
      env {
        name  = "BOARD_BIND_HOST"
        value = local.bind_host
      }
      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.board.client_id
      }
      env {
        name  = "BOARD_TAILNET_HOST"
        value = local.tailscale ? var.tailnet_host : ""
      }
      env {
        name  = "BOARD_TAILNET_USERS"
        value = local.tailscale ? var.tailnet_users : ""
      }

      dynamic "env" {
        for_each = local.tailscale ? [] : [1]
        content {
          name        = "BOARD_MOBILE_BEARER_TOKEN"
          secret_name = "mobile-bearer"
        }
      }

      # Federation stays off until the owner switches the Settings sheet to "node" (board-settings.json in /data,
      # federation.mode), because the first start copies the example settings with mode "off", which wins over
      # BOARD_FEDERATION_ENABLED. These only say where the node's listener goes once it is on.
      dynamic "env" {
        for_each = var.federation_node ? {
          BOARD_REMOTE_HOST = "127.0.0.1"
          BOARD_REMOTE_PORT = tostring(local.federation_port)
        } : {}
        content {
          name  = env.key
          value = env.value
        }
      }

      volume_mounts {
        name = "data"
        path = "/data"
      }

      # The probes sit on the board container so that a failing liveness probe restarts the board itself, not the
      # health container. They call port 8081 of the replica's shared network, where the health container answers.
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

    # GET /healthz on 8081 answers 200 only while the board answers /api/health (healthz.py, run by the board
    # image's own Python), and 503 when it does not. The board container's probes call it.
    container {
      name    = "health"
      image   = var.board_image
      command = ["python3", "-c"]
      args    = [file("${path.module}/healthz.py")]
      cpu     = 0.25
      memory  = "0.5Gi"
    }

    dynamic "container" {
      for_each = local.tailscale ? [1] : []
      content {
        name    = "tailscale"
        image   = var.tailscale_image
        command = ["/bin/sh", "-c"]
        # Serve once tailscaled answers (no fixed sleep); exit when containerboot does, so the platform restarts it.
        args = [<<-SH
          containerboot &
          pid=$!
          trap 'kill "$pid"' TERM INT
          until tailscale serve --bg http://127.0.0.1:7820; do
            kill -0 "$pid" || exit 1
            sleep 2
          done
          if [ "$SERVE_FEDERATION" = true ]; then
            until tailscale serve --bg --https=8443 http://127.0.0.1:$FEDERATION_PORT; do
              kill -0 "$pid" || exit 1
              sleep 2
            done
          fi
          wait "$pid"
        SH
        ]
        cpu    = 0.25
        memory = "0.5Gi"

        env {
          name  = "TS_HOSTNAME"
          value = split(".", var.tailnet_host)[0]
        }
        env {
          name  = "SERVE_FEDERATION"
          value = tostring(var.federation_node)
        }
        env {
          name  = "FEDERATION_PORT"
          value = tostring(local.federation_port)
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
