param(
    [Parameter(Mandatory=$true)][ValidateSet('baseline','watch','cancel')][string]$Mode,
    [Parameter(Mandatory=$true)][string]$State,
    [Parameter(Mandatory=$true)][string]$Receipt
)
$ErrorActionPreference='Stop'
$expectedChrome='C:\Program Files\Google\Chrome\Application\chrome.exe'
$timer=[Diagnostics.Stopwatch]::StartNew()
$stage='initialization'
$metadataIncompleteSeen=$false
function Epoch { [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0 }
# Pure inventory contract: an unreadable Node is unknown, never unrelated.
function GetConnectorInventory($items,[string]$profile) {
    $candidates=@();$unknown=0
    foreach($item in $items){
        if($null -eq $item -or $item.Name -isnot [string] -or $item.Name -notin @('node.exe','chrome.exe')){$unknown++;continue}
        if($item.Name -ne 'node.exe'){continue}
        $idsComplete=$true
        foreach($field in @('ProcessId','ParentProcessId')){
            $number=$item.$field
            if(($number -isnot [int] -and $number -isnot [uint32] -and $number -isnot [long]) -or
               $number -le 0 -or $number -gt [int]::MaxValue){$idsComplete=$false}
        }
        if(-not $idsComplete -or $item.CommandLine -isnot [string] -or [string]::IsNullOrWhiteSpace($item.CommandLine)){$unknown++;continue}
        if($item.CommandLine -match 'chrome-devtools-mcp|work_browser_driver\.mjs|cdp_owned_probe\.mjs' -or
           $item.CommandLine.IndexOf($profile,[StringComparison]::OrdinalIgnoreCase) -ge 0){$candidates+=,$item}
    }
    return [pscustomobject]@{Complete=($unknown -eq 0);Candidates=@($candidates);UnknownCount=$unknown}
}
function GetMetadataDisposition($inventory,[string]$mode,[double]$now,[double]$deadline) {
    if($mode -eq 'watch' -and $now -ge $deadline-1){
        if(-not $inventory.Complete){return 'metadata_deadline'}
        return 'ownership_denied'
    }
    if(-not $inventory.Complete){if($mode -eq 'watch'){return 'metadata_incomplete'};return 'metadata_denied'}
    return 'ready'
}
function TestExactConnectorInventory($inventory,[int]$connectorPid,[int]$parentPid) {
    return ($inventory.Complete -and $inventory.Candidates.Count -eq 1 -and
        $inventory.Candidates[0].ProcessId -eq $connectorPid -and $inventory.Candidates[0].ParentProcessId -eq $parentPid)
}
function ExceptionCategory($errorRecord) {
    $exception=$errorRecord.Exception
    if($exception -is [UnauthorizedAccessException]){return 'access'}
    if($exception -is [ArgumentException]){return 'argument'}
    if($exception -is [IO.IOException]){return 'io'}
    if($exception -is [Management.Automation.RuntimeException]){return 'runtime'}
    return 'other'
}
function SamePath([string]$a,[string]$b) {
    [string]::Equals([IO.Path]::GetFullPath($a).TrimEnd('\'),[IO.Path]::GetFullPath($b).TrimEnd('\'),[StringComparison]::OrdinalIgnoreCase)
}
function SafeFile([string]$path,[long]$maximum) {
    $item=Get-Item -LiteralPath $path
    if($item.PSIsContainer -or $item.Length -gt $maximum){throw 'invalid_file'}
    if(($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0){throw 'linked_file'}
    for($at=$item.Directory;$null -ne $at;$at=$at.Parent){
        if(($at.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0){throw 'linked_file'}
    }
    return $item.FullName
}
function ReadState {
    $null=SafeFile $State 16384
    $value=Get-Content -LiteralPath $State -Raw | ConvertFrom-Json
    if($value.version -ne 1 -or @($value.command).Count -ne 4 -or $value.command[2] -cne '--profile' -or
       -not (SamePath $value.profile (Join-Path $env:LOCALAPPDATA 'Google\Chrome\User Data')) -or
       -not (SamePath $value.command[3] $value.profile) -or
       -not (SamePath $value.command[1] (Join-Path $PSScriptRoot 'work_browser_driver.mjs')) -or
       $value.node_sha256 -notmatch '^[0-9a-f]{64}$' -or $value.script_sha256 -notmatch '^[0-9a-f]{64}$' -or
       $value.request_token -notmatch '^[0-9a-f]{64}$'){throw 'invalid_state'}
    return $value
}
function SaveDocument([string]$destination,$value) {
    $json=$value | ConvertTo-Json -Depth 8 -Compress
    if([Text.Encoding]::UTF8.GetByteCount($json) -gt 16384){throw 'receipt_bound'}
    $temporary=$destination+'.new'
    $stream=[IO.File]::Open($temporary,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
    try{$bytes=[Text.Encoding]::UTF8.GetBytes($json);$stream.Write($bytes,0,$bytes.Length)}finally{$stream.Dispose()}
    if(Test-Path -LiteralPath $destination){$null=SafeFile $destination 16384;[IO.File]::Replace($temporary,$destination,[NullString]::Value)}
    else{[IO.File]::Move($temporary,$destination)}
}
function SaveReceipt($value) { SaveDocument $Receipt $value }
function SaveDiagnostic([string]$status,[string]$reason,[string]$category='none') {
    # A separate bounded receipt cannot erase an attempted/unknown invocation.
    SaveDocument ($Receipt+'.diagnostic') ([ordered]@{version=1;status=$status;mode=$Mode;stage=$script:stage;
        reason=$reason;exception_category=$category})
}
try {
    Add-Type -AssemblyName UIAutomationClient
    Add-Type -AssemblyName UIAutomationTypes
    Add-Type -ReferencedAssemblies UIAutomationClient,UIAutomationTypes -TypeDefinition @'
using System;using System.Collections.Generic;using System.Diagnostics;using System.Runtime.InteropServices;
using System.Security.Cryptography;using System.Text;using System.Text.RegularExpressions;using System.Windows.Automation;
public sealed class DebugProcess:IDisposable {
 [DllImport("kernel32.dll",SetLastError=true)]static extern IntPtr OpenProcess(uint access,bool inherit,int pid);
 [DllImport("kernel32.dll")]static extern bool GetProcessTimes(IntPtr h,out long c,out long e,out long k,out long u);
 [DllImport("kernel32.dll",CharSet=CharSet.Unicode)]static extern bool QueryFullProcessImageName(IntPtr h,uint flags,StringBuilder name,ref int count);
 [DllImport("kernel32.dll")]static extern uint WaitForSingleObject(IntPtr h,uint ms);
 [DllImport("kernel32.dll")]static extern bool CloseHandle(IntPtr h);
 [DllImport("shell32.dll",CharSet=CharSet.Unicode)]static extern IntPtr CommandLineToArgvW(string line,out int count);
 [DllImport("kernel32.dll")]static extern IntPtr LocalFree(IntPtr h);
 public IntPtr Handle;public long Created;public string Path;
 public DebugProcess(int pid){Handle=OpenProcess(0x101000,false,pid);if(Handle==IntPtr.Zero)throw new InvalidOperationException();
  try{long e,k,u;if(!GetProcessTimes(Handle,out Created,out e,out k,out u))throw new InvalidOperationException();
   int count=32768;var name=new StringBuilder(count);if(!QueryFullProcessImageName(Handle,0,name,ref count)||!Alive())throw new InvalidOperationException();Path=name.ToString();
  }catch{Dispose();throw;}}
 public bool Alive(){return Handle!=IntPtr.Zero&&WaitForSingleObject(Handle,0)==258;}
 public void Dispose(){if(Handle!=IntPtr.Zero){CloseHandle(Handle);Handle=IntPtr.Zero;}}
 public static string[] Args(string line){int count;var h=CommandLineToArgvW(line,out count);if(h==IntPtr.Zero)throw new InvalidOperationException();
  try{if(count<1||count>64)throw new InvalidOperationException();var a=new string[count];for(int i=0;i<count;i++)a[i]=Marshal.PtrToStringUni(Marshal.ReadIntPtr(h,i*IntPtr.Size));return a;}finally{LocalFree(h);}}
 public static string Hash(string text){using(var sha=SHA256.Create()){return BitConverter.ToString(sha.ComputeHash(Encoding.UTF8.GetBytes(text))).Replace("-","").ToLowerInvariant();}}
}
public sealed class DebugScan {
 public bool Complete=true,Matched;public int PromptCount,AllowCount,CancelCount,Nodes,Window;
 public string ScopeSha256,AllowSha256,CancelSha256,WindowSha256;public List<int> Windows=new List<int>();public Dictionary<string,string> WindowKeys=new Dictionary<string,string>();
 static List<AutomationElement> elements;static List<int> parents;static List<int> roots;
 static List<int> titles,hints,allows,cancels;static Stopwatch clock;static DebugScan report;
 static string Key(AutomationElement e){return DebugProcess.Hash(string.Join(",",e.GetRuntimeId()));}
 static bool Inside(int index,int ancestor){for(int at=index;at>=0;at=parents[at])if(at==ancestor)return true;return false;}
 static void Walk(AutomationElement element,int parent,int root,int depth){
  if(depth>30||elements.Count>=1000||clock.ElapsedMilliseconds>2500){report.Complete=false;return;}
  try{var kind=element.Current.ControlType;var cls=element.Current.ClassName;
   if(kind==ControlType.Document||kind==ControlType.Tab||kind==ControlType.TabItem||kind==ControlType.Edit||kind==ControlType.DataItem||kind==ControlType.ListItem||cls=="Chrome_RenderWidgetHostHWND")return;
   int index=elements.Count;elements.Add(element);parents.Add(parent);roots.Add(root);
   if(!element.Current.IsOffscreen){
    if(kind==ControlType.Text){string name=element.Current.Name??"";
     if(name=="Allow remote debugging?")titles.Add(index);
     if(Regex.IsMatch(name,"remote debugging|debugging connection|debugging request|debug this browser|debugger.{0,30}connect",RegexOptions.IgnoreCase))hints.Add(index);}
    if(kind==ControlType.Button){string name=element.Current.Name??"";
     if(name=="Allow"||name=="Allow debugging"||name=="Allow remote debugging")allows.Add(index);
     if(name=="Cancel"||name=="Deny"||name=="Don't allow"||name=="Block")cancels.Add(index);}}
   var child=TreeWalker.ControlViewWalker.GetFirstChild(element);
   while(child!=null){Walk(child,index,root,depth+1);if(!report.Complete)return;child=TreeWalker.ControlViewWalker.GetNextSibling(child);}
  }catch(ElementNotAvailableException){report.Complete=false;}catch(InvalidOperationException){report.Complete=false;}}
 public static DebugScan Select(int pid){
  report=new DebugScan();elements=new List<AutomationElement>();parents=new List<int>();roots=new List<int>();
  titles=new List<int>();hints=new List<int>();allows=new List<int>();cancels=new List<int>();clock=Stopwatch.StartNew();
  var windows=AutomationElement.RootElement.FindAll(TreeScope.Children,new PropertyCondition(AutomationElement.ProcessIdProperty,pid));
  if(windows.Count<1||windows.Count>8){report.Complete=false;return report;}
  foreach(AutomationElement window in windows){try{int handle=window.Current.NativeWindowHandle;
   if(handle<=0||report.Windows.Contains(handle)){report.Complete=false;break;}
   report.Windows.Add(handle);report.WindowKeys[handle.ToString()]=Key(window);Walk(window,-1,handle,0);
  }catch(ElementNotAvailableException){report.Complete=false;}catch(InvalidOperationException){report.Complete=false;}}
  var keys=new List<string>();foreach(var pair in report.WindowKeys)keys.Add(pair.Key+":"+pair.Value);keys.Sort(StringComparer.Ordinal);
  report.WindowSha256=DebugProcess.Hash(string.Join("|",keys));
  report.Nodes=elements.Count;report.PromptCount=hints.Count;report.AllowCount=allows.Count;report.CancelCount=cancels.Count;
  if(!report.Complete||allows.Count!=1||cancels.Count!=1||titles.Count<1||titles.Count>4)return report;
  int a=allows[0],c=cancels[0];if(elements[a].Current.Name!="Allow"||elements[c].Current.Name!="Cancel")return report;
  for(int ancestor=parents[a];ancestor>=0;ancestor=parents[ancestor]){
   if(parents[ancestor]<0)continue;bool found=Inside(c,ancestor);
   foreach(int t in titles)found=found&&Inside(t,ancestor);foreach(int t in hints)found=found&&Inside(t,ancestor);
   if(found){report.Matched=true;report.Window=roots[a];report.ScopeSha256=Key(elements[ancestor]);report.AllowSha256=Key(elements[a]);report.CancelSha256=Key(elements[c]);return report;}}
  return report;}
 public static bool Invoke(int pid,string action,string scope,string allow,string cancel,string windows,Func<bool> guard){
  var current=Select(pid);if(!current.Matched||current.WindowSha256!=windows||current.ScopeSha256!=scope||current.AllowSha256!=allow||current.CancelSha256!=cancel)return false;
  var button=elements[action=="allow"?allows[0]:cancels[0]];string wanted=action=="allow"?"Allow":"Cancel";
  if(button.Current.ProcessId!=pid||button.Current.Name!=wanted||!button.Current.IsEnabled||button.Current.IsOffscreen)return false;
  var patterns=button.GetSupportedPatterns();AutomationPattern invoke=null;int count=0;
  foreach(var pattern in patterns)if(pattern.Id==10000&&pattern.ProgrammaticName=="InvokePatternIdentifiers.Pattern"){invoke=pattern;count++;}
  object implementation;if(count!=1||invoke==null||!button.TryGetCurrentPattern(invoke,out implementation)||!(implementation is InvokePattern)||!guard())return false;
  if(button.Current.Name!=wanted||!button.Current.IsEnabled||button.Current.IsOffscreen)return false;
  ((InvokePattern)implementation).Invoke();return true;}
}
'@
    $stateValue=ReadState
    $helper=Get-CimInstance Win32_Process -Filter "ProcessId=$PID" -OperationTimeoutSec 2
    if([int]$helper.ParentProcessId -ne [int]$stateValue.parent_pid){throw 'not_parent_owned'}
    $parent=[DebugProcess]::new([int]$stateValue.parent_pid)
    $chrome=$null
    try {
        function Inventory {
            $items=@(Get-CimInstance Win32_Process -Filter "Name='chrome.exe' OR Name='node.exe'" -OperationTimeoutSec 2)
            if($items.Count -gt 256){throw 'process_bound'}
            return $items
        }
        $items=@(Inventory)
        if($Mode -eq 'baseline') {
            $stage='baseline_inventory'
            $inventory=GetConnectorInventory $items $stateValue.profile
            if(-not $inventory.Complete){SaveDiagnostic 'denied' 'metadata_denied';exit 1}
            $main=@($items | Where-Object {$_.Name -eq 'chrome.exe' -and $_.CommandLine -and $_.CommandLine -notmatch '(?:^|\s)--type(?:=|\s)'})
            if($main.Count -ne 1 -or $inventory.Candidates.Count -ne 0){throw 'ambiguous_chrome_or_connector'}
            $chrome=[DebugProcess]::new([int]$main[0].ProcessId)
            if(-not (SamePath $chrome.Path $expectedChrome)){throw 'unapproved_chrome_path'}
            $null=SafeFile $chrome.Path 16777216
            $signature=Get-AuthenticodeSignature -LiteralPath $chrome.Path
            $commonName=[regex]::Matches($signature.SignerCertificate.Subject,'(?:^|,)\s*CN=([^,]+)')
            $organization=[regex]::Matches($signature.SignerCertificate.Subject,'(?:^|,)\s*O=([^,]+)')
            if($signature.Status -ne 'Valid' -or
                $commonName.Count -ne 1 -or $commonName[0].Groups[1].Value -cne 'Google LLC' -or
                $signature.SignerCertificate.GetNameInfo([Security.Cryptography.X509Certificates.X509NameType]::SimpleName,$false) -cne 'Google LLC' -or
                $organization.Count -ne 1 -or $organization[0].Groups[1].Value -cne 'Google LLC'){throw 'unapproved_chrome_signer'}
            $argv=[DebugProcess]::Args($main[0].CommandLine)
            $profiles=@();for($i=1;$i -lt $argv.Count;$i++){
                if($argv[$i] -eq '--user-data-dir'){if($i+1 -ge $argv.Count){throw 'missing_profile'};$profiles+=,$argv[++$i]}
                elseif($argv[$i].StartsWith('--user-data-dir=')){$profiles+=,$argv[$i].Substring(16)}
            }
            if($profiles.Count -gt 1 -or ($profiles.Count -eq 1 -and -not (SamePath $profiles[0] $stateValue.profile))){throw 'wrong_chrome_profile'}
            $stage='baseline_scan'
            $scan=[DebugScan]::Select([int]$main[0].ProcessId)
            if(-not $scan.Complete -or $scan.PromptCount -ne 0 -or $scan.AllowCount -ne 0 -or $scan.CancelCount -ne 0 -or -not $chrome.Alive()){throw 'baseline_prompt_or_incomplete'}
            SaveReceipt ([ordered]@{version=1;status='baseline_clear';complete=$true;signed_exact_chrome=$true;profile_exact=$true;
                node_candidates=0;prompt_count=0;allow_count=0;cancel_count=0;checked_epoch=(Epoch);parent_created=$parent.Created;
                chrome_pid=[int]$main[0].ProcessId;chrome_created=$chrome.Created;chrome_sha256=(Get-FileHash -LiteralPath $chrome.Path -Algorithm SHA256).Hash.ToLowerInvariant();
                profile_sha256=[DebugProcess]::Hash([IO.Path]::GetFullPath($stateValue.profile).ToLowerInvariant());windows=@($scan.Windows);window_keys=$scan.WindowKeys})
        } else {
            $base=$stateValue.baseline
            $chrome=[DebugProcess]::new([int]$base.chrome_pid)
            function Ownership([bool]$cancel) {
                $script:ownershipReason='ownership_denied'
                $script:stateValue=ReadState
                $now=Epoch
                if(-not $parent.Alive() -or $parent.Created -ne $base.parent_created -or -not $chrome.Alive() -or
                   $chrome.Created -ne $base.chrome_created -or -not (SamePath $chrome.Path $expectedChrome) -or
                   (Get-FileHash -LiteralPath $chrome.Path -Algorithm SHA256).Hash.ToLowerInvariant() -cne $base.chrome_sha256 -or
                   -not $base.complete -or -not $base.signed_exact_chrome -or -not $base.profile_exact -or $base.node_candidates -ne 0 -or
                   $base.prompt_count -ne 0 -or $base.allow_count -ne 0 -or $base.cancel_count -ne 0 -or
                   $stateValue.started_epoch -lt $base.checked_epoch -or $stateValue.started_epoch-$base.checked_epoch -gt 30 -or
                   $stateValue.deadline_epoch-$stateValue.started_epoch -gt 40){return $false}
                $all=@(Inventory);$inventory=GetConnectorInventory $all $stateValue.profile
                $inventoryMode=if($cancel){'cancel'}else{'watch'}
                $script:ownershipReason=GetMetadataDisposition $inventory $inventoryMode (Epoch) $stateValue.deadline_epoch
                if($script:ownershipReason -ne 'ready'){
                    if(-not $inventory.Complete){$script:metadataIncompleteSeen=$true}
                    $status=if($script:ownershipReason -eq 'metadata_incomplete'){'waiting'}else{'denied'}
                    SaveDiagnostic $status $script:ownershipReason
                    return $false
                }
                if($script:metadataIncompleteSeen){SaveDiagnostic 'recovered' 'metadata_incomplete'}
                $script:ownershipReason='ownership_denied'
                $nodes=@($inventory.Candidates)
                if($cancel){
                    if($stateValue.phase -cne 'failed' -or $nodes.Count -ne 0 -or $now-$stateValue.deadline_epoch -gt 30 -or
                       @(Get-CimInstance Win32_Process -Filter ('ProcessId='+[int]$stateValue.connector_pid) -OperationTimeoutSec 2).Count -ne 0){return $false}
                    $seen=$stateValue.observed
                    return ($seen.prompt_observed -and $seen.complete -and $seen.request_token -ceq $stateValue.request_token -and
                        $seen.chrome_created -eq $base.chrome_created -and $seen.connector_created -eq $stateValue.connector_created -and
                        $seen.connector_pid -eq $stateValue.connector_pid -and $seen.observed_epoch -ge $stateValue.started_epoch -and
                        $seen.observed_epoch -lt $stateValue.deadline_epoch)
                }
                if($stateValue.phase -cne 'pending' -or $now -lt $stateValue.started_epoch -or $now -ge $stateValue.deadline_epoch-1 -or
                   -not (TestExactConnectorInventory $inventory ([int]$stateValue.connector_pid) ([int]$stateValue.parent_pid))){return $false}
                $node=[DebugProcess]::new([int]$stateValue.connector_pid)
                try {
                    if($node.Created -ne $stateValue.connector_created -or -not (SamePath $node.Path $stateValue.command[0]) -or
                       $node.Created/10000000.0-11644473600.0 -lt $base.checked_epoch){return $false}
                    $args=[DebugProcess]::Args($nodes[0].CommandLine)
                    if($args.Count -ne 4){return $false}
                    for($j=0;$j -lt 4;$j++){if($j -eq 2){if($args[$j] -cne '--profile'){return $false}}
                        elseif(-not (SamePath $args[$j] $stateValue.command[$j])){return $false}}
                    $null=SafeFile $node.Path 134217728;$null=SafeFile $stateValue.command[1] 131072
                    return ($node.Alive() -and (Get-FileHash -LiteralPath $node.Path -Algorithm SHA256).Hash.ToLowerInvariant() -ceq $stateValue.node_sha256 -and
                        (Get-FileHash -LiteralPath $stateValue.command[1] -Algorithm SHA256).Hash.ToLowerInvariant() -ceq $stateValue.script_sha256)
                }finally{$node.Dispose()}
            }
            function SameWindows($scan) {
                if(-not $scan.Complete -or $scan.Windows.Count -ne @($base.windows).Count){return $false}
                foreach($window in $scan.Windows){if($window -notin $base.windows -or $scan.WindowKeys[[string]$window] -cne $base.window_keys.([string]$window)){return $false}}
                return $true
            }
            do {
                $cancel=$Mode -eq 'cancel'
                $stage=if($cancel){'cancel_inventory'}else{'ownership_inventory'}
                if(-not (Ownership $cancel)){
                    if(-not $cancel -and $script:ownershipReason -eq 'metadata_incomplete'){Start-Sleep -Milliseconds 100;continue}
                    SaveDiagnostic 'denied' $script:ownershipReason
                    break
                }
                $stage='native_scan'
                $scan=[DebugScan]::Select([int]$base.chrome_pid)
                if(-not (SameWindows $scan)){throw 'native_tree_or_window_changed'}
                if($scan.Matched){
                    if($cancel -and ($scan.ScopeSha256 -cne $stateValue.observed.scope_sha256 -or
                       $scan.AllowSha256 -cne $stateValue.observed.allow_sha256 -or $scan.CancelSha256 -cne $stateValue.observed.cancel_sha256)){break}
                    $observed=if($cancel){$stateValue.observed.observed_epoch}else{Epoch}
                    $result=[ordered]@{version=1;status='observed';request_token=$stateValue.request_token;prompt_observed=$true;complete=$true;
                        chrome_pid=$base.chrome_pid;chrome_created=$base.chrome_created;connector_pid=$stateValue.connector_pid;connector_created=$stateValue.connector_created;
                        window=$scan.Window;scope_sha256=$scan.ScopeSha256;allow_sha256=$scan.AllowSha256;cancel_sha256=$scan.CancelSha256;
                        observed_epoch=$observed;allow_attempted=(-not $cancel);cancel_attempted=$cancel;invoke_completed=$false;allow_invoked=$false;cancel_invoked=$false}
                    SaveReceipt $result
                    $action=if($cancel){'cancel'}else{'allow'}
                    $guard=[Func[bool]]{$script:stage='pre_invoke_ownership';Ownership ($Mode -eq 'cancel')}
                    $stage='native_invoke'
                    $invoked=[DebugScan]::Invoke([int]$base.chrome_pid,$action,$scan.ScopeSha256,$scan.AllowSha256,$scan.CancelSha256,$scan.WindowSha256,$guard)
                    $result.invoke_completed=$true;$result[$action+'_invoked']=$invoked;$result.status=if($invoked){'invoked'}else{'invoke_refused'}
                    SaveReceipt $result
                    if(-not $invoked -and -not $cancel -and $script:ownershipReason -eq 'metadata_incomplete'){
                        Start-Sleep -Milliseconds 100;continue
                    }
                    break
                }
                if($cancel){break}
                Start-Sleep -Milliseconds 100
            }while($Mode -eq 'watch' -and (Epoch) -lt $stateValue.deadline_epoch)
            if($Mode -eq 'watch' -and $script:ownershipReason -eq 'metadata_incomplete'){
                SaveDiagnostic 'denied' 'metadata_deadline'
            }
        }
    } finally {if($null -ne $chrome){$chrome.Dispose()};$parent.Dispose()}
    exit 0
} catch {
    # No traceback, UI names, command lines, account data or owner page text escape.
    try{SaveDiagnostic 'failed' 'native_failure' (ExceptionCategory $_)}catch{}
    exit 1
}
