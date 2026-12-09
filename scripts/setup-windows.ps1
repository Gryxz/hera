# HERA Windows bootstrap: installs WSL2 + Ubuntu (after one yes), then runs setup-linux.sh inside it.
# NOTE: never run on Windows by the authors. Written from the docs and only checked by static tests.
# Switches: -CheckOnly (dry run, changes nothing), -NoInstall (never install WSL, print the command).
# Only external program called: wsl.exe. No downloads, no registry, no policy or security-setting changes.
param([switch]$CheckOnly, [switch]$NoInstall)
# Continue (not Stop): wsl.exe failures are read from $LASTEXITCODE; Stop would throw on stderr output in PS 5.1.
$ErrorActionPreference = 'Continue'
$Root = Split-Path -Parent $PSScriptRoot

# Step 1: Windows build check. WSL2 needs build 19041 or newer (Windows 10 version 2004, or Windows 11),
# as stated on Microsoft's WSL install page (learn.microsoft.com/windows/wsl/install).
$Build = [Environment]::OSVersion.Version.Build
if ($Build -lt 19041) {
  Write-Host "Windows build $Build is too old. WSL2 needs build 19041 or newer. Update Windows, then run this again."
  exit 1
}

# Step 2: is WSL there, and is the Ubuntu distro usable? (status call, then a no-op inside Ubuntu)
$Ready = $true
try { & wsl.exe --status | Out-Null; if ($LASTEXITCODE -ne 0) { $Ready = $false } } catch { $Ready = $false }
if ($Ready) { & wsl.exe -d Ubuntu --exec true 2>$null | Out-Null; if ($LASTEXITCODE -ne 0) { $Ready = $false } }

# Step 3: not ready -> show the exact command, ask once (default No), then install.
if (-not $Ready) {
  $Cmd = @('wsl.exe', '--install', '-d', 'Ubuntu')
  Write-Host "WSL2 with Ubuntu is not ready. This command would install it:"
  Write-Host "  $($Cmd -join ' ')"
  if ($CheckOnly -or $NoInstall) { Write-Host "Not installing (-CheckOnly / -NoInstall). Run the command yourself if you want it."; exit 0 }
  $Answer = Read-Host "Install this now? Windows will ask for admin permission. [y/N]"
  if ($Answer -notmatch '^(y|yes)$') { Write-Host "Nothing installed."; exit 0 }
  & $Cmd[0] $Cmd[1..($Cmd.Count - 1)]
  if ($LASTEXITCODE -ne 0) { Write-Host "wsl.exe --install failed (exit $LASTEXITCODE). Run it from an admin terminal and read its message."; exit 1 }
  # Step 4: Windows needs a restart before Ubuntu works.
  Write-Host "Next: restart Windows, open Ubuntu once to pick a username, then double-click Setup-Windows.cmd again."
  exit 0
}

# Step 5: refuse to run as root (no Ubuntu user yet), then copy HERA into the Linux home (~/hera, never /mnt/c).
# --exec skips the Linux shell, and the Windows path goes ONLY through --cd, so it is never parsed as shell code.
# The bash -c text is a fixed literal: no PowerShell variable is ever put inside it.
if (-not $CheckOnly) {
  $Uid = (& wsl.exe -d Ubuntu --exec id -u 2>$null | Out-String).Trim()
  if ($Uid -eq '0') { Write-Host "Ubuntu has no user yet. Open Ubuntu from the Start menu once and pick a username, then double-click again."; exit 1 }
  & wsl.exe -d Ubuntu --cd $Root --exec bash -c 'if [ -d ~/hera/.git ]; then exit 4; fi; if [ -d ~/hera ]; then exit 3; fi; cp -r . ~/hera'
  # Exit 4 = ~/hera is a git clone (update-from-bundle.sh works there); exit 3 = an unzipped copy (no git).
  if ($LASTEXITCODE -eq 4) { Write-Host "~/hera already exists in Ubuntu (a git clone), so it was NOT copied over. To update it, run scripts/update-from-bundle.sh inside it." }
  elseif ($LASTEXITCODE -eq 3) { Write-Host "~/hera already exists in Ubuntu, so it was NOT copied over. To use this newer copy instead, in Ubuntu run: mv ~/hera ~/hera.old   then run this again." }
  elseif ($LASTEXITCODE -ne 0) { Write-Host "Could not copy HERA into Ubuntu (exit $LASTEXITCODE)."; exit 1 }
} else {
  Write-Host "Check only: WSL2 + Ubuntu are ready. Would copy $Root to ~/hera (if absent)."
}

# Step 6: run the Linux setup inside Ubuntu (no shell), forwarding the switches.
# setup-linux.sh also builds HERA's native binaries inside Ubuntu when Rust (cargo) is installed there;
# HERA runs in WSL2, so this script builds no Windows .exe (docs/COMPATIBILITY.md, "Native binaries (Rust)").
$Fwd = @()
if ($CheckOnly) { $Fwd += '--check-only' }
if ($NoInstall) { $Fwd += '--no-install' }
if ($CheckOnly) {
  Write-Host "Check only: would run: wsl.exe -d Ubuntu --exec bash hera/scripts/setup-linux.sh $($Fwd -join ' ')"
} else {
  & wsl.exe -d Ubuntu --cd '~' --exec bash hera/scripts/setup-linux.sh @Fwd
  if ($LASTEXITCODE -ne 0) { Write-Host "setup-linux.sh failed (exit $LASTEXITCODE). Read the Fix: line above."; exit $LASTEXITCODE }
}

# Step 7: known gap, printed not solved.
Write-Host ""
Write-Host "Note: Ollama or LM Studio on the Windows side is NOT at 127.0.0.1 inside WSL2 unless mirrored networking is on."
Write-Host "Option 1: run the model server inside Ubuntu. Option 2: turn on mirrored mode by hand (Windows 11, see docs)."
