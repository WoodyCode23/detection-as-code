// Sends the subscription Activity Log (the AzureActivity table) to the workspace.
// Subscription scope:
//   az deployment sub create -l <region> -f infra/subscription.bicep -p workspaceResourceId=<id>
// Teardown note: this setting lives on the subscription, not in the resource
// group, so deleting the resource group does not remove it (infra/teardown.* do).

targetScope = 'subscription'

@description('Resource id of the Log Analytics workspace (output workspaceResourceId of main.bicep).')
param workspaceResourceId string

@description('Name of the diagnostic setting.')
param settingName string = 'activity-log-to-sentinel'

resource activityLog 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: settingName
  properties: {
    workspaceId: workspaceResourceId
    logs: [
      {
        category: 'Administrative'
        enabled: true
      }
      {
        category: 'Security'
        enabled: true
      }
      {
        category: 'Policy'
        enabled: true
      }
      {
        category: 'Alert'
        enabled: true
      }
      {
        category: 'ServiceHealth'
        enabled: false
      }
      {
        category: 'Recommendation'
        enabled: false
      }
      {
        category: 'Autoscale'
        enabled: false
      }
      {
        category: 'ResourceHealth'
        enabled: false
      }
    ]
  }
}
