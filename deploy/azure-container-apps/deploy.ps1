# One command: deploy main.bicep into an existing resource group.
#   $env:BOARD_IMAGE = '<registry>/<image>:<tag>'; .\deploy.ps1 [-ExtraParameters 'ingressMode=external']
# Environment: BOARD_IMAGE (required), BOARD_RESOURCE_GROUP (default: board), BOARD_KEY_VAULT, BOARD_TS_SECRET_URL,
# BOARD_TAILNET_HOST, BOARD_TAILNET_USERS. Log in first (az login); nothing secret is read or written here.
param([string[]]$ExtraParameters = @())
$ErrorActionPreference = 'Stop'
if (-not $env:BOARD_IMAGE) { throw 'set BOARD_IMAGE to the board image' }
if (-not (Get-Command az -ErrorAction SilentlyContinue)) { throw 'the Azure CLI (az) is missing' }
$rg = if ($env:BOARD_RESOURCE_GROUP) { $env:BOARD_RESOURCE_GROUP } else { 'board' }
$state = az provider show -n Microsoft.App --query registrationState -o tsv
if ($state -ne 'Registered') { throw 'Microsoft.App is not registered: az provider register -n Microsoft.App' }
$params = @("boardImage=$($env:BOARD_IMAGE)")
if ($env:BOARD_KEY_VAULT) { $params += "keyVaultName=$($env:BOARD_KEY_VAULT)" }
if ($env:BOARD_TS_SECRET_URL) { $params += "tailscaleAuthKeySecretUrl=$($env:BOARD_TS_SECRET_URL)" }
if ($env:BOARD_TAILNET_HOST) { $params += "tailnetHost=$($env:BOARD_TAILNET_HOST)" }
if ($env:BOARD_TAILNET_USERS) { $params += "tailnetUsers=$($env:BOARD_TAILNET_USERS)" }
az deployment group create -g $rg -f (Join-Path $PSScriptRoot 'main.bicep') -p @params @ExtraParameters --query properties.outputs -o json
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
