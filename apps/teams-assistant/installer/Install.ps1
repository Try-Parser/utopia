param([switch]$ValidateOnly,[string]$PayloadPath=(Join-Path $PSScriptRoot 'payload.zip'))
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.IO.Compression.FileSystem
Add-Type -AssemblyName System.Windows.Forms
$expectedPayload='@@PAYLOAD_SHA256@@'
$localRoot=[Environment]::GetFolderPath('LocalApplicationData')
$programsRoot=[IO.Path]::GetFullPath((Join-Path $localRoot 'Programs'))
$installRoot=[IO.Path]::GetFullPath((Join-Path $programsRoot 'UtopiaTeamsAssistant'))
$stageBase=if($ValidateOnly){[IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\')}else{$programsRoot}
$stage=[IO.Path]::GetFullPath((Join-Path $stageBase ('UtopiaTeamsAssistant.stage-'+[Guid]::NewGuid().ToString('N'))))
$backup=$null
$installed=$false

function Assert-Ordinary([string]$Path) {
    $cursor=[IO.Path]::GetFullPath($Path)
    while($cursor) {
        if(Test-Path -LiteralPath $cursor) {
            $item=Get-Item -LiteralPath $cursor -Force
            if(($item.Attributes -band [IO.FileAttributes]::ReparsePoint)-ne 0){throw 'Linked installation paths are not supported.'}
        }
        $parent=[IO.Directory]::GetParent($cursor)
        if($null -eq $parent){break}
        $cursor=$parent.FullName
    }
}
function Assert-Family([string]$Path,[string]$Base=$programsRoot) {
    $absolute=[IO.Path]::GetFullPath($Path).TrimEnd('\')
    $parent=[IO.Directory]::GetParent($absolute)
    if($null -eq $parent -or $parent.FullName -ne [IO.Path]::GetFullPath($Base).TrimEnd('\') -or
       [IO.Path]::GetFileName($absolute) -notmatch '^UtopiaTeamsAssistant(?:\.(?:stage|previous)-[a-f0-9]{32})?$') {
        throw 'Installation target escaped its fixed directory.'
    }
    Assert-Ordinary $absolute
}
function Assert-Tree([string]$Path) {
    $stack=New-Object 'Collections.Generic.Stack[string]'
    $stack.Push($Path);$count=0
    while($stack.Count) {
        $directory=$stack.Pop()
        foreach($item in Get-ChildItem -LiteralPath $directory -Force) {
            $count++;if($count-gt 12000){throw 'Installation directory is unexpectedly large.'}
            if(($item.Attributes-band [IO.FileAttributes]::ReparsePoint)-ne 0){throw 'Linked application files are not supported.'}
            if($item.PSIsContainer){$stack.Push($item.FullName)}
        }
    }
}
function Test-AssistantRunning {
    $data=Join-Path $localRoot 'Utopia\teams-assistant'
    $roots=@($data)
    $profiles=Join-Path $data 'profiles'
    if(Test-Path -LiteralPath $profiles) {
        Assert-Ordinary $profiles
        $roots+=@(Get-ChildItem -LiteralPath $profiles -Directory|Where-Object {$_.Name-match '^[a-f0-9]{64}$'}|ForEach-Object {$_.FullName})
    }
    foreach($root in $roots) {
        foreach($name in @('desktop.lock','worker.lock')) {
            $lock=Join-Path $root $name
            if(-not(Test-Path -LiteralPath $lock)){continue}
            Assert-Ordinary $lock
            $stream=$null
            try {
                $stream=[IO.File]::Open($lock,[IO.FileMode]::Open,[IO.FileAccess]::ReadWrite,[IO.FileShare]::ReadWrite)
                $stream.Lock(0,1);$stream.Unlock(0,1)
            } catch {return $true} finally {if($stream){$stream.Dispose()}}
        }
    }
    # Claude Desktop's Utopia extension runs the installed runtime; a folder holding a running program cannot be replaced.
    if(Test-InstallInUse){throw 'Quit Claude Desktop (or turn off the Utopia extension), then run this again.'}
    return $false
}
function Test-InstallInUse {
    $prefix=$installRoot+'\'
    foreach($process in Get-Process) {
        $path=$null
        try {$path=$process.Path} catch {$path=$null}
        if($path -and $path.StartsWith($prefix,[StringComparison]::OrdinalIgnoreCase)){return $true}
    }
    return $false
}
function Extract-VerifiedPayload {
    if((Get-FileHash -LiteralPath $PayloadPath -Algorithm SHA256).Hash.ToLowerInvariant()-ne $expectedPayload){throw 'Installer payload checksum failed.'}
    Assert-Family $stage $stageBase
    [void][IO.Directory]::CreateDirectory($stage)
    $archive=[IO.Compression.ZipFile]::OpenRead($PayloadPath)
    $names=New-Object 'Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
    $total=[int64]0
    try {
        if($archive.Entries.Count-gt 6001){throw 'Too many package entries.'}
        foreach($entry in $archive.Entries) {
            $name=$entry.FullName
            if(-not $name -or $name.Length-gt 240 -or $name.Contains('\') -or $name.Contains(':') -or $name.StartsWith('/') -or
               @($name.Split('/')|Where-Object {$_-in @('','.','..')}).Count -or -not $names.Add($name) -or
               (($entry.ExternalAttributes-shr 16)-band 0xF000)-eq 0xA000) {throw 'Unsafe package entry.'}
            if($entry.Length-gt 33554432){throw 'Package entry is too large.'}
            $total+=$entry.Length;if($total-gt 230686720){throw 'Package is too large.'}
            $destination=[IO.Path]::GetFullPath((Join-Path $stage $name.Replace('/','\')))
            if(-not $destination.StartsWith($stage+'\',[StringComparison]::OrdinalIgnoreCase)){throw 'Package entry escaped staging.'}
            Assert-Ordinary ([IO.Path]::GetDirectoryName($destination))
            [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($destination))
            $input=$entry.Open();$output=$null
            try {$output=[IO.File]::Open($destination,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write);$input.CopyTo($output)}
            finally {if($output){$output.Dispose()};$input.Dispose()}
        }
    } finally {$archive.Dispose()}
    $manifestPath=Join-Path $stage 'manifest.json'
    if(-not(Test-Path -LiteralPath $manifestPath) -or (Get-Item -LiteralPath $manifestPath).Length-gt 1048576){throw 'Invalid package manifest.'}
    $manifest=Get-Content -LiteralPath $manifestPath -Raw|ConvertFrom-Json
    if($manifest.format-ne 1 -or $manifest.product-ne 'Utopia Teams Assistant' -or $manifest.kind-ne 'windows-runtime'){throw 'Unexpected package type.'}
    $properties=@($manifest.files.PSObject.Properties)
    if($properties.Count-ne ($names.Count-1)){throw 'Manifest entry count does not match.'}
    foreach($property in $properties) {
        if(-not $names.Contains($property.Name) -or $property.Value-notmatch '^[a-f0-9]{64}$'){throw 'Invalid manifest entry.'}
        $file=Join-Path $stage $property.Name.Replace('/','\')
        if((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash.ToLowerInvariant()-ne $property.Value){throw 'Package file checksum failed.'}
    }
    $python=Join-Path $stage 'runtime\python.exe'
    if(-not(Test-Path -LiteralPath $python)){throw 'Bundled Python is missing.'}
    # A file avoids Windows PowerShell 5 removing quotes from native -c arguments.
    $probeSource=@'
import importlib
from pathlib import Path
import pkgutil
import sqlite3
import ssl
import sys
import tkinter

def offline_only(event, args):
    if event in ('subprocess.Popen', 'os.system', 'socket.connect', 'socket.bind', 'sqlite3.connect'):
        raise RuntimeError('Runtime validation cannot start application services')

sys.addaudithook(offline_only)
root = tkinter.Tk()
try:
    root.withdraw()
    root.update_idletasks()
finally:
    root.destroy()
scripts = Path(sys.argv[1]) / 'scripts'
sys.path.insert(0, str(scripts))
import teams_assistant
for module in pkgutil.iter_modules(teams_assistant.__path__, 'teams_assistant.'):
    importlib.import_module(module.name)
for name in ('teams_desktop', 'teams_reply', 'agent_world_providers', 'agent_world_activity'):
    importlib.import_module(name)
print('runtime-ok')
'@
    $probePath=Join-Path $stage 'runtime-probe.py'
    $process=$null
    try {
        [IO.File]::WriteAllText($probePath,$probeSource,(New-Object Text.UTF8Encoding($false)))
        $start=New-Object Diagnostics.ProcessStartInfo
        $start.FileName=$python
        $start.Arguments='-I "'+$probePath+'" "'+(Join-Path $stage 'app')+'"'
        $start.UseShellExecute=$false;$start.CreateNoWindow=$true
        $start.RedirectStandardOutput=$true;$start.RedirectStandardError=$true
        $process=[Diagnostics.Process]::Start($start)
        $stdoutTask=$process.StandardOutput.ReadToEndAsync()
        $stderrTask=$process.StandardError.ReadToEndAsync()
        if(-not $process.WaitForExit(30000)){$process.Kill();throw 'The bundled runtime validation timed out.'}
        $stdout=$stdoutTask.GetAwaiter().GetResult()
        $stderr=$stderrTask.GetAwaiter().GetResult()
        if($process.ExitCode-ne 0 -or $stdout.Trim()-ne 'runtime-ok' -or $stderr.Trim()){
            throw 'The bundled Python/Tk runtime or application imports could not start.'
        }
    } finally {
        if($process){$process.Dispose()}
        if(Test-Path -LiteralPath $probePath){Remove-Item -LiteralPath $probePath -Force}
    }
}
try {
    Assert-Ordinary $programsRoot
    if(-not $ValidateOnly -and (Test-AssistantRunning)){throw 'Close Utopia Teams Assistant from its tray menu, then run this installer again. Your settings are preserved.'}
    Extract-VerifiedPayload
    if($ValidateOnly) {
        Assert-Family $stage $stageBase;Assert-Tree $stage
        Remove-Item -LiteralPath $stage -Recurse -Force
        Write-Output 'Installer payload validation passed.'
        exit 0
    }
    if(Test-AssistantRunning){throw 'The assistant started during installation. Close it and try again.'}
    Assert-Family $installRoot
    if(Test-Path -LiteralPath $installRoot) {
        Assert-Tree $installRoot
        $existingManifest=Join-Path $installRoot 'manifest.json'
        if(-not(Test-Path -LiteralPath $existingManifest) -or (Get-Content -LiteralPath $existingManifest -Raw|ConvertFrom-Json).product-ne 'Utopia Teams Assistant'){
            throw 'The application directory is not a recognized Utopia installation.'
        }
        $backup=Join-Path $programsRoot ('UtopiaTeamsAssistant.previous-'+[Guid]::NewGuid().ToString('N'))
        Assert-Family $backup
        Move-Item -LiteralPath $installRoot -Destination $backup
    }
    Assert-Family $stage $stageBase;Assert-Family $installRoot
    Move-Item -LiteralPath $stage -Destination $installRoot
    $installed=$true
    $pythonw=Join-Path $installRoot 'runtime\pythonw.exe'
    $app=Join-Path $installRoot 'app'
    $script=Join-Path $app 'scripts\teams_desktop.py'
    $arguments='"'+$script+'" --resume-replies'
    $icon=Join-Path $app 'apps\teams-assistant\assets\logo.ico'
    $shell=New-Object -ComObject WScript.Shell
    foreach($folder in @([Environment]::GetFolderPath('Programs'),[Environment]::GetFolderPath('Desktop'))) {
        $link=$shell.CreateShortcut((Join-Path $folder 'Utopia Teams Assistant.lnk'))
        $link.TargetPath=$pythonw;$link.Arguments=$arguments;$link.WorkingDirectory=$app;$link.IconLocation=$icon;$link.Save()
    }
    $key='HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\UtopiaTeamsAssistant'
    [void](New-Item -Path $key -Force)
    $values=@{DisplayName='Utopia Teams Assistant';DisplayVersion='1.0.0';Publisher='Utopia';InstallLocation=$installRoot;DisplayIcon=$icon;
        UninstallString='powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "'+(Join-Path $installRoot 'Uninstall.ps1')+'"';NoModify=1;NoRepair=1}
    foreach($name in $values.Keys){
        $type=if($values[$name]-is [int]){'DWord'}else{'String'}
        [void](New-ItemProperty -LiteralPath $key -Name $name -Value $values[$name] -PropertyType $type -Force)
    }
    $taskReady=$false
    try {
        $action=New-ScheduledTaskAction -Execute $pythonw -Argument $arguments -WorkingDirectory $app
        $principal=New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
        $settings=New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
        [void](Register-ScheduledTask -TaskName 'Utopia Teams Desktop' -Action $action -Principal $principal -Settings $settings -Trigger (New-ScheduledTaskTrigger -AtLogOn -User ([Security.Principal.WindowsIdentity]::GetCurrent().Name)) -Force)
        $taskReady=$true
    } catch {$taskReady=$false}
    if($backup){Assert-Family $backup;Assert-Tree $backup;Remove-Item -LiteralPath $backup -Recurse -Force;$backup=$null}
    if($taskReady){Start-ScheduledTask -TaskName 'Utopia Teams Desktop'}
    else {(New-Object -ComObject Shell.Application).ShellExecute($pythonw,$arguments,$app,'open',1)}
    exit 0
} catch {
    if($ValidateOnly){Write-Error 'Installer payload validation failed.';exit 1}
    if($backup -and -not $installed -and -not(Test-Path -LiteralPath $installRoot)) {
        Assert-Family $backup;Assert-Family $installRoot
        Move-Item -LiteralPath $backup -Destination $installRoot
    }
    [void][Windows.Forms.MessageBox]::Show($_.Exception.Message,'Utopia installation','OK','Error')
    exit 1
} finally {
    if(Test-Path -LiteralPath $stage){Assert-Family $stage $stageBase;Assert-Tree $stage;Remove-Item -LiteralPath $stage -Recurse -Force}
}
