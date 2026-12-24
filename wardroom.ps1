<#
.SYNOPSIS
  Windows control for Wardroom.

.DESCRIPTION
  Wardroom runs on Windows in one of two ways:

    wsl     inside a WSL2 distro: Docker Engine, gVisor and the sandbox firewall live in Linux, which is the
            strongest isolation; Windows only needs a browser.
    native  on Windows itself, with the Windows Python (ops\wardroomctl.py). Needs no WSL. Isolation is whatever
            the machine offers: containers with Docker Desktop or Podman, none without ('doctor' says which).

  -Mode auto (the default) uses wsl when the distro exists and Wardroom is installed in it, and native otherwise.
  The first install into WSL therefore names the mode:  .\wardroom.ps1 install -Mode wsl

.EXAMPLE
  .\wardroom.ps1 install     # native: Python environment in %LOCALAPPDATA%\Wardroom. With -Mode wsl: Docker Engine + gVisor + sandbox image + Python env inside WSL (needs root in WSL)
  .\wardroom.ps1 start       # start core + Stoa in the background and open the web app
  .\wardroom.ps1 start -Mock # same, with the scripted offline model (no API key needed; for kicking the tyres)
  .\wardroom.ps1 start -NoBrowser   # start without opening a browser tab
  .\wardroom.ps1 login       # sign in to the Claude API with OAuth (no API key); 'auth' shows who is signed in
  .\wardroom.ps1 status | stop | restart | logs | open | doctor
  .\wardroom.ps1 autostart   # start Wardroom automatically when you sign in to Windows (unautostart removes it)
#>
param(
  [Parameter(Position = 0)][ValidateSet('install', 'start', 'stop', 'restart', 'status', 'logs', 'open', 'demo', 'login', 'auth', 'doctor', 'recovery', 'autostart', 'unautostart')]
  [string]$Command = 'status',
  [Parameter(Position = 1)][ValidateSet('create', 'practise', 'restore')][string]$Action,   # with recovery
  [ValidateSet('me', 'others')][string]$For,                                                # with install
  [string]$Distro = 'Ubuntu-24.04',
  [ValidateSet('auto', 'wsl', 'native')][string]$Mode = 'auto',
  [switch]$Mock,
  [switch]$NoBrowser,
  [string]$WslExe = 'wsl.exe'           # the WSL launcher to use; only tests point this elsewhere
)
$ErrorActionPreference = 'Stop'
$CoreUrl = 'http://localhost:7700'
$ProbeUrl = 'http://127.0.0.1:7700'   # health checks go straight to IPv4: 'localhost' tries ::1 first and can eat the timeout
$TaskName = 'Wardroom'

function Invoke-Wsl { param([string[]]$WslArgs) & $WslExe -d $Distro @WslArgs }
function Get-RepoPath { (Invoke-Wsl @('--', 'wslpath', '-a', ($PSScriptRoot -replace '\\', '/'))).Trim() }
function Get-LinuxUser { (Invoke-Wsl @('--', 'id', '-un')).Trim() }
# The API needs this install's token, which lives inside the distro.
function Get-ApiHeaders {
  $token = (& $WslExe -d $Distro -- bash "$(Get-RepoPath)/ops/ctl.sh" api-token | Out-String).Trim()
  @{ Authorization = "Bearer $token" }
}
function Open-Wardroom {
  $url = $CoreUrl
  try { $url = "$CoreUrl/#login=" + (Invoke-RestMethod -Method Post -Headers (Get-ApiHeaders) "$ProbeUrl/api/login-code").code } catch { }
  Start-Process $url
}
function Test-Up {
  try { (Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 "$ProbeUrl/api/health").StatusCode -eq 200 } catch { $false }
}

function Test-WslInstall {
  # True when the distro exists and Wardroom's Python environment is in it (asked through ops/ctl.sh).
  # Anything unexpected counts as "no": the caller then uses native mode and says so.
  try {
    if (-not (Get-Command $WslExe -ErrorAction SilentlyContinue)) { return $false }
    # wsl.exe prints its own listings as UTF-16; dropping the NULs makes the names comparable in every PowerShell.
    $names = @(& $WslExe -l -q) | ForEach-Object { ("$_" -replace "`0", '').Trim() } | Where-Object { $_ }
    if ($LASTEXITCODE -ne 0 -or $names -notcontains $Distro) { return $false }
    $repo = Get-RepoPath
    if (-not $repo) { return $false }
    Invoke-Wsl @('--', 'bash', "$repo/ops/ctl.sh", 'installed') | Out-Null
    return ($LASTEXITCODE -eq 0)
  } catch { return $false }
}

function Find-Python {
  # The first Windows Python that is 3.11 or newer, as a command line (program, then arguments).
  # Nothing is returned when there is none.
  $ErrorActionPreference = 'Continue'    # a candidate that complains on stderr is skipped, not fatal
  # PATH and the py launcher first, then where installers and version managers keep Pythons that are not on PATH.
  # Each candidate is an array, so that paths with spaces stay whole.
  $candidates = New-Object System.Collections.ArrayList
  if ($env:WARDROOM_PYTHON) { [void]$candidates.Add(@($env:WARDROOM_PYTHON)) }
  foreach ($name in 'python', 'python3') { [void]$candidates.Add(@($name)) }
  [void]$candidates.Add(@('py', '-3'))
  foreach ($version in '3.13', '3.12', '3.14', '3.11') { [void]$candidates.Add(@('py', "-$version")) }
  $patterns = @()
  if ($env:LOCALAPPDATA) { $patterns += "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe" }
  if ($env:ProgramFiles) { $patterns += "$env:ProgramFiles\Python3*\python.exe" }
  $patterns += 'C:\Python3*\python.exe'
  if ($env:USERPROFILE) {
    $patterns += "$env:USERPROFILE\.pyenv\pyenv-win\versions\*\python.exe"
    $patterns += "$env:USERPROFILE\scoop\apps\python*\current\python.exe"
    foreach ($name in 'miniconda3', 'miniforge3', 'anaconda3') { $patterns += "$env:USERPROFILE\$name\python.exe" }
  }
  if ($env:ProgramData) { foreach ($name in 'miniconda3', 'anaconda3') { $patterns += "$env:ProgramData\$name\python.exe" } }
  if ($env:UV_PYTHON_INSTALL_DIR) { $patterns += "$env:UV_PYTHON_INSTALL_DIR\*\python.exe" }
  if ($env:APPDATA) { $patterns += "$env:APPDATA\uv\python\*\python.exe" }
  foreach ($pattern in $patterns) {
    foreach ($file in @(Get-Item -Path $pattern -ErrorAction SilentlyContinue)) { [void]$candidates.Add(@($file.FullName)) }
  }
  foreach ($candidate in $candidates) {
    $parts = @($candidate)
    $program = Get-Command $parts[0] -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $program) { continue }
    $rest = @($parts | Select-Object -Skip 1)
    try {
      & $program.Path @rest -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>$null | Out-Null
      if ($LASTEXITCODE -eq 0) { return @($program.Path) + $rest }
    } catch { }
  }
}

function Start-Wardroom {
  if (Test-Up) { Write-Host "Wardroom is already running at $CoreUrl"; return }
  $repo = Get-RepoPath
  $runArgs = @('-d', $Distro, '--', 'bash', "$repo/ops/run.sh")
  if ($Mock) { $runArgs += '--mock' }
  # The hidden wsl.exe process is what keeps the WSL VM (and therefore every agent) alive.
  Start-Process -FilePath $WslExe -ArgumentList $runArgs -WindowStyle Hidden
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

# ---- which mode ------------------------------------------------------------------------------------------------
$Resolved = $Mode
if ($Mode -eq 'auto') {
  if (Test-WslInstall) { $Resolved = 'wsl' } else { $Resolved = 'native' }
}
if ($Resolved -eq 'wsl') { Write-Host "Mode: wsl (Wardroom inside the WSL distro $Distro)" }
elseif ($Mode -eq 'auto') { Write-Host "Mode: native (Wardroom on Windows itself; no Wardroom install found in the WSL distro $Distro)" }
else { Write-Host 'Mode: native (Wardroom on Windows itself)' }

# ---- start at sign-in: the same scheduled task in either mode, pinned to the mode in use now ----------------------
if ($Command -eq 'autostart') {
  $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$PSCommandPath`" start -NoBrowser -Distro $Distro -Mode $Resolved"
  $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
  Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Description 'Start the Wardroom multi-agent system at sign-in' -Force | Out-Null
  Write-Host "Wardroom will start when you sign in. Remove with:  .\wardroom.ps1 unautostart"
  exit 0
}
if ($Command -eq 'unautostart') { Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false; Write-Host 'Autostart removed.'; exit 0 }

# ---- native mode -------------------------------------------------------------------------------------------------
if ($Resolved -eq 'native') {
  $ctlArgs = @($Command)
  if ($Command -eq 'start' -or $Command -eq 'restart') {
    if ($Mock) { $ctlArgs += '--mock' }
    if ($NoBrowser -or $Command -eq 'restart') { $ctlArgs += '--no-browser' }
  }
  if ($Command -eq 'logs') { $ctlArgs += '60' }
  if ($Command -eq 'install' -and $For) { $ctlArgs += @('--for', $For) }
  if ($Command -eq 'recovery') { $ctlArgs += $(if ($Action) { $Action } else { 'create' }) }
  $python = @(Find-Python)
  if ($python.Count -eq 0) {
    Write-Host 'Wardroom needs Python 3.11 or newer on Windows, and none was found (looked on PATH, through'
    Write-Host 'the py launcher, and where python.org, pyenv, Scoop, conda and uv put it).'
    Write-Host 'Install it from https://www.python.org/downloads/windows/ with "Add python.exe to PATH" ticked,'
    Write-Host 'open a new PowerShell window, and run this again.'
    exit 1
  }
  $rest = @($python | Select-Object -Skip 1)
  $previous = $env:WARDROOM_CLI
  $env:WARDROOM_CLI = '.\wardroom.ps1'   # so the launcher's messages name this script
  # Everything native is implemented in ops\wardroomctl.py, the same launcher macOS and Linux use.
  try { & $python[0] @rest (Join-Path $PSScriptRoot 'ops\wardroomctl.py') @ctlArgs; $code = $LASTEXITCODE }
  finally { $env:WARDROOM_CLI = $previous }
  exit $code
}

# ---- wsl mode ----------------------------------------------------------------------------------------------------
if ($Command -eq 'install' -and $For -eq 'others') { throw "Run this inside $($Distro): ./wardroom install --for others" }
if ($Command -eq 'demo') { throw "Run this inside $($Distro): ./wardroom demo" }
if ($Command -eq 'recovery') { throw "Run this inside $($Distro): ./wardroom recovery $Action" }
switch ($Command) {
  'install' {
    $repo = Get-RepoPath; $user = Get-LinuxUser
    Write-Host "Provisioning $Distro as root for user '$user' (Docker Engine, gVisor, networks, firewall, sandbox image, Python env)..."
    & $WslExe -d $Distro -u root -- bash "$repo/ops/provision.sh" $user
    if ($LASTEXITCODE -ne 0) { throw "Provisioning failed (exit $LASTEXITCODE)." }
    Write-Host "`nDone. Start it with:  .\wardroom.ps1 start"
  }
  'start'   { Start-Wardroom; if ((Test-Up) -and -not $NoBrowser) { Open-Wardroom } }
  'stop'    { Stop-Wardroom }
  'restart' { Stop-Wardroom; Start-Sleep 1; Start-Wardroom }
  'open'    { Open-Wardroom }
  'logs'    { $repo = Get-RepoPath; Invoke-Wsl @('--', 'bash', "$repo/ops/ctl.sh", 'logs', '60') }
  'doctor'  { $repo = Get-RepoPath; Invoke-Wsl @('--', 'bash', "$repo/ops/doctor.sh"); exit $LASTEXITCODE }
  'status'  {
    if (Test-Up) {
      $s = Invoke-RestMethod -Headers (Get-ApiHeaders) "$ProbeUrl/api/settings"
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
    & $WslExe -d $Distro -- bash "$repo/ops/ctl.sh" login
    if ($LASTEXITCODE -ne 0) { throw "The sign-in did not complete (exit $LASTEXITCODE). Run '.\wardroom.ps1 login' again." }
    if (Test-Up) {
      $s = Invoke-RestMethod -Method Post -Headers (Get-ApiHeaders) "$ProbeUrl/api/settings/credentials/recheck"
      Write-Host "`nWardroom is now using: $($s.llm.api_key.detail)"
    } else { Write-Host "`nSigned in. Start Wardroom with:  .\wardroom.ps1 start" }
  }
  'auth' {
    $repo = Get-RepoPath
    Invoke-Wsl @('--', 'bash', "$repo/ops/ctl.sh", 'auth')
    if (Test-Up) {
      $c = (Invoke-RestMethod -Headers (Get-ApiHeaders) "$ProbeUrl/api/settings").llm.api_key
      Write-Host "`nWardroom is using: $($c.source) - $($c.detail)"
    }
  }
}
