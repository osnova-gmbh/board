terraform {
  required_version = ">= 1.10.0"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.55"
    }
  }
}

# Sign in with `az login` (or the ARM_* environment of a service principal); the subscription comes from the
# environment (ARM_SUBSCRIPTION_ID or `az account set`), never from this folder.
provider "azurerm" {
  features {}
  resource_provider_registrations = "none"
}
