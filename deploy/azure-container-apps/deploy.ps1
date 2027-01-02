# One command: OpenTofu init, plan and apply of this folder into an existing resource group.
#   $env:BOARD_IMAGE = '<registry>/<image>:<tag>'; .\deploy.ps1 [-ExtraArguments '-var','ingress_mode=external']
# Environment: BOARD_IMAGE and BOARD_KEY_VAULT (required), BOARD_RESOURCE_GROUP (default: board),
# BOARD_TS_SECRET_ID, BOARD_TAILNET_HOST, BOARD_TAILNET_USERS. Protect the saved plan and state.
param([string[]]$ExtraArguments = @())
$ErrorActionPreference = 'Stop'
if (-not $env:BOARD_IMAGE) { throw 'set BOARD_IMAGE to the board image' }
if (-not $env:BOARD_KEY_VAULT) { throw 'set BOARD_KEY_VAULT to the existing vault name' }
if (-not (Get-Command tofu -ErrorAction SilentlyContinue)) { throw 'OpenTofu (tofu) is missing' }
$rg = if ($env:BOARD_RESOURCE_GROUP) { $env:BOARD_RESOURCE_GROUP } else { 'board' }
$vars = @('-var', "board_image=$($env:BOARD_IMAGE)", '-var', "resource_group_name=$rg")
$vars += '-var', "key_vault_name=$($env:BOARD_KEY_VAULT)"
if ($env:BOARD_TS_SECRET_ID) { $vars += '-var', "tailscale_authkey_secret_id=$($env:BOARD_TS_SECRET_ID)" }
if ($env:BOARD_TAILNET_HOST) { $vars += '-var', "tailnet_host=$($env:BOARD_TAILNET_HOST)" }
if ($env:BOARD_TAILNET_USERS) { $vars += '-var', "tailnet_users=$($env:BOARD_TAILNET_USERS)" }
tofu "-chdir=$PSScriptRoot" init -input=false
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
tofu "-chdir=$PSScriptRoot" plan -input=false -out=board.tfplan @vars @ExtraArguments
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
tofu "-chdir=$PSScriptRoot" apply -input=false board.tfplan
exit $LASTEXITCODE
