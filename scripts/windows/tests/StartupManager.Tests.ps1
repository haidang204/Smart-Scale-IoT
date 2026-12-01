param([string]$OutputReport='')
# Focused offline tests. No Pester/download needed; no live service/DB/HTTP calls.
$ErrorActionPreference='Stop'
Import-Module (Join-Path $PSScriptRoot '../StartupManager.psm1') -Force -DisableNameChecking
$script:results=New-Object 'System.Collections.Generic.List[object]'
function Assert($ok,[string]$message='assertion failed'){if(-not $ok){throw $message}}
function Test([string]$name,[scriptblock]$body){try{& $body;$script:results.Add(@{name=$name;result='PASS'})}catch{$script:results.Add(@{name=$name;result='FAIL';error=$_.Exception.Message})}}
function New-Fixture {
    $box=@{States=@{};Starts=(New-Object 'System.Collections.Generic.List[string]');Timeout=@{};TunnelReady=$true;TunnelPresent=$false;TunnelUrl='https://synthetic-fixture-07.trycloudflare.com'}
    foreach($n in @('Backend','Admin','Receiver')){$box.States[$n]=@{State='Missing';Ready=$false;Detail='fixture'}}
    $adapter=@{
        Observe={param($n) $box.States[$n]}.GetNewClosure()
        Start={param($n) $box.Starts.Add($n);$box.States[$n]=@{State='Owned';Ready=$true;Detail='fixture'}}.GetNewClosure()
        Wait={param($n) if($box.Timeout[$n]){@{State='Owned';Ready=$false;Detail='fixture timeout'}}else{$box.States[$n]}}.GetNewClosure()
        Tunnel={param($receiver,$inspect)
            if(-not $receiver){return @{Name='Tunnel';Status='BLOCKED';Ready=$false;Connected=$false;Url=$null;Detail='fixture blocked'}}
            if(-not $box.TunnelPresent -and -not $inspect){$box.Starts.Add('Tunnel');$box.TunnelPresent=$true}
            $ready=$box.TunnelPresent -and $box.TunnelReady -and [bool]$box.TunnelUrl
            @{Name='Tunnel';Status=$(if($ready){'CONNECTED'}else{'UNVERIFIED'});Ready=$ready;Connected=$box.TunnelReady;Url=$box.TunnelUrl;Detail='fixture'}
        }.GetNewClosure()
    }
    @{Box=$box;Adapter=$adapter;Deps=@{PythonReady=$true;DatabaseReady=$true;NodeReady=$true}}
}
Test 'all stopped: start each once, receiver before tunnel' {
    $f=New-Fixture;$r=Invoke-StartupPlan All $f.Deps $f.Adapter
    Assert ($r.Status -eq 'READY');Assert (($f.Box.Starts -join ',') -eq 'Backend,Admin,Receiver,Tunnel')
}
Test 'all running: reuse, no duplicate processes' {
    $f=New-Fixture;foreach($n in @('Backend','Admin','Receiver')){$f.Box.States[$n]=@{State='Owned';Ready=$true;Detail='fixture'}};$f.Box.TunnelPresent=$true
    $r=Invoke-StartupPlan All $f.Deps $f.Adapter;Assert ($r.Status -eq 'READY');Assert ($f.Box.Starts.Count -eq 0)
}
Test 'one missing: launch only missing service' {
    $f=New-Fixture;foreach($n in @('Backend','Receiver')){$f.Box.States[$n]=@{State='Owned';Ready=$true;Detail='fixture'}};$f.Box.TunnelPresent=$true
    $r=Invoke-StartupPlan All $f.Deps $f.Adapter;Assert (($f.Box.Starts -join ',') -eq 'Admin')
}
Test 'second click does not create duplicates' {
    $f=New-Fixture;$null=Invoke-StartupPlan All $f.Deps $f.Adapter;$null=Invoke-StartupPlan All $f.Deps $f.Adapter;Assert ($f.Box.Starts.Count -eq 4)
}
Test 'port conflict: never replace unrelated process' {
    $f=New-Fixture;$f.Box.States.Backend=@{State='Conflict';Ready=$false;Detail='other process'};$r=Invoke-StartupPlan All $f.Deps $f.Adapter
    Assert ($r.Status -eq 'PARTIAL');Assert ($f.Box.Starts -notcontains 'Backend');Assert ($r.Services[0].Status -eq 'CONFLICT')
}
Test 'PostgreSQL down blocks backend, receiver and tunnel' {
    $f=New-Fixture;$f.Deps.DatabaseReady=$false;$r=Invoke-StartupPlan All $f.Deps $f.Adapter
    Assert ($r.Status -eq 'PARTIAL');Assert (($f.Box.Starts -join ',') -eq 'Admin')
}
Test 'no dependencies gives FAILED' {
    $f=New-Fixture;$f.Deps.DatabaseReady=$false;$f.Deps.NodeReady=$false;$r=Invoke-StartupPlan All $f.Deps $f.Adapter;Assert ($r.Status -eq 'FAILED');Assert ($f.Box.Starts.Count -eq 0)
}
Test 'backend health timeout remains partial, no restart' {
    $f=New-Fixture;$f.Box.Timeout.Backend=$true;$r=Invoke-StartupPlan All $f.Deps $f.Adapter;Assert ($r.Services[0].Status -eq 'TIMEOUT');Assert (@($f.Box.Starts|Where-Object{$_ -eq 'Backend'}).Count -eq 1)
}
Test 'receiver not ready prevents tunnel startup' {
    $f=New-Fixture;$f.Box.Timeout.Receiver=$true;$r=Invoke-StartupPlan All $f.Deps $f.Adapter;Assert ($f.Box.Starts -notcontains 'Tunnel');Assert ($r.Services[3].Status -eq 'BLOCKED')
}
Test 'tunnel URL absent cannot report full READY' {
    $f=New-Fixture;$f.Box.TunnelUrl=$null;$r=Invoke-StartupPlan All $f.Deps $f.Adapter;Assert ($r.Status -eq 'PARTIAL');Assert (-not $r.Services[3].Ready)
}
Test 'SePay mode launches receiver and tunnel only' {
    $f=New-Fixture;$r=Invoke-StartupPlan Sepay $f.Deps $f.Adapter;Assert (($f.Box.Starts -join ',') -eq 'Receiver,Tunnel');Assert ($r.Services.Count -eq 2)
}
Test 'inspect-only never launches a process' {
    $f=New-Fixture;$null=Invoke-StartupPlan All $f.Deps $f.Adapter $true;Assert ($f.Box.Starts.Count -eq 0)
}
Test 'CIM inspection failure does not become free port' {
    $f=New-Fixture;$f.Adapter.Observe={param($n) throw 'fixture denied'};$r=Invoke-StartupPlan All $f.Deps $f.Adapter
    Assert ($r.Status -eq 'FAILED');Assert ($f.Box.Starts.Count -eq 0);Assert ($r.Services[0].Status -eq 'UNVERIFIED')
}
Test 'tunnel inspection failure remains UNVERIFIED' {
    $f=New-Fixture;$f.Adapter.Tunnel={param($r,$i) throw 'fixture denied'};$r=Invoke-StartupPlan All $f.Deps $f.Adapter;Assert ($r.Status -eq 'PARTIAL');Assert ($r.Services[3].Status -eq 'UNVERIFIED')
}
Test 'hotspot changes IP independently from Wi-Fi uplink' {
    $records=@(@{Address='10.88.0.1';Alias='virtual';Up=$true;WifiDirect=$true;IcsPrivate=$true;Wireless=$true;DefaultRoute=$false},@{Address='172.20.1.5';Alias='wifi';Up=$true;WifiDirect=$false;IcsPrivate=$false;Wireless=$true;DefaultRoute=$true})
    $r=Select-Network $records;Assert ($r.HotspotUrl -eq 'http://10.88.0.1:8000');Assert ($r.Addresses[1].Role -eq 'WIFI_UPLINK')
}
Test 'matching subnet alone cannot identify hotspot' {
    $r=Select-Network @(@{Address='192.168.137.1';Alias='ethernet';Up=$true;WifiDirect=$false;IcsPrivate=$false;Wireless=$false;DefaultRoute=$false})
    Assert (-not $r.HotspotUrl);Assert ($r.Addresses[0].Role -eq 'LAN')
}
Test 'Wi-Fi Direct without ICS is candidate only' {
    $r=Select-Network @(@{Address='10.1.1.1';Alias='virtual';Up=$true;WifiDirect=$true;IcsPrivate=$false;Wireless=$true;DefaultRoute=$false});Assert (-not $r.HotspotUrl);Assert ($r.Addresses[0].Role -eq 'HOTSPOT_CANDIDATE')
}
Test 'no hotspot returns fallback addresses, never uplink default' {
    $r=Select-Network @(@{Address='172.16.0.7';Alias='wifi';Up=$true;WifiDirect=$false;IcsPrivate=$false;Wireless=$true;DefaultRoute=$true});Assert (-not $r.HotspotUrl);Assert ($r.Addresses.Count -eq 1)
}
Test 'modern Mobile Hotspot On plus unique Wi-Fi Direct confirms changed IP' {
    $r=Select-Network @(@{Address='10.99.0.1';Alias='virtual';Up=$true;WifiDirect=$true;IcsPrivate=$false;Wireless=$true;DefaultRoute=$false}) $true
    Assert ($r.HotspotUrl -eq 'http://10.99.0.1:8000');Assert ($r.Confidence -eq 'TETHERING_ON_UNIQUE_WIFI_DIRECT')
}
Test 'Mobile Hotspot On with ambiguous Wi-Fi Direct adapters stays unverified' {
    $records=@(foreach($ip in @('10.99.0.1','10.98.0.1')){@{Address=$ip;Alias=$ip;Up=$true;WifiDirect=$true;IcsPrivate=$false;Wireless=$true;DefaultRoute=$false}})
    Assert (-not(Select-Network $records $true).HotspotUrl)
}
Test 'loopback and APIPA are excluded from LAN candidates' {
    $records=@(foreach($ip in @('127.0.0.1','169.254.1.2')){@{Address=$ip;Alias='x';Up=$true;WifiDirect=$false;IcsPrivate=$false;Wireless=$false;DefaultRoute=$false}})
    $r=Select-Network $records;Assert ($r.Addresses.Count -eq 0)
}
Test 'URL change emits change indicator, first observation does not' {
    Assert (Compare-WebhookUrl 'https://synthetic-fixture-04.trycloudflare.com/api/webhooks/sepay' 'https://synthetic-fixture-03.trycloudflare.com/api/webhooks/sepay')
    Assert (-not(Compare-WebhookUrl '' 'https://synthetic-fixture-03.trycloudflare.com/api/webhooks/sepay'))
    Assert (-not(Compare-WebhookUrl 'same' 'same'))
}
$fixtureDir=Join-Path ([IO.Path]::GetTempPath()) ('Smart Scale startup tests '+[guid]::NewGuid().ToString('N'))
[IO.Directory]::CreateDirectory($fixtureDir)|Out-Null
Test 'process log URL must be timestamped after process start' {
    $path=Join-Path $fixtureDir 'tunnel.log'
    [IO.File]::WriteAllText($path,"2026-01-01T00:00:00Z INF https://synthetic-fixture-06.trycloudflare.com`n2026-12-01T00:00:03Z INF https://synthetic-fixture-01.trycloudflare.com`n")
    Assert ((Get-TunnelLogEvidence $path ([datetime]'2026-12-01T00:00:00Z')) -eq 'https://synthetic-fixture-01.trycloudflare.com')
}
Test 'old or untimestamped URL is not evidence' {
    $path=Join-Path $fixtureDir 'old.log';[IO.File]::WriteAllText($path,"https://synthetic-fixture-08.trycloudflare.com`n2026-01-01T00:00:00Z INF https://synthetic-fixture-04.trycloudflare.com`n")
    Assert (-not(Get-TunnelLogEvidence $path ([datetime]'2026-12-01T00:00:00Z')))
}
Test 'JSON tunnel log supported' {
    $path=Join-Path $fixtureDir 'json.log';[IO.File]::WriteAllText($path,'{"time":"2026-12-01T00:00:03Z","message":"https://synthetic-fixture-02.trycloudflare.com"}')
    Assert ((Get-TunnelLogEvidence $path ([datetime]'2026-12-01T00:00:00Z')) -eq 'https://synthetic-fixture-02.trycloudflare.com')
}
Test 'previous process URL one second before creation is rejected' {
    $path=Join-Path $fixtureDir 'near-start.log';[IO.File]::WriteAllText($path,"2026-12-01T00:00:02Z INF https://synthetic-fixture-05.trycloudflare.com`n")
    Assert (-not(Get-TunnelLogEvidence $path ([datetime]'2026-12-01T00:00:03Z')))
}
Test 'missing log yields no invented hostname' {Assert (-not(Get-TunnelLogEvidence (Join-Path $fixtureDir 'missing.log') ([datetime]::UtcNow)))}
Test 'active metrics must belong to exact tunnel PID on loopback' {
    $proc=@{ProcessId=100};$listeners=@(@{OwningProcess=100;LocalAddress='127.0.0.1';LocalPort=2222})
    Assert (Test-TunnelMetrics $proc $listeners {param($u) @{Status=200;Body="cloudflared_tunnel_ha_connections 2`n"}})
    Assert (-not(Test-TunnelMetrics @{ProcessId=101} $listeners {param($u) throw 'must not query other PID'}))
}
Test 'zero active connections cannot be CONNECTED' {
    Assert (-not(Test-TunnelMetrics @{ProcessId=100} @(@{OwningProcess=100;LocalAddress='127.0.0.1';LocalPort=2222}) {param($u) @{Status=200;Body='cloudflared_tunnel_ha_connections 0'}}))
}
Test 'metrics bound non-loopback are not queried' {
    Assert (-not(Test-TunnelMetrics @{ProcessId=100} @(@{OwningProcess=100;LocalAddress='0.0.0.0';LocalPort=2222}) {param($u) throw 'must not query unsafe bind'}))
}
$context=@{Python='D:\A B\backend\.venv\Scripts\python.exe';BasePython='C:\Python\python.exe';Node='C:\Node\node.exe'}
Test 'native tokenization and identity support spaces' {
    $proc=@{ExecutablePath=$context.Python;CommandLine='"D:\A B\backend\.venv\Scripts\python.exe" -m uvicorn app.main:app --host 0.0.0.0 --port 8000';ParentProcessId=0}
    Assert (Test-ServiceIdentity (Get-ServiceSpec 'D:\A B' Backend) $proc $context {param($id) $null})
}
Test 'base Python alone from another project is rejected' {
    $proc=@{ExecutablePath=$context.BasePython;CommandLine='python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8000';ParentProcessId=1}
    Assert (-not(Test-ServiceIdentity (Get-ServiceSpec 'D:\A B' Backend) $proc $context {param($id) $null}))
}
Test 'venv parent attests Windows base Python child' {
    $proc=@{ExecutablePath=$context.BasePython;CommandLine='python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8000';ParentProcessId=1}
    $parent=@{ExecutablePath=$context.Python;ParentProcessId=0}
    Assert (Test-ServiceIdentity (Get-ServiceSpec 'D:\A B' Backend) $proc $context {param($id) $parent})
}
Test 'receiver host 0.0.0.0 is rejected' {
    $proc=@{ExecutablePath=$context.Python;CommandLine='python.exe -m uvicorn app.webhook_main:app --host 0.0.0.0 --port 8001';ParentProcessId=0}
    Assert (-not(Test-ServiceIdentity (Get-ServiceSpec 'D:\A B' Receiver) $proc $context {param($id) $null}))
}
Test 'different application on backend port is rejected' {
    $proc=@{ExecutablePath=$context.Python;CommandLine='python.exe -m uvicorn other:app --host 0.0.0.0 --port 8000';ParentProcessId=0}
    Assert (-not(Test-ServiceIdentity (Get-ServiceSpec 'D:\A B' Backend) $proc $context {param($id) $null}))
}
Test 'Admin project Vite identity and strictPort verified' {
    $proc=@{ExecutablePath=$context.Node;CommandLine='node.exe "D:\A B\admin-web\node_modules\.bin\..\vite\bin\vite.js" --host 127.0.0.1 --port 5173 --strictPort';ParentProcessId=0}
    Assert (Test-ServiceIdentity (Get-ServiceSpec 'D:\A B' Admin) $proc $context {param($id) $null})
}
Test 'PowerShell files parse without syntax errors' {
    foreach($file in Get-ChildItem (Join-Path $PSScriptRoot '..') -File|Where-Object{$_.Extension -in @('.ps1','.psm1')}){
        $tokens=$null;$errors=$null;$null=[Management.Automation.Language.Parser]::ParseFile($file.FullName,[ref]$tokens,[ref]$errors);Assert ($errors.Count -eq 0) $file.Name
    }
}
Test 'launch console quotes spaces and apostrophes without cmd injection' {
    $module=Get-Module StartupManager
    & $module {
        function script:Start-Process {param($FilePath,$ArgumentList,$WorkingDirectory,$WindowStyle)
            $code=[Text.Encoding]::Unicode.GetString([Convert]::FromBase64String($ArgumentList[-1]))
            if($WindowStyle -ne 'Normal' -or $code -notlike '*O''''Brien*' -or $code -notlike '*service-console.ps1*'){throw 'Encoded launch arguments invalid'}
            $tokens=$null;$errors=$null;$null=[Management.Automation.Language.Parser]::ParseInput($code,[ref]$tokens,[ref]$errors)
            if($errors.Count){throw 'Encoded launch script invalid'}
        }
        Start-ServiceConsole "D:\A B\O'Brien" Backend
        Remove-Item Function:script:Start-Process
    }
}
Test 'no process/service/network mutation commands in manager' {
    $body=Get-Content (Join-Path $PSScriptRoot '../StartupManager.psm1') -Raw
    Assert ($body -notmatch '(?im)^\s*(Stop-Process|Restart-Service|Stop-Service|Set-NetIPAddress|Remove-NetIPAddress|Set-NetFirewallRule)\b')
}
# Whole-manager integration using module-local mocks, including the real closure
# adapter wiring. No Get-CimInstance/Get-Net*/Start-Process/DB probe can run here.
Test 'whole manager adapter wiring and browser gating with mocks' {
    $module=Get-Module StartupManager
    & $module {
        $script:fakeStarts=New-Object 'System.Collections.Generic.List[string]'
        $script:fakeStates=@{}
        function script:Get-Dependencies([string]$Root){@{Root=$Root;PythonReady=$true;DatabaseReady=$true;NodeReady=$true;DatabaseCode='MOCK_READY'}}
        function script:Observe-Service($Spec,$Context){if($script:fakeStates[$Spec.Name]){@{State='Owned';Ready=$true;Detail='MOCK'}}else{@{State='Missing';Ready=$false;Detail='MOCK'}}}
        function script:Start-ServiceConsole($Root,$Service,$LogFile){$script:fakeStarts.Add($Service);$script:fakeStates[$Service]=$true}
        function script:Observe-Tunnel($Root){@{State='Owned';Ready=$true;Connected=$true;Url=$null;Detail='MOCK'}}
        function script:Get-NetworkSummary{@{HotspotUrl=$null;Addresses=@();Confidence='MOCK'}}
        function script:Start-Process{throw 'Browser must not open with NoBrowser'}
        $result=Invoke-StartupManager -Root 'D:\Mock Startup Project' -NoBrowser
        if($result.Status -ne 'READY' -or ($script:fakeStarts -join ',') -ne 'Backend,Admin,Receiver'){throw 'Whole-manager closure wiring failed'}
    }
}
$failed=@($script:results|Where-Object{$_.result -eq 'FAIL'})
$report=@{suite='Windows startup manager focused offline mocks';passed=$script:results.Count-$failed.Count;failed=$failed.Count;tests=@($script:results.ToArray());production_services_started=$false;database_accessed=$false;fixture_directory=$fixtureDir}
if($OutputReport){$reportPath=$OutputReport}else{$reportPath=Join-Path $PSScriptRoot '../../../.runtime/test-results/startup-manager.json'}
[IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($reportPath))|Out-Null
$report|ConvertTo-Json -Depth 8|Set-Content $reportPath -Encoding UTF8
[pscustomobject]@{suite=$report.suite;passed=$report.passed;failed=$report.failed}|ConvertTo-Json
foreach($failure in $failed){Write-Output ($failure.name+': '+$failure.error)}
if($failed.Count){exit 1}
