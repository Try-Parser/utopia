param([switch]$ValidateOnly)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Windows.Forms
$localRoot=[Environment]::GetFolderPath('LocalApplicationData')
$programsRoot=[IO.Path]::GetFullPath((Join-Path $localRoot 'Programs'))
$installRoot=[IO.Path]::GetFullPath((Join-Path $programsRoot 'UtopiaTeamsAssistant'))
function Assert-Target {
    if([IO.Path]::GetFullPath($PSScriptRoot).TrimEnd('\')-ne $installRoot){throw 'Uninstall must run from the installed application directory.'}
    $stack=New-Object 'Collections.Generic.Stack[string]';$stack.Push($installRoot);$count=0
    $ancestor=$installRoot
    while($ancestor){
        if((Get-Item -LiteralPath $ancestor -Force).Attributes-band [IO.FileAttributes]::ReparsePoint){throw 'Linked installation paths are not supported.'}
        $parent=[IO.Directory]::GetParent($ancestor);if($null-eq $parent){break};$ancestor=$parent.FullName
    }
    while($stack.Count){foreach($item in Get-ChildItem -LiteralPath $stack.Pop() -Force){
        $count++;if($count-gt 12000){throw 'Application directory is unexpectedly large.'}
        if($item.Attributes-band [IO.FileAttributes]::ReparsePoint){throw 'Linked application files are not supported.'}
        if($item.PSIsContainer){$stack.Push($item.FullName)}
    }}
    $manifest=Get-Content -LiteralPath (Join-Path $installRoot 'manifest.json') -Raw|ConvertFrom-Json
    if($manifest.product-ne 'Utopia Teams Assistant'){throw 'This is not a recognized Utopia installation.'}
}
function Assert-Stopped {
    $data=Join-Path $localRoot 'Utopia\teams-assistant'
    $roots=@($data);$profiles=Join-Path $data 'profiles'
    if(Test-Path -LiteralPath $profiles){
        if((Get-Item -LiteralPath $profiles).Attributes-band [IO.FileAttributes]::ReparsePoint){throw 'Linked state directory.'}
        $roots+=@(Get-ChildItem -LiteralPath $profiles -Directory|Where-Object {$_.Name-match '^[a-f0-9]{64}$'}|ForEach-Object {$_.FullName})
    }
    foreach($root in $roots){foreach($name in @('desktop.lock','worker.lock')){
        $file=Join-Path $root $name;if(-not(Test-Path -LiteralPath $file)){continue}
        if((Get-Item -LiteralPath $file).Attributes-band [IO.FileAttributes]::ReparsePoint){throw 'Linked state file.'}
        $stream=$null
        try{$stream=[IO.File]::Open($file,'Open','ReadWrite','ReadWrite');$stream.Lock(0,1);$stream.Unlock(0,1)}
        catch{throw 'Close Utopia Teams Assistant from its tray menu before uninstalling. Your settings are kept.'}
        finally{if($stream){$stream.Dispose()}}
    }}
    # Claude Desktop's Utopia extension runs the installed runtime; a folder holding a running program cannot be removed.
    foreach($process in Get-Process){
        $path=$null;try{$path=$process.Path}catch{$path=$null}
        if($path -and $path.StartsWith($installRoot+'\',[StringComparison]::OrdinalIgnoreCase)){
            throw 'Quit Claude Desktop (or turn off the Utopia extension), then run this again.'
        }
    }
}
try {
    Assert-Target;Assert-Stopped
    if($ValidateOnly){Write-Output 'Uninstall target validation passed.';exit 0}
    if([Windows.Forms.MessageBox]::Show('Remove Utopia Teams Assistant? Your project folders, settings and message history will be kept.','Uninstall Utopia','OKCancel','Question')-ne 'OK'){exit 0}
    $task=Get-ScheduledTask -TaskName 'Utopia Teams Desktop' -ErrorAction SilentlyContinue
    if($task -and @($task.Actions|Where-Object {$_.Execute.StartsWith($installRoot+'\',[StringComparison]::OrdinalIgnoreCase)}).Count){
        Unregister-ScheduledTask -TaskName 'Utopia Teams Desktop' -Confirm:$false
    }
    $shell=New-Object -ComObject WScript.Shell
    foreach($folder in @([Environment]::GetFolderPath('Programs'),[Environment]::GetFolderPath('Desktop'))){
        $link=Join-Path $folder 'Utopia Teams Assistant.lnk'
        if(Test-Path -LiteralPath $link){
            $shortcut=$shell.CreateShortcut($link)
            if($shortcut.TargetPath.StartsWith($installRoot+'\',[StringComparison]::OrdinalIgnoreCase)){Remove-Item -LiteralPath $link -Force}
        }
    }
    $key='HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\UtopiaTeamsAssistant'
    if((Test-Path -LiteralPath $key) -and (Get-ItemProperty -LiteralPath $key).InstallLocation-eq $installRoot){Remove-Item -LiteralPath $key -Recurse -Force}
    Assert-Target;Assert-Stopped
    Remove-Item -LiteralPath $installRoot -Recurse -Force
    exit 0
} catch {[void][Windows.Forms.MessageBox]::Show($_.Exception.Message,'Utopia uninstall','OK','Error');exit 1}
