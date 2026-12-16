#requires -Version 5.1
<#
.SYNOPSIS
    Manage the current user's Yobiru Codex Bridge logon task.
.EXAMPLE
    .\scripts\windows-task.ps1 Preview -Config .\bridge.toml
.EXAMPLE
    .\scripts\windows-task.ps1 Install -Config .\bridge.toml -Python C:\Python314\python.exe
.EXAMPLE
    .\scripts\windows-task.ps1 Start
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('Preview', 'Install', 'Start', 'Stop', 'Status', 'Uninstall')]
    [string]$Action = 'Preview',
    [string]$Config,
    [string]$Python
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$name = 'Yobiru-Codex-Bridge'
$description = 'Managed by yobiru-codex-bridge/scripts/windows-task.ps1'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()

function Resolve-BridgeFile([string]$Path) {
    $item = Get-Item -LiteralPath $Path
    # Task Scheduler expands environment variables in action fields.
    if ($item -isnot [IO.FileInfo] -or $item.FullName -notmatch '^[A-Za-z]:\\[^%"]+$') {
        throw "Expected a local file without percent signs: $Path"
    }
    return $item.FullName
}

if ($Action -in 'Preview', 'Install') {
    if (-not $Config) { throw '-Config is required for Preview and Install.' }
    if (-not $Python) { $Python = @(Get-Command python.exe -CommandType Application)[0].Source }
    $Python = Resolve-BridgeFile $Python
    if ((Split-Path -Leaf $Python) -ne 'python.exe') { throw '-Python must point to python.exe.' }
    if ($root -notmatch '^[A-Za-z]:\\[^%"]+$') { throw 'Use a local checkout without percent signs.' }
    $pythonw = Resolve-BridgeFile (Join-Path (Split-Path -Parent $Python) 'pythonw.exe')
    $Config = Resolve-BridgeFile $Config
    $arguments = '-m yobiru_bridge --config "{0}" run' -f $Config
    if ($Action -eq 'Preview') {
        [pscustomobject]@{
            TaskName = $name
            Execute = $pythonw
            Arguments = $arguments
            WorkingDirectory = $root
            LogonUser = $identity.Name
        }
        return
    }
} elseif ($Config -or $Python) {
    throw '-Config and -Python are only used for Preview and Install.'
}

try {
    $task = Get-ScheduledTask -TaskPath '\' -TaskName $name -ErrorAction Stop
} catch {
    if ($_.FullyQualifiedErrorId -notlike 'CmdletizationQuery_NotFound*') { throw }
    $task = $null
}

if ($task) {
    $exec = $task.Actions[0]
    $principal = $task.Principal
    if ($task.Description -ne $description -or $task.Actions.Count -ne 1 -or
        $exec.WorkingDirectory -ne $root -or $exec.Execute -notmatch '^[A-Za-z]:\\([^%"]+\\)?pythonw\.exe$' -or
        $exec.Arguments -notmatch '^-m yobiru_bridge --config "[A-Za-z]:\\[^%"]+" run$' -or
        $principal.UserId -notin $identity.Name, $identity.User.Value, $env:USERNAME -or
        $principal.LogonType -ne 'Interactive' -or $principal.RunLevel -ne 'Limited') {
        throw "Refusing to manage an unrelated or modified task named $name."
    }
    if ($Action -eq 'Install') {
        if ($exec.Execute -ne $pythonw -or $exec.Arguments -ne $arguments) {
            throw 'A different configuration is installed. Stop and Uninstall it before changing paths.'
        }
        Write-Output "$name is already installed."
        return
    }
} elseif ($Action -ne 'Install') {
    if ($Action -eq 'Start') { throw "$name is not installed." }
    Write-Output "$name is not installed."
    return
}

switch ($Action) {
    'Install' {
        Push-Location -LiteralPath $root
        try {
            & $Python -m yobiru_bridge --config $Config doctor
            if ($LASTEXITCODE -ne 0) { throw 'Bridge doctor failed. Task not registered.' }
        } finally {
            Pop-Location
        }
        # pythonw runs without a console. Keep the task visible for inspection.
        $settings = @{
            ExecutionTimeLimit = [TimeSpan]::Zero
            MultipleInstances = 'IgnoreNew'
            AllowStartIfOnBatteries = $true
            DontStopIfGoingOnBatteries = $true
            RestartCount = 10
            RestartInterval = New-TimeSpan -Minutes 1
        }
        $definition = @{
            TaskName = $name
            TaskPath = '\'
            Description = $description
            Action = New-ScheduledTaskAction -Execute $pythonw -Argument $arguments -WorkingDirectory $root
            Trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity.Name
            Principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Limited
            Settings = New-ScheduledTaskSettingsSet @settings
        }
        Register-ScheduledTask @definition
    }
    'Start' { Start-ScheduledTask -InputObject $task }
    'Stop' { Stop-ScheduledTask -InputObject $task }
    'Status' {
        $info = Get-ScheduledTaskInfo -InputObject $task
        [pscustomobject]@{
            TaskName = $name
            State = $task.State
            LastRunTime = $info.LastRunTime
            LastTaskResult = $info.LastTaskResult
            Execute = $exec.Execute
            Arguments = $exec.Arguments
            WorkingDirectory = $exec.WorkingDirectory
        }
    }
    'Uninstall' {
        if ($task.State -in 'Running', 'Queued') { throw 'Stop the task before uninstalling.' }
        Unregister-ScheduledTask -InputObject $task -Confirm:$false
    }
}
