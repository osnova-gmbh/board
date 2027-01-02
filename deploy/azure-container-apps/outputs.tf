output "app_name" {
  value = azurerm_container_app.board.name
}

output "fqdn" {
  description = "Public name in external mode; empty in tailscale mode."
  value       = local.tailscale ? "" : azurerm_container_app.board.ingress[0].fqdn
}

output "identity_client_id" {
  value = azurerm_user_assigned_identity.board.client_id
}

output "storage_account" {
  value = azurerm_storage_account.board.name
}
