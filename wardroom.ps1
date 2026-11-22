<#
.SYNOPSIS
  Windows-side control for Wardroom. The system itself runs inside WSL2 (Linux is required for gVisor sandboxes);
  Windows only needs a browser.

.EXAMPLE
  .\wardroom.ps1 install     # one-time: Docker Engine + gVisor + sandbox image + Python env inside WSL (asks nothing, needs root in WSL)
  .\wardroom.ps1 start       # start core + Stoa in the background and open the web app
  .\wardroom.ps1 start -Mock # same, with the scripted offline model (no API key needed; for kicking the tyres)
  .\wardroom.ps1 start -NoBrowser   # start without opening a browser tab
  .\wardroom.ps1 login       # sign in to the Claude API with OAuth inside WSL (no API key); 'auth' shows who is signed in
  .\wardroom.ps1 status | stop | restart | logs | open
  .\wardroom.ps1 autostart   # start Wardroom automatically when you sign in to Windows (unautostart removes it)
#>
param(
  [Parameter(Position = 0)][ValidateSet('install', 'start', 'stop', 'restart', 'status', 'logs', 'open', 'login', 'auth', 'autostart', 'unautostart')]
  [string]$Command = 'status',
  [string]$Distro = 'Ubuntu-24.04',
  [switch]$Mock,
  [switch]$NoBrowser
)
$ErrorActionPreference = 'Stop'
$CoreUrl = 'http://localhost:7700'
$ProbeUrl = 'http://127.0.0.1:7700'   # health checks go straight to IPv4: 'localhost' tries ::1 first and can eat the timeout
$TaskName = 'Wardroom'

function Invoke-Wsl { param([string[]]$WslArgs) & wsl.exe -d $Distro @WslArgs }
function Get-RepoPath { (Invoke-Wsl @('--', 'wslpath', '-a', ($PSScriptRoot -replace '\\', '/'))).Trim() }
function Get-LinuxUser { (Invoke-Wsl @('--', 'id', '-un')).Trim() }
function Test-Up {
  try { (Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 "$ProbeUrl/api/health").StatusCode -eq 200 } catch { $false }
}

function Start-Wardroom {
  if (Test-Up) { Write-Host "Wardroom is already running at $CoreUrl"; return }
  $repo = Get-RepoPath
  $runArgs = @('-d', $Distro, '--', 'bash', "$repo/ops/run.sh")
  if ($Mock) { $runArgs += '--mock' }
  # The hidden wsl.exe process is what keeps the WSL VM (and therefore every agent) alive.
  Start-Process -FilePath 'wsl.exe' -ArgumentList $runArgs -WindowStyle Hidden
  foreach ($i in 1..40) { if (Test-Up) { break }; Start-Sleep -Milliseconds 500 }
  if (Test-Up) { Write-Host "Wardroom is up: $CoreUrl" } else { Write-Warning "Wardroom did not come up. Run '.\wardroom.ps1 logs', or 'bash ops/run.sh' inside WSL to see why." }
}

function Stop-Wardroom {
  # The logic lives in ops/ctl.sh: an inline shell command does not survive PowerShell -> wsl.exe -> shell quoting.
  $repo = Get-RepoPath
  Invoke-Wsl @('--', 'bash', "$repo/ops/ctl.sh", 'stop') | Out-Null
  if ($LASTEXITCODE -ne 0) { Write-Warning 'Wardroom did not stop cleanly; see .\wardroom.ps1 logs' }
  else { Write-Host 'Wardroom stopped. Sandboxes and hosted app containers keep their state.' }
}

switch ($Command) {
  'install' {
    $repo = Get-RepoPath; $user = Get-LinuxUser
    Write-Host "Provisioning $Distro as root for user '$user' (Docker Engine, gVisor, networks, firewall, sandbox image, Python env)..."
    & wsl.exe -d $Distro -u root -- bash "$repo/ops/provision.sh" $user
    if ($LASTEXITCODE -ne 0) { throw "Provisioning failed (exit $LASTEXITCODE)." }
    Write-Host "`nDone. Start it with:  .\wardroom.ps1 start"
  }
  'start'   { Start-Wardroom; if ((Test-Up) -and -not $NoBrowser) { Start-Process $CoreUrl } }
  'stop'    { Stop-Wardroom }
  'restart' { Stop-Wardroom; Start-Sleep 1; Start-Wardroom }
  'open'    { Start-Process $CoreUrl }
  'logs'    { $repo = Get-RepoPath; Invoke-Wsl @('--', 'bash', "$repo/ops/ctl.sh", 'logs', '60') }
  'status'  {
    if (Test-Up) {
      $s = Invoke-RestMethod "$ProbeUrl/api/settings"
      Write-Host "Wardroom $($s.version) is running at $CoreUrl"
      Write-Host "  model access : $($s.llm.mode) - $(if ($s.llm.api_key.present) { 'ready' } else { 'NOT SIGNED IN' }): $($s.llm.api_key.detail)"
      Write-Host "  sandboxes    : $(if ($s.sandbox.available) { 'ready' } else { 'NOT READY' }) - $($s.sandbox.detail)"
      Write-Host "  app hosting  : $(if ($s.stoa.available) { 'ready' } else { 'NOT RUNNING' }) at $($s.stoa.base_url)"
    } else { Write-Host "Wardroom is not running. Start it with:  .\wardroom.ps1 start" }
  }
  'login' {
    # OAuth sign-in to the Claude API, done inside WSL so the credential lives next to the service that uses it.
    # The SDK there reads and renews it; Wardroom never sees or stores the token, and no API key is created.
    $repo = Get-RepoPath
    Write-Host "Signing in to the Claude API (OAuth) inside $Distro."
    Write-Host "Open the URL printed below in your browser and approve. It returns to localhost by itself; there is nothing to paste.`n"
    & wsl.exe -d $Distro -- bash "$repo/ops/ctl.sh" login
    if ($LASTEXITCODE -ne 0) { throw "The sign-in did not complete (exit $LASTEXITCODE). Run '.\wardroom.ps1 login' again." }
    if (Test-Up) {
      $s = Invoke-RestMethod -Method Post "$ProbeUrl/api/settings/credentials/recheck"
      Write-Host "`nWardroom is now using: $($s.llm.api_key.detail)"
    } else { Write-Host "`nSigned in. Start Wardroom with:  .\wardroom.ps1 start" }
  }
  'auth' {
    $repo = Get-RepoPath
    Invoke-Wsl @('--', 'bash', "$repo/ops/ctl.sh", 'auth')
    if (Test-Up) {
      $c = (Invoke-RestMethod "$ProbeUrl/api/settings").llm.api_key
      Write-Host "`nWardroom is using: $($c.source) - $($c.detail)"
    }
  }
  'autostart' {
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$PSCommandPath`" start -NoBrowser -Distro $Distro"
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Description 'Start the Wardroom multi-agent system at sign-in' -Force | Out-Null
    Write-Host "Wardroom will start when you sign in. Remove with:  .\wardroom.ps1 unautostart"
  }
  'unautostart' { Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false; Write-Host 'Autostart removed.' }
}
