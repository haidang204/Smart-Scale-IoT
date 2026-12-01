param([ValidateSet('Backend','Admin','Receiver','Tunnel')][string]$Service,[string]$LogFile='')
$ErrorActionPreference='Stop'
Import-Module (Join-Path $PSScriptRoot 'StartupManager.psm1') -Force -DisableNameChecking
$root=Get-ProjectRoot
$host.UI.RawUI.WindowTitle='Smart Scale V2.1 - '+$Service
$mutex=New-Object Threading.Mutex($false,('Local\SmartScale.Service.'+(Get-RootKey $root)+'.'+$Service))
$locked=$false
try {
    try{$locked=$mutex.WaitOne(0)}catch [Threading.AbandonedMutexException]{$locked=$true}
    if(-not $locked){throw 'Service launch already in progress; no duplicate started'}
    if($Service -eq 'Tunnel') {
        $context=Get-Dependencies $root
        if(-not $context.DatabaseReady){throw 'Database/readiness unavailable'}
        if(-not(Observe-Service (Get-ServiceSpec $root 'Receiver') $context).Ready){throw 'Receiver not ready'}
        if((Observe-Tunnel $root).State -ne 'Missing'){throw 'Tunnel already present or identity ambiguous'}
        $runtime=Join-Path $root 'backend/.runtime/startup-manager'
        if(-not $LogFile -or -not(Same-Path ([IO.Path]::GetDirectoryName($LogFile)) $runtime) -or (Test-Path -LiteralPath $LogFile)){throw 'Fresh project-local tunnel logfile required'}
        & (Join-Path $root 'tools/cloudflared.exe') tunnel --no-autoupdate --loglevel info --logfile $LogFile --url http://127.0.0.1:8001
    } else {
        $spec=Get-ServiceSpec $root $Service
        if(@(Get-Listeners|Where-Object{$_.LocalPort -eq $spec.Port}).Count){throw 'Port occupied; no duplicate started'}
        Set-Location $spec.Directory
        if($Service -eq 'Admin'){& npm.cmd run dev -- --host 127.0.0.1 --port 5173 --strictPort}
        else {& (Join-Path $root 'backend/.venv/Scripts/python.exe') -m uvicorn $spec.App --host $spec.Host --port $spec.Port}
    }
    Write-Host "Service exited, code $LASTEXITCODE. Console remains open."
} catch {Write-Host ('[FAILED] '+$_.Exception.Message) -ForegroundColor Red}
finally {if($locked){$mutex.ReleaseMutex()};$mutex.Dispose()}
