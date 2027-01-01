// Board on Azure Container Apps: one replica, state on an Azure Files share at /data, secrets read through a
// user-assigned managed identity (akv:// references and the optional Tailscale auth key). No secret is in this file:
// the storage key is read by the platform at deploy time and the Key Vault secrets stay in the vault.
targetScope = 'resourceGroup'

@description('Prefix for every resource name.')
@minLength(3)
@maxLength(16)
param namePrefix string = 'board'

@description('Location; defaults to the resource group\'s.')
param location string = resourceGroup().location

@description('Board image (registry/name:tag), built from this repository. The board listens on 127.0.0.1 only.')
param boardImage string

@description('Relay image: forwards the replica\'s 0.0.0.0:8080 to the board on 127.0.0.1:7820 (it is also what the probes reach).')
param relayImage string = 'docker.io/alpine/socat:1.8.0.0'

@description('external: public HTTPS ingress. tailscale: no ingress; a Tailscale sidecar serves the board on the tailnet.')
@allowed(['external', 'tailscale'])
param ingressMode string = 'tailscale'

@description('Health route the probes call. The board answers /api/health.')
param healthPath string = '/api/health'

@description('Existing Key Vault the identity may read secrets from (empty: no vault access is granted).')
param keyVaultName string = ''

@description('Secret URL in that vault holding the Tailscale auth key (tailscale mode), e.g. https://<vault>.vault.azure.net/secrets/<name>.')
param tailscaleAuthKeySecretUrl string = ''

@description('BOARD_TAILNET_HOST: the board\'s tailnet name (tailscale mode).')
param tailnetHost string = ''

@description('BOARD_TAILNET_USERS: comma separated tailnet logins allowed in (tailscale mode).')
param tailnetUsers string = ''

@description('Tailscale image used in tailscale mode.')
param tailscaleImage string = 'ghcr.io/tailscale/tailscale:v1.78.1'

var suffix = uniqueString(resourceGroup().id, namePrefix)
var storageName = toLower('${take(replace(namePrefix, '-', ''), 10)}${take(suffix, 12)}')
var shareName = 'board-data'
var tailscale = ingressMode == 'tailscale'
var keyVaultSecretsUser = '4633458b-17de-408a-b874-0445c86b69e6'

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-id'
  location: location
}

resource vault 'Microsoft.KeyVault/vaults@2023-07-01' existing = if (!empty(keyVaultName)) {
  name: keyVaultName
}

resource vaultRead 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(keyVaultName)) {
  name: guid(resourceGroup().id, namePrefix, keyVaultSecretsUser, 'vault')
  scope: vault
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', keyVaultSecretsUser)
  }
}

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: storageName
  location: location
  kind: 'StorageV2'
  sku: { name: 'Standard_LRS' }
  properties: {
    minimumTlsVersion: 'TLS1_2'
    allowBlobPublicAccess: false
    supportsHttpsTrafficOnly: true
  }
}

resource files 'Microsoft.Storage/storageAccounts/fileServices@2023-05-01' = {
  parent: storage
  name: 'default'
}

resource share 'Microsoft.Storage/storageAccounts/fileServices/shares@2023-05-01' = {
  parent: files
  name: shareName
  properties: { shareQuota: 20 }
}

resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: '${namePrefix}-logs'
  location: location
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
  }
}

resource env 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: '${namePrefix}-env'
  location: location
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logs.properties.customerId
        sharedKey: logs.listKeys().primarySharedKey
      }
    }
  }
}

resource envStorage 'Microsoft.App/managedEnvironments/storages@2024-03-01' = {
  parent: env
  name: 'boarddata'
  properties: {
    azureFile: {
      accountName: storage.name
      accountKey: storage.listKeys().keys[0].value
      shareName: share.name
      accessMode: 'ReadWrite'
    }
  }
}

var probeHeaders = [{ name: 'Host', value: '127.0.0.1:7820' }]

resource app 'Microsoft.App/containerApps@2024-03-01' = {
  name: namePrefix
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identity.id}': {} }
  }
  dependsOn: [vaultRead]
  properties: {
    managedEnvironmentId: env.id
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: tailscale ? null : {
        external: true
        targetPort: 8080
        transport: 'http'
        allowInsecure: false
      }
      secrets: tailscale ? [
        {
          name: 'ts-authkey'
          keyVaultUrl: tailscaleAuthKeySecretUrl
          identity: identity.id
        }
      ] : []
    }
    template: {
      // One writer: the board locks its data folder, so a second replica would refuse to start.
      scale: { minReplicas: 1, maxReplicas: 1 }
      volumes: [
        { name: 'data', storageType: 'AzureFile', storageName: envStorage.name }
      ]
      containers: concat([
        {
          name: 'board'
          image: boardImage
          resources: { cpu: json('1.0'), memory: '2Gi' }
          env: [
            { name: 'BOARD_DATA', value: '/data' }
            { name: 'BOARD_PORT', value: '7820' }
            { name: 'AZURE_CLIENT_ID', value: identity.properties.clientId }
            { name: 'BOARD_TAILNET_HOST', value: tailnetHost }
            { name: 'BOARD_TAILNET_USERS', value: tailnetUsers }
          ]
          volumeMounts: [{ volumeName: 'data', mountPath: '/data' }]
        }
        {
          // The board answers on 127.0.0.1 only, which the platform's probes and ingress cannot reach; this
          // container shares the replica's network and carries the probes.
          name: 'relay'
          image: relayImage
          args: ['TCP-LISTEN:8080,fork,reuseaddr', 'TCP:127.0.0.1:7820']
          resources: { cpu: json('0.25'), memory: '0.5Gi' }
          probes: [
            { type: 'Startup', httpGet: { path: healthPath, port: 8080, httpHeaders: probeHeaders }, periodSeconds: 5, failureThreshold: 60 }
            { type: 'Readiness', httpGet: { path: healthPath, port: 8080, httpHeaders: probeHeaders }, periodSeconds: 10, failureThreshold: 3 }
            { type: 'Liveness', httpGet: { path: healthPath, port: 8080, httpHeaders: probeHeaders }, periodSeconds: 30, failureThreshold: 5 }
          ]
        }
      ], tailscale ? [
        {
          name: 'tailscale'
          image: tailscaleImage
          command: ['/bin/sh', '-c']
          args: ['containerboot & sleep 20; tailscale serve --bg http://127.0.0.1:7820; wait']
          resources: { cpu: json('0.25'), memory: '0.5Gi' }
          env: [
            { name: 'TS_AUTHKEY', secretRef: 'ts-authkey' }
            { name: 'TS_USERSPACE', value: 'true' }
            { name: 'TS_STATE_DIR', value: '/var/lib/tailscale' }
          ]
        }
      ] : [])
    }
  }
}

output appName string = app.name
output fqdn string = tailscale ? '' : app.properties.configuration.ingress.fqdn
output identityClientId string = identity.properties.clientId
output storageAccount string = storage.name
