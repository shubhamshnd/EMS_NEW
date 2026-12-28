# Run once on the server, in an Administrator PowerShell. Installs packages and starts the app at every boot.
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
if (-not (Test-Path .env)) {
    Copy-Item .env.example .env
    Write-Host 'Created .env. Fill in the PostgreSQL password (and HOST), then run this script again.'
    exit 1
}
function Assert-Ok($what) { if ($LASTEXITCODE -ne 0) { throw "$what failed" } }

if (-not (Test-Path .venv)) { python -m venv .venv; Assert-Ok 'Creating .venv' }
$py = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
# A "wheels" folder means an offline server; see README.
if (Test-Path wheels) { & $py -m pip install --no-index --find-links wheels -r requirements.txt }
else { & $py -m pip install -r requirements.txt }
Assert-Ok 'Installing packages'

$action = New-ScheduledTaskAction -Execute $py -Argument 'app.py' -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -AtStartup
# ExecutionTimeLimit 0: Windows otherwise kills tasks after 3 days.
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
Stop-ScheduledTask -TaskName 'EMS Collector' -ErrorAction SilentlyContinue
Register-ScheduledTask -TaskName 'EMS Collector' -Action $action -Trigger $trigger -Settings $settings -User 'SYSTEM' -RunLevel Highest -Force | Out-Null
Start-ScheduledTask -TaskName 'EMS Collector'
Write-Host 'EMS Collector is running. Log: logs\app.log'
