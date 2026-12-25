# Runs one command as a normal Windows user and shows what it printed.
#
# GitHub's Windows machine signs in as an administrator. The people who install CODEC are not, and their name may hold
# a space or an accent. So the end-to-end check makes a throwaway user ("Zoe Test", with an e and two dots), and every
# step of it runs as that user, in that user's own profile and without administrator rights.
#
#   ./as_user.ps1 -Command 'python.exe check.py' [-Folder C:\codec-e2e] [-Minutes 20]
#
# -Command is one cmd.exe command line. The exit code is the command's own; 124 when it did not end in time.
param(
    [Parameter(Mandatory)] [string] $Command,
    [string] $Folder = 'C:\codec-e2e',
    [int] $Minutes = 20
)
$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true') { throw 'This makes a Windows user: it runs on a GitHub test machine only.' }

$name = "Zo$([char]0xEB) Test"
$secret = Join-Path $env:RUNNER_TEMP 'codec-e2e-user.txt'
if (-not (Test-Path -LiteralPath $secret)) {
    # At most 14 characters: "net user" asks a question about longer ones.
    'aA1!' + [guid]::NewGuid().ToString('N').Substring(0, 10) | Set-Content -LiteralPath $secret -NoNewline
    net user $name (Get-Content -Raw -LiteralPath $secret) /add /expires:never | Out-Null
    if ($LASTEXITCODE) { throw "net user answered $LASTEXITCODE" }
}
New-Item -ItemType Directory -Force -Path $Folder | Out-Null
icacls $Folder /grant "${name}:(OI)(CI)F" | Out-Null
if ($LASTEXITCODE) { throw "icacls answered $LASTEXITCODE" }

$log = Join-Path $Folder "output-$([guid]::NewGuid().ToString('N')).txt"
# Not Start-Process: it hands over our own variables, and "~" would be the administrator's folder. With no variables
# given, Windows makes the ones of that user. Nothing waits for the services the command may leave running.
$start = [System.Diagnostics.ProcessStartInfo]::new("$env:SystemRoot\System32\cmd.exe",
    "/d /s /c `"($Command) > `"$log`" 2>&1`"")
$start.UserName = $name
$start.Domain = $env:COMPUTERNAME
$start.Password = ConvertTo-SecureString (Get-Content -Raw -LiteralPath $secret) -AsPlainText -Force
$start.LoadUserProfile = $true
$start.WorkingDirectory = $Folder
$start.UseShellExecute = $false
$start.CreateNoWindow = $true
$run = [System.Diagnostics.Process]::Start($start)
$ended = $run.WaitForExit($Minutes * 60000)
if (Test-Path -LiteralPath $log) { Get-Content -LiteralPath $log -Encoding utf8 | Write-Host }
if (-not $ended) {
    Write-Host "No end after $Minutes minutes: $Command"
    exit 124
}
exit $run.ExitCode
