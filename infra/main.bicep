// Lab infrastructure for the detection-as-code repo: a Log Analytics workspace
// with Microsoft Sentinel, data collection rules, watchlists and a cost budget.
//
// Deploy at resource group scope (infra/deploy.sh or deploy.ps1 do this for you):
//   az deployment group create -g <rg> -f infra/main.bicep -p @infra/parameters.json
//
// The AzureActivity diagnostic setting lives at subscription scope: infra/subscription.bicep.
// The analytics rules come from `python -m dac export` (build/sentinel/all-rules.json).

targetScope = 'resourceGroup'

@description('Name of the Log Analytics workspace.')
param workspaceName string = 'law-dac-lab'

@description('Azure region. Defaults to the resource group region.')
param location string = resourceGroup().location

@description('Days to keep data (Sentinel analytics tier).')
@minValue(30)
@maxValue(730)
param retentionInDays int = 90

@description('Daily ingestion cap in GB. Ingestion stops for the day when it is reached, so a misconfigured source cannot run up a bill. The Sentinel free trial covers 10 GB/day (confirm current terms); the default stays under that.')
@minValue(1)
param dailyQuotaGb int = 5

@description('Monthly budget in your billing currency. An alert is sent at 80 percent actual and 100 percent forecast.')
@minValue(1)
param budgetAmount int = 25

@description('Email address that receives budget alerts. Supply it in infra/parameters.json (git-ignored), never in source.')
param budgetContactEmail string

@description('First day of the budget period (must be the first of a month). Defaults to the current month.')
param budgetStartDate string = utcNow('yyyy-MM-01T00:00:00Z')

@description('Name of the budget resource.')
param budgetName string = 'budget-dac-lab'

// ---------------------------------------------------------------------------
// Workspace and Sentinel
// ---------------------------------------------------------------------------

resource workspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: workspaceName
  location: location
  properties: {
    sku: {
      name: 'PerGB2018'
    }
    retentionInDays: retentionInDays
    workspaceCapping: {
      dailyQuotaGb: dailyQuotaGb
    }
  }
}

resource sentinel 'Microsoft.SecurityInsights/onboardingStates@2024-03-01' = {
  name: 'default'
  scope: workspace
  properties: {}
}

// ---------------------------------------------------------------------------
// Data collection rules (attach machines to them after deployment)
// ---------------------------------------------------------------------------

// Event ids the rules in detections/ read: process creation (4688), logon
// success and failure (4624, 4625), account created (4720), member added to a
// local group (4732), audit log cleared (1102), service installed (4697),
// scheduled task created (4698), object access (4663).
var windowsEventIds = [
  4688
  4624
  4625
  4720
  4732
  1102
  4697
  4698
  4663
]
var windowsXPath = 'Security!*[System[(${join(map(windowsEventIds, id => 'EventID=${id}'), ' or ')})]]'

resource windowsDcr 'Microsoft.Insights/dataCollectionRules@2023-03-11' = {
  name: 'dcr-windows-security'
  location: location
  kind: 'Windows'
  properties: {
    description: 'Windows Security events used by the detection rules. Needs Audit Process Creation and command line logging on the machine (see docs/lab.md).'
    dataSources: {
      windowsEventLogs: [
        {
          name: 'securityEvents'
          streams: [
            'Microsoft-SecurityEvent'
          ]
          xPathQueries: [
            windowsXPath
          ]
        }
      ]
    }
    destinations: {
      logAnalytics: [
        {
          name: 'sentinelWorkspace'
          workspaceResourceId: workspace.id
        }
      ]
    }
    dataFlows: [
      {
        streams: [
          'Microsoft-SecurityEvent'
        ]
        destinations: [
          'sentinelWorkspace'
        ]
      }
    ]
  }
  dependsOn: [
    sentinel
  ]
}

// Linux syslog. Machines outside Azure (a home lab, a VPS at another provider)
// must be onboarded to Azure Arc before they can be associated with this rule.
resource linuxDcr 'Microsoft.Insights/dataCollectionRules@2023-03-11' = {
  name: 'dcr-linux-syslog'
  location: location
  kind: 'Linux'
  properties: {
    description: 'Linux syslog facilities auth, authpriv and cron. Non-Azure machines need Azure Arc first.'
    dataSources: {
      syslog: [
        {
          name: 'authAndCron'
          streams: [
            'Microsoft-Syslog'
          ]
          facilityNames: [
            'auth'
            'authpriv'
            'cron'
          ]
          logLevels: [
            'Debug'
            'Info'
            'Notice'
            'Warning'
            'Error'
            'Critical'
            'Alert'
            'Emergency'
          ]
        }
      ]
    }
    destinations: {
      logAnalytics: [
        {
          name: 'sentinelWorkspace'
          workspaceResourceId: workspace.id
        }
      ]
    }
    dataFlows: [
      {
        streams: [
          'Microsoft-Syslog'
        ]
        destinations: [
          'sentinelWorkspace'
        ]
      }
    ]
  }
  dependsOn: [
    sentinel
  ]
}

// ---------------------------------------------------------------------------
// Watchlists
// ---------------------------------------------------------------------------

// Seeded from the allowlist in detections/ai_agents/unexpected_mcp_server/rule.yaml.
// tests/test_infra.py fails if the two drift apart.
var approvedMcpServers = [
  '@modelcontextprotocol/server-filesystem'
  '@playwright/mcp'
  'mcp-server-git'
]

resource approvedMcpWatchlist 'Microsoft.SecurityInsights/watchlists@2024-03-01' = {
  name: 'ApprovedMcpServers'
  scope: workspace
  properties: {
    displayName: 'ApprovedMcpServers'
    description: 'MCP servers that AI agents may launch. Lower case, no version suffix. Used by the unexpected MCP server rule.'
    provider: 'Custom'
    source: 'Local file'
    contentType: 'text/csv'
    itemsSearchKey: 'ServerId'
    numberOfLinesToSkip: 0
    rawContent: 'ServerId\n${join(approvedMcpServers, '\n')}\n'
  }
  dependsOn: [
    sentinel
  ]
}

// Empty for now: the intel module fills these in later.
resource vulnerableAssetsWatchlist 'Microsoft.SecurityInsights/watchlists@2024-03-01' = {
  name: 'VulnerableAssets'
  scope: workspace
  properties: {
    displayName: 'VulnerableAssets'
    description: 'Hosts or products known to be exposed to a vulnerability under watch. Filled by the intel module.'
    provider: 'Custom'
    source: 'Local file'
    contentType: 'text/csv'
    itemsSearchKey: 'Asset'
    numberOfLinesToSkip: 0
    rawContent: 'Asset,Product,Cve,Notes\n'
  }
  dependsOn: [
    sentinel
  ]
}

resource vendorWatchWatchlist 'Microsoft.SecurityInsights/watchlists@2024-03-01' = {
  name: 'VendorWatch'
  scope: workspace
  properties: {
    displayName: 'VendorWatch'
    description: 'Vendors and products to watch for new advisories. Filled by the intel module.'
    provider: 'Custom'
    source: 'Local file'
    contentType: 'text/csv'
    itemsSearchKey: 'Vendor'
    numberOfLinesToSkip: 0
    rawContent: 'Vendor,Product,Notes\n'
  }
  dependsOn: [
    sentinel
  ]
}

// ---------------------------------------------------------------------------
// Budget with alert (resource group scope)
// ---------------------------------------------------------------------------

resource budget 'Microsoft.Consumption/budgets@2023-11-01' = {
  name: budgetName
  properties: {
    category: 'Cost'
    amount: budgetAmount
    timeGrain: 'Monthly'
    timePeriod: {
      startDate: budgetStartDate
    }
    notifications: {
      actual80: {
        enabled: true
        operator: 'GreaterThan'
        threshold: 80
        thresholdType: 'Actual'
        contactEmails: [
          budgetContactEmail
        ]
      }
      forecast100: {
        enabled: true
        operator: 'GreaterThan'
        threshold: 100
        thresholdType: 'Forecasted'
        contactEmails: [
          budgetContactEmail
        ]
      }
    }
  }
}

output workspaceName string = workspace.name
output workspaceResourceId string = workspace.id
output windowsDcrId string = windowsDcr.id
output linuxDcrId string = linuxDcr.id
output dailyQuotaGb int = dailyQuotaGb
