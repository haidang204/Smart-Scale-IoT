param([ValidateSet('All','Sepay')][string]$Mode='All',[switch]$InspectOnly,[switch]$NoBrowser,[ValidateRange(1,60)][int]$TimeoutSeconds=25)
$ErrorActionPreference='Stop'
try {
    Import-Module (Join-Path $PSScriptRoot 'StartupManager.psm1') -Force -DisableNameChecking
    $result=Invoke-StartupManager -Root (Get-ProjectRoot) -Mode $Mode -InspectOnly:$InspectOnly -NoBrowser:$NoBrowser -TimeoutSeconds $TimeoutSeconds
    if($result.Status -eq 'READY'){exit 0}
    if($result.Status -eq 'PARTIAL'){exit 2}
    exit 1
} catch {Write-Host '[FAILED] Startup inspection/start unavailable. No service was killed or restarted. Check dependencies and process-inspection permissions.' -ForegroundColor Red;exit 1}
