# Windows PowerShell 5.1; no stop/restart/migration/payment operations.
Set-StrictMode -Version 2
$ErrorActionPreference='Stop'
function Get-ProjectRoot { [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../..')) }
function Get-RootKey([string]$Root) {
    $sha=[Security.Cryptography.SHA256]::Create()
    try { ([BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Root.ToLowerInvariant())))).Replace('-','').Substring(0,20) } finally { $sha.Dispose() }
}
function Split-NativeArguments([string]$CommandLine) {
    if(-not ('SmartScale.NativeArguments' -as [type])) {
        Add-Type -TypeDefinition @'
using System; using System.Runtime.InteropServices;
namespace SmartScale { public static class NativeArguments {
 [DllImport("shell32.dll", SetLastError=true)] static extern IntPtr CommandLineToArgvW([MarshalAs(UnmanagedType.LPWStr)] string s, out int n);
 [DllImport("kernel32.dll")] static extern IntPtr LocalFree(IntPtr p);
 public static string[] Split(string s) { int n; var p=CommandLineToArgvW(s,out n); if(p==IntPtr.Zero) throw new Exception("Command line unavailable");
 try { var a=new string[n]; for(int i=0;i<n;i++) a[i]=Marshal.PtrToStringUni(Marshal.ReadIntPtr(p,i*IntPtr.Size)); return a; } finally { LocalFree(p); } }
}}
'@
    }
    [SmartScale.NativeArguments]::Split($CommandLine)
}
function Get-Option($Tokens,[string]$Name) {
    for($i=0;$i -lt $Tokens.Count;$i++) {
        if($Tokens[$i] -eq $Name -and $i+1 -lt $Tokens.Count){return $Tokens[$i+1]}
        if($Tokens[$i].StartsWith($Name+'=')){return $Tokens[$i].Substring($Name.Length+1)}
    }
    return $null
}
function Same-Path([string]$Left,[string]$Right) {
    if(-not $Left -or -not $Right){return $false}
    try { [IO.Path]::GetFullPath($Left).TrimEnd('\') -eq [IO.Path]::GetFullPath($Right).TrimEnd('\') } catch { $false }
}
function Get-ServiceSpec([string]$Root,[string]$Name) {
    switch($Name) {
        'Backend' { @{Name=$Name;Port=8000;Host='0.0.0.0';App='app.main:app';Directory=(Join-Path $Root 'backend')} }
        'Admin' { @{Name=$Name;Port=5173;Host='127.0.0.1';App='vite';Directory=(Join-Path $Root 'admin-web')} }
        'Receiver' { @{Name=$Name;Port=8001;Host='127.0.0.1';App='app.webhook_main:app';Directory=(Join-Path $Root 'backend')} }
    }
}
function Get-Listeners { @(Get-NetTCPConnection -State Listen -ErrorAction Stop) }
function Get-ProcessRecord([int]$ProcessId) { Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId" -ErrorAction Stop }
function Test-ServiceIdentity($Spec,$Process,$Context,[scriptblock]$ParentLookup) {
    if(-not $Process -or -not $Process.CommandLine -or -not $Process.ExecutablePath){return $false}
    $tokens=@(Split-NativeArguments $Process.CommandLine)
    if((Get-Option $tokens '--port') -ne [string]$Spec.Port -or (Get-Option $tokens '--host') -ne $Spec.Host){return $false}
    if($Spec.Name -eq 'Admin') {
        if(-not(Same-Path $Process.ExecutablePath $Context.Node) -or $tokens -notcontains '--strictPort'){return $false}
        $vitePath=Join-Path $Spec.Directory 'node_modules/vite/bin/vite.js'
        return @($tokens | Where-Object { Same-Path $_ $vitePath }).Count -eq 1
    }
    if((Get-Option $tokens '-m') -ne 'uvicorn' -or $tokens -notcontains $Spec.App -or $tokens -contains '--reload' -or (Get-Option $tokens '--workers')){return $false}
    if(Same-Path $Process.ExecutablePath $Context.Python){return $true}
    if(-not(Same-Path $Process.ExecutablePath $Context.BasePython)){return $false}
    # Windows venv can spawn base Python; require this project's launcher ancestry.
    $parentId=$Process.ParentProcessId
    for($depth=0;$depth -lt 6 -and $parentId;$depth++) {
        $parent=& $ParentLookup $parentId
        if(-not $parent){return $false}
        if(Same-Path $parent.ExecutablePath $Context.Python){return $true}
        $parentId=$parent.ParentProcessId
    }
    return $false
}
function Get-HttpResult([string]$Url) {
    try {
        $r=Invoke-WebRequest -UseBasicParsing -Uri $Url -TimeoutSec 2 -MaximumRedirection 0 -ErrorAction Stop
        @{Status=[int]$r.StatusCode;Body=[string]$r.Content}
    } catch {
        $status=0
        if($_.Exception.PSObject.Properties['Response'] -and $_.Exception.Response){$status=[int]$_.Exception.Response.StatusCode}
        @{Status=$status;Body=''}
    }
}
function Test-ServiceReady($Spec,[string]$Root) {
    switch($Spec.Name) {
        'Backend' {
            $health=Get-HttpResult 'http://127.0.0.1:8000/health'
            if($health.Status -ne 200){return $false}
            try {
                if(($health.Body|ConvertFrom-Json).status -ne 'ok'){return $false}
                $schema=Get-HttpResult 'http://127.0.0.1:8000/openapi.json'
                if($schema.Status -ne 200){return $false}
                $api=$schema.Body|ConvertFrom-Json
                $gate=$api.info.'x-legacy-write-gate'
                $hash=(Get-FileHash (Join-Path $Root 'backend/app/services/transactions.py') -Algorithm SHA256).Hash.ToLowerInvariant()
                return ($gate.version -eq 'legacy-write-disabled/1' -and $gate.source_sha256 -eq $hash -and $null -ne $api.paths.'/admin-reports/orders')
            } catch {return $false}
        }
        'Admin' { $r=Get-HttpResult 'http://127.0.0.1:5173/'; return ($r.Status -eq 200 -and $r.Body -match 'src/main\.tsx') }
        'Receiver' {
            $route=Get-HttpResult 'http://127.0.0.1:8001/api/webhooks/sepay'
            $docs=Get-HttpResult 'http://127.0.0.1:8001/docs'
            return ($route.Status -eq 405 -and $docs.Status -eq 404)
        }
    }
    return $false
}
function Observe-Service($Spec,$Context) {
    $listeners=@(Get-Listeners | Where-Object { $_.LocalPort -eq $Spec.Port })
    if(-not $listeners.Count){return @{State='Missing';Ready=$false;Detail='Not listening'}}
    foreach($listener in $listeners) {
        if($Spec.Host -eq '127.0.0.1' -and $listener.LocalAddress -notin @('127.0.0.1','::1')){return @{State='Conflict';Ready=$false;Detail='Unexpected non-loopback bind'}}
        $process=Get-ProcessRecord $listener.OwningProcess
        if(-not(Test-ServiceIdentity $Spec $process $Context {param($id) Get-ProcessRecord $id})){return @{State='Conflict';Ready=$false;Detail='Port owner identity mismatch; no kill/restart'}}
    }
    @{State='Owned';Ready=(Test-ServiceReady $Spec $Context.Root);Detail='Verified project process'}
}
function Ensure-Service([string]$Name,[bool]$DependenciesReady,[bool]$InspectOnly,$Adapter) {
    if(-not $DependenciesReady){return @{Name=$Name;Status='BLOCKED';Ready=$false;Started=$false;Detail='Required dependency/readiness unavailable'}}
    try {
    $seen=& $Adapter.Observe $Name
    $started=$false
    if($seen.State -eq 'Missing' -and -not $InspectOnly){& $Adapter.Start $Name;$started=$true;$seen=& $Adapter.Wait $Name}
    elseif($seen.State -eq 'Owned' -and -not $seen.Ready){$seen=& $Adapter.Wait $Name}
    $status=if($seen.State -eq 'Owned' -and $seen.Ready){'READY'}elseif($seen.State -eq 'Conflict'){'CONFLICT'}elseif($seen.State -eq 'Missing'){'MISSING'}else{'TIMEOUT'}
    @{Name=$Name;Status=$status;Ready=($status -eq 'READY');Started=$started;Detail=$seen.Detail}
    } catch { @{Name=$Name;Status='UNVERIFIED';Ready=$false;Started=$false;Detail='Process inspection/start failed; no restart or kill attempted'} }
}
function Invoke-StartupPlan([string]$Mode,$Dependencies,$Adapter,[bool]$InspectOnly=$false) {
    $results=@()
    if($Mode -eq 'All') {
        $results+=Ensure-Service 'Backend' ($Dependencies.PythonReady -and $Dependencies.DatabaseReady) $InspectOnly $Adapter
        $results+=Ensure-Service 'Admin' $Dependencies.NodeReady $InspectOnly $Adapter
    }
    $receiver=Ensure-Service 'Receiver' ($Dependencies.PythonReady -and $Dependencies.DatabaseReady) $InspectOnly $Adapter
    $results+=$receiver
    try {$tunnel=& $Adapter.Tunnel $receiver.Ready $InspectOnly}
    catch {$tunnel=@{Name='Tunnel';Status='UNVERIFIED';Ready=$false;Connected=$false;Url=$null;Detail='Tunnel inspection/start failed; no duplicate fallback'}}
    $results+=$tunnel
    $ready=@($results|Where-Object{$_.Ready}).Count
    $overall=if($ready -eq $results.Count -and $Dependencies.DatabaseReady){'READY'}elseif($ready -gt 0){'PARTIAL'}else{'FAILED'}
    @{Status=$overall;Services=$results;DatabaseReady=$Dependencies.DatabaseReady}
}
function Select-Network($Records,[bool]$HotspotOn=$false) {
    $addresses=@($Records|Where-Object{$_.Address -notmatch '^(127\.|169\.254\.|0\.)' -and $_.Up})
    $confirmed=@($addresses|Where-Object{$_.WifiDirect -and $_.IcsPrivate})
    $confidence='ICS_PRIVATE_WIFI_DIRECT'
    if(-not $confirmed.Count -and $HotspotOn){
        $direct=@($addresses|Where-Object{$_.WifiDirect})
        if($direct.Count -eq 1){$confirmed=$direct;$confidence='TETHERING_ON_UNIQUE_WIFI_DIRECT'}
    }
    $confirmedKeys=@{};foreach($r in $confirmed){$confirmedKeys[$r.Alias+'|'+$r.Address]=$true}
    $list=@(foreach($r in $addresses){
        $role=if($confirmedKeys.ContainsKey($r.Alias+'|'+$r.Address)){'HOTSPOT'}elseif($r.WifiDirect){'HOTSPOT_CANDIDATE'}elseif($r.Wireless -and $r.DefaultRoute){'WIFI_UPLINK'}else{'LAN'}
        @{Address=$r.Address;Alias=$r.Alias;Role=$role;Url=('http://'+$r.Address+':8000')}
    })
    @{HotspotUrl=$(if($confirmed.Count -eq 1){'http://'+$confirmed[0].Address+':8000'}else{$null});Addresses=$list;Confidence=$(if($confirmed.Count -eq 1){$confidence}else{'UNVERIFIED_SELECT_LAN_MANUALLY'})}
}
function Get-TetheringState {
    try {
        $null=[Windows.Networking.Connectivity.NetworkInformation,Windows.Networking.Connectivity,ContentType=WindowsRuntime]
        $profile=[Windows.Networking.Connectivity.NetworkInformation]::GetInternetConnectionProfile()
        $null=[Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager,Windows.Networking.NetworkOperators,ContentType=WindowsRuntime]
        $manager=[Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($profile)
        return ([string]$manager.TetheringOperationalState -eq 'On')
    } catch {return $false}
}
function Get-NetworkSummary {
    $private=@{}
    try {
        $sharing=New-Object -ComObject HNetCfg.HNetShare
        foreach($connection in $sharing.EnumEveryConnection) {
            $config=$sharing.INetSharingConfigurationForINetConnection($connection)
            if($config.SharingEnabled -and $config.SharingConnectionType -eq 1){$props=$sharing.NetConnectionProps($connection);$private[[string]$props.Guid]=$true}
        }
    } catch { # Read-only ICS unavailable: never guess subnet identity.
    }
    $adapters=@(Get-NetAdapter -IncludeHidden -ErrorAction Stop)
    $routes=@(Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue)
    $records=@(foreach($address in Get-NetIPAddress -AddressFamily IPv4 -ErrorAction Stop){
        $adapter=@($adapters|Where-Object{$_.ifIndex -eq $address.InterfaceIndex})|Select-Object -First 1
        if(-not $adapter){continue}
        $guid='{'+([string]$adapter.InterfaceGuid).Trim('{}')+'}'
        @{Address=$address.IPAddress;Alias=$address.InterfaceAlias;Up=($adapter.Status -eq 'Up');WifiDirect=($adapter.InterfaceDescription -match 'Wi-Fi Direct');IcsPrivate=$private.ContainsKey($guid);Wireless=($adapter.InterfaceDescription -match 'Wi-Fi|Wireless|802\.11');DefaultRoute=(@($routes|Where-Object{$_.InterfaceIndex -eq $address.InterfaceIndex}).Count -gt 0)}
    })
    Select-Network $records (Get-TetheringState)
}
function Get-TunnelLogEvidence([string]$LogPath,[datetime]$CreatedAt) {
    $url=$null
    if(-not $LogPath -or -not(Test-Path -LiteralPath $LogPath -PathType Leaf)){return $null}
    foreach($line in Get-Content -LiteralPath $LogPath -Tail 1500 -ErrorAction Stop) {
        $time=$null;$message=$line
        try{$json=$line|ConvertFrom-Json -ErrorAction Stop;$time=[datetimeoffset]::Parse($json.time).UtcDateTime;$message=[string]$json.message}catch{
            if($line -match '^(\d{4}-\d\d-\d\dT\S+Z)\s'){try{$time=[datetimeoffset]::Parse($Matches[1]).UtcDateTime}catch{}}
        }
        if($null -eq $time -or $time -lt $CreatedAt.ToUniversalTime()){continue}
        if($message -match '(?<![\w.-])https://([a-z0-9]+(?:-[a-z0-9]+)*\.trycloudflare\.com)(?![\w.-])'){$url='https://'+$Matches[1]}
    }
    $url
}
function Compare-WebhookUrl([string]$Previous,[string]$Current) { [bool]($Previous -and $Current -and $Previous -ne $Current) }
function Test-TunnelMetrics($Process,$Listeners,[scriptblock]$Http) {
    foreach($listener in @($Listeners|Where-Object{$_.OwningProcess -eq $Process.ProcessId -and $_.LocalAddress -in @('127.0.0.1','::1')})) {
        $hostAddress=if($listener.LocalAddress -eq '::1'){'[::1]'}else{'127.0.0.1'}
        $response=& $Http ('http://'+$hostAddress+':'+$listener.LocalPort+'/metrics')
        if($response.Status -eq 200 -and $response.Body -match '(?m)^cloudflared_tunnel_ha_connections(?:\{[^\r\n]*\})?\s+([0-9.eE+-]+)\s*$') {
            if([double]::Parse($Matches[1],[Globalization.CultureInfo]::InvariantCulture) -gt 0){return $true}
        }
    }
    return $false
}
function Observe-Tunnel([string]$Root) {
    $exe=Join-Path $Root 'tools/cloudflared.exe'
    $candidates=@();$uncertain=$false
    foreach($process in @(Get-CimInstance Win32_Process -Filter "Name='cloudflared.exe'" -ErrorAction Stop)) {
        if(-not $process.CommandLine -or -not $process.ExecutablePath){$uncertain=$true;continue}
        $tokens=@(Split-NativeArguments $process.CommandLine)
        if((Get-Option $tokens '--url') -eq 'http://127.0.0.1:8001'){
            if(-not(Same-Path $process.ExecutablePath $exe)){$uncertain=$true}else{$candidates+=@{Process=$process;Tokens=$tokens}}
        }
    }
    if($uncertain -or $candidates.Count -gt 1){return @{State='Conflict';Ready=$false;Connected=$false;Url=$null;Detail='Tunnel identity ambiguous; no duplicate or kill'}}
    if($candidates.Count -eq 0){return @{State='Missing';Ready=$false;Connected=$false;Url=$null;Detail='No matching tunnel'}}
    $process=$candidates[0].Process
    $url=Get-TunnelLogEvidence (Get-Option $candidates[0].Tokens '--logfile') $process.CreationDate
    $connected=Test-TunnelMetrics $process (Get-Listeners) {param($url) Get-HttpResult $url}
    $again=Get-ProcessRecord $process.ProcessId
    if(-not $again -or $again.CreationDate -ne $process.CreationDate){return @{State='Conflict';Ready=$false;Connected=$false;Url=$null;Detail='Tunnel process changed during verification'}}
    @{State='Owned';Ready=([bool]$connected -and [bool]$url);Connected=[bool]$connected;Url=$url;Detail=$(if(-not $url){'Running tunnel; process-bound URL unavailable (not guessed)'}elseif(-not $connected){'URL verified; active tunnel connection not verified'}else{'Process log URL + PID-owned metrics connection verified'})}
}
function Start-ServiceConsole([string]$Root,[string]$Service,[string]$LogFile='') {
    $worker=Join-Path $Root 'scripts/windows/service-console.ps1'
    $literal=$worker.Replace("'","''");$logLiteral=$LogFile.Replace("'","''")
    $code="& '$literal' -Service '$Service' -LogFile '$logLiteral'"
    $encoded=[Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($code))
    Start-Process -FilePath "$env:SystemRoot/System32/WindowsPowerShell/v1.0/powershell.exe" -ArgumentList @('-NoLogo','-NoProfile','-NoExit','-ExecutionPolicy','Bypass','-EncodedCommand',$encoded) -WorkingDirectory $Root -WindowStyle Normal|Out-Null
}
function Get-Dependencies([string]$Root) {
    $python=Join-Path $Root 'backend/.venv/Scripts/python.exe'
    $node=Get-Command node.exe -ErrorAction SilentlyContinue
    $npm=Get-Command npm.cmd -ErrorAction SilentlyContinue
    $result=@{Root=$Root;Python=$python;BasePython='';PythonReady=$false;DatabaseReady=$false;DatabaseCode='PROBE_UNAVAILABLE';Node=$(if($node){$node.Source}else{''});Npm=$(if($npm){$npm.Source}else{''});NodeReady=$false}
    $result.NodeReady=[bool]($node -and $npm -and (Test-Path (Join-Path $Root 'admin-web/node_modules/vite/bin/vite.js')))
    if(-not(Test-Path -LiteralPath $python)){return $result}
    $runtime=Join-Path $Root 'backend/.runtime/startup-manager'
    [IO.Directory]::CreateDirectory($runtime)|Out-Null
    $nonce=[guid]::NewGuid().ToString('N')
    $stdout=Join-Path $runtime ('probe-'+$nonce+'.json');$stderr=Join-Path $runtime ('probe-'+$nonce+'.stderr.log')
    $probe=Join-Path $Root 'backend/scripts/startup_readiness.py'
    $args=@('-B',('"'+$probe+'"'))
    $process=Start-Process -FilePath $python -ArgumentList $args -WorkingDirectory (Join-Path $Root 'backend') -WindowStyle Hidden -RedirectStandardOutput $stdout -RedirectStandardError $stderr -PassThru
    if(-not $process.WaitForExit(15000)){$result.DatabaseCode='PROBE_TIMEOUT_NO_SERVICE_STOPPED';return $result}
    try{
        $probeResult=Get-Content -LiteralPath $stdout -Raw|ConvertFrom-Json
        $result.PythonReady=[bool]$probeResult.interpreter_ready
        $result.BasePython=$probeResult.base_executable
        $result.DatabaseReady=[bool]$probeResult.database_ready
        $result.DatabaseCode=$probeResult.code
    }catch{$result.DatabaseCode='PROBE_OUTPUT_UNAVAILABLE'}
    return $result
}
function Invoke-StartupManager([string]$Root,[ValidateSet('All','Sepay')][string]$Mode='All',[switch]$InspectOnly,[switch]$NoBrowser,[int]$TimeoutSeconds=25) {
    $mutex=New-Object Threading.Mutex($false,('Local\SmartScale.Manager.'+(Get-RootKey $Root)))
    $locked=$false
    try {
        try{$locked=$mutex.WaitOne(0)}catch [Threading.AbandonedMutexException]{$locked=$true}
        if(-not $locked){throw 'Another startup manager owns this project; no processes started'}
        $context=Get-Dependencies $Root
        $adapter=@{
            Observe={param($name) Observe-Service (Get-ServiceSpec $Root $name) $context}
            Start={param($name) Start-ServiceConsole $Root $name}
            Wait={param($name)
                $clock=[Diagnostics.Stopwatch]::StartNew();$seen=$null
                do{$seen=Observe-Service (Get-ServiceSpec $Root $name) $context;if($seen.Ready -or $seen.State -eq 'Conflict'){break};Start-Sleep -Milliseconds 300}while($clock.Elapsed.TotalSeconds -lt $TimeoutSeconds)
                $seen
            }
            Tunnel={param($receiverReady,$inspect)
                if(-not $receiverReady){return @{Name='Tunnel';Status='BLOCKED';Ready=$false;Connected=$false;Url=$null;Detail='Receiver not ready; tunnel not started'}}
                $seen=Observe-Tunnel $Root
                if($seen.State -eq 'Missing' -and -not $inspect){
                    if(-not(Test-Path -LiteralPath (Join-Path $Root 'tools/cloudflared.exe'))){return @{Name='Tunnel';Status='BLOCKED';Ready=$false;Connected=$false;Url=$null;Detail='Missing tools/cloudflared.exe'}}
                    $log=Join-Path $Root ('backend/.runtime/startup-manager/tunnel-'+[guid]::NewGuid().ToString('N')+'.log')
                    Start-ServiceConsole $Root 'Tunnel' $log
                }
                $clock=[Diagnostics.Stopwatch]::StartNew()
                while(-not $seen.Ready -and $seen.State -ne 'Conflict' -and $clock.Elapsed.TotalSeconds -lt $TimeoutSeconds){Start-Sleep -Milliseconds 300;$seen=Observe-Tunnel $Root}
                @{Name='Tunnel';Status=$(if($seen.Ready){'CONNECTED'}elseif($seen.State -eq 'Conflict'){'CONFLICT'}else{'UNVERIFIED'});Ready=$seen.Ready;Connected=$seen.Connected;Url=$seen.Url;Detail=$seen.Detail}
            }
        }
        $plan=Invoke-StartupPlan $Mode $context $adapter ([bool]$InspectOnly)
        try{$network=Get-NetworkSummary}catch{$network=@{HotspotUrl=$null;Addresses=@();Confidence='DISCOVERY_UNAVAILABLE'}}
        $plan.Network=$network
        $plan.SepayDashboard='REQUIRED / UNVERIFIED'
        Write-Host "`nSMART SCALE V2.1 - START $($Mode.ToUpperInvariant())`n"
        Write-Host "[$(if($context.DatabaseReady){'OK'}else{'FAILED'})] PostgreSQL: $($context.DatabaseCode) (required 0009_retired_orders)"
        foreach($service in $plan.Services){
            $label=switch($service.Name){'Backend'{'Backend :8000'};'Admin'{'Admin Web :5173'};'Receiver'{'SePay Receiver :8001'};'Tunnel'{'Cloudflare Tunnel'}}
            Write-Host "[$(if($service.Ready){'OK'}else{$service.Status})] ${label}: $($service.Detail)"
            if($service.Name -eq 'Tunnel'){Write-Host "  Tunnel connection: $(if($service.Connected){'CONNECTED'}else{'UNVERIFIED'})"}
        }
        Write-Host "`nRaspberry Pi Backend URL:"
        if($network.HotspotUrl){Write-Host $network.HotspotUrl}else{Write-Host 'Hotspot UNVERIFIED; select the Pi-facing LAN below (not Wi-Fi uplink by default).'}
        foreach($address in $network.Addresses){Write-Host "  $($address.Role): $($address.Alias) $($address.Url)"}
        Write-Host 'Loopback / Admin Web: http://127.0.0.1:5173 (Windows only)'
        $tunnel=@($plan.Services|Where-Object{$_.Name -eq 'Tunnel'})[0]
        Write-Host "`nSePay Webhook URL:"
        if($tunnel.Url){
            $full=$tunnel.Url+'/api/webhooks/sepay';Write-Host $full
            $statePath=Join-Path $Root 'backend/.runtime/startup-manager/last-webhook.json'
            $previous=''
            if(Test-Path $statePath){try{$previous=(Get-Content $statePath -Raw|ConvertFrom-Json).Url}catch{}}
            if(Compare-WebhookUrl $previous $full){Write-Host '[ATTENTION] Tunnel URL CHANGED. Update and verify Webhook URL in SePay Dashboard.' -ForegroundColor Yellow}
            if(-not $InspectOnly){@{Url=$full;ObservedUtc=[datetime]::UtcNow.ToString('o')}|ConvertTo-Json|Set-Content $statePath -Encoding UTF8}
        }else{Write-Host 'UNVERIFIED - no process-bound current URL available; inspect the existing tunnel console.'}
        Write-Host 'SePay Dashboard verification: REQUIRED / UNVERIFIED'
        Write-Host "`nSTARTUP SUMMARY: $($plan.Status)"
        $backend=@($plan.Services|Where-Object{$_.Name -eq 'Backend' -and $_.Ready}).Count -eq 1
        $admin=@($plan.Services|Where-Object{$_.Name -eq 'Admin' -and $_.Ready}).Count -eq 1
        if($backend -and $admin -and -not $NoBrowser -and -not $InspectOnly){Start-Process 'http://127.0.0.1:5173'|Out-Null}
        return $plan
    } finally {if($locked){$mutex.ReleaseMutex()};$mutex.Dispose()}
}
Export-ModuleMember -Function *
