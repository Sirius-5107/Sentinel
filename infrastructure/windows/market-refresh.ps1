[CmdletBinding()]
param([switch]$Run)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$cli = Join-Path $repo '.venv\Scripts\sentinel.exe'
if (-not (Test-Path -LiteralPath $cli)) {
    throw 'Run uv sync in the Sentinel repository before registering the refresh.'
}

if ($Run) {
    Set-Location -LiteralPath $repo
    $state = Join-Path $repo '.sentinel'
    New-Item -ItemType Directory -Path $state -Force | Out-Null
    $log = Join-Path $state 'market-refresh.log'
    # Record the latest run without growing the log on every refresh.
    & $cli quant refresh *> $log
    exit $LASTEXITCODE
}

$taskName = 'Sentinel Market Refresh'
$account = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$actionArgs = @{
    Execute = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    Argument = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File "{0}" -Run' -f $PSCommandPath
    WorkingDirectory = $repo
}
$action = New-ScheduledTaskAction @actionArgs
$india = [TimeZoneInfo]::FindSystemTimeZoneById('India Standard Time')
$nowIndia = [TimeZoneInfo]::ConvertTime([DateTimeOffset]::UtcNow, $india)
$indiaTime = $nowIndia.Date.AddHours(12).AddMinutes(30)
$target = [DateTimeOffset]::new($indiaTime, $india.GetUtcOffset($indiaTime))
$trigger = New-ScheduledTaskTrigger -Daily -At $target.LocalDateTime
$trigger.StartBoundary = $target.ToString("yyyy-MM-dd'T'HH:mm:sszzz", [Globalization.CultureInfo]::InvariantCulture)
$principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive -RunLevel Limited
$settingsArgs = @{
    StartWhenAvailable = $true
    MultipleInstances = 'IgnoreNew'
    ExecutionTimeLimit = New-TimeSpan -Minutes 10
    AllowStartIfOnBatteries = $true
    DontStopIfGoingOnBatteries = $true
}
$registration = @{
    TaskName = $taskName
    Action = $action
    Trigger = $trigger
    Principal = $principal
    Settings = New-ScheduledTaskSettingsSet @settingsArgs
    Force = $true
}
Register-ScheduledTask @registration | Out-Null
Get-ScheduledTaskInfo -TaskName $taskName | Select-Object TaskName, NextRunTime, LastTaskResult
