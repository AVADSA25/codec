# Installs CODEC on Windows 11 for the signed-in user, without administrator rights. The Windows twin of install.sh.
#
#     powershell -ExecutionPolicy Bypass -File .\install.ps1
#
# "Bypass" counts for this one start only and changes no setting. The same line repairs CODEC, updates it, and goes on
# after a run that was cut off.
#
#     -Yes       ask nothing and take the defaults
#     -NoStart   do not start CODEC now, and do not let it start at sign-in
#
# Exit codes: 0 CODEC is ready, 1 stopped with a message, 2 a failed update could not be taken back.
# For Windows PowerShell 5.1, which comes with Windows, so: ASCII only, nothing newer.
param([switch]$Yes, [switch]$NoStart)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'            # with its progress bar 5.1 downloads many times slower
$PSNativeCommandUseErrorActionPreference = $false   # PowerShell 7: exit codes are looked at here

if ($ExecutionContext.SessionState.LanguageMode -ne 'FullLanguage') {
    Write-Host 'Windows restricts scripts on this PC (Smart App Control or a rule of its administrator), so CODEC cannot be installed here.'
    exit 1
}
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

# CODEC's own Python, from github.com/astral-sh/python-build-standalone. Change names, sizes and hashes together.
$version = '3.12.16'
$release = 'https://github.com/astral-sh/python-build-standalone/releases/download/20261215/'
$builds = @{
    x64   = @{
        Name   = 'cpython-3.12.16+20261215-x86_64-pc-windows-msvc-install_only_stripped.tar.gz'
        Size   = 22404750
        Sha256 = '51ce1061f62891598a63d3adefd55d4e6381ac82f2d2dbc7fe352511789831da'
    }
    arm64 = @{
        Name   = 'cpython-3.12.16+20261215-aarch64-pc-windows-msvc-install_only_stripped.tar.gz'
        Size   = 21431264
        Sha256 = '64477f2573a4acc1c61310ea50e5d02320da04c0529a61e1f93bc52325b53fcc'
    }
}

$root = $PSScriptRoot
$codec = Join-Path $env:USERPROFILE '.codec'
$config = Join-Path $codec 'config.json'
$pyDir = Join-Path $codec 'python'
$pyOld = Join-Path $codec 'python.old'
$py = Join-Path $pyDir 'python.exe'
$sup = Join-Path $root 'codec_win_supervisor.py'
$work = Join-Path $env:USERPROFILE '.codec-setup'   # not TEMP: the new Python is moved, which works on one drive only

$canAsk = -not $Yes -and [Environment]::UserInteractive -and -not [Console]::IsInputRedirected
$result = 1
$plain = $false      # the error is one of the sentences below
$changing = $false   # past the checks: a stop has something to put right
$ran = $false        # CODEC ran before
$done = $false       # the new state works
$started = $false
$git = $null
$before = ''

function Fail([string]$text) {
    $script:plain = $true
    throw $text
}

# A virus scanner can hold new files open for a few seconds.
function Invoke-Retry([scriptblock]$step) {
    for ($try = 1; $try -lt 15; $try++) {
        try { & $step; return } catch { Start-Sleep -Seconds 1 }
    }
    & $step
}

# "Python 3.12.16", or "" when it is missing, broken or blocked.
function Get-PythonVersion([string]$folder) {
    $exe = Join-Path $folder 'python.exe'
    if (-not (Test-Path -LiteralPath $exe)) { return '' }
    try { return (& $exe --version | Out-String).Trim() } catch { return '' }
}

function Remove-Folder([string]$folder) {
    if (-not (Test-Path -LiteralPath $folder)) { return }
    # python.exe goes first: a folder that is half gone must not look like a Python that works.
    $exe = Join-Path $folder 'python.exe'
    if (Test-Path -LiteralPath $exe) { Invoke-Retry { Remove-Item -LiteralPath $exe -Force } }
    Invoke-Retry { Remove-Item -LiteralPath $folder -Recurse -Force }
}

function Move-Folder([string]$from, [string]$to) {
    Invoke-Retry { [IO.Directory]::Move($from, $to) }
}

try {
    # ---- Can CODEC be installed here? Nothing is changed before all of this is answered. ----

    $missing = @('requirements.txt', 'setup_codec.py', 'codec_win_supervisor.py' |
        Where-Object { -not (Test-Path -LiteralPath (Join-Path $root $_)) })
    if ($missing.Count -gt 0 -or $root -like '*\AppData\Local\Temp\*') {
        Fail 'CODEC is not unpacked yet: right-click the ZIP file, choose Extract All, and start install.ps1 from the new folder.'
    }
    $me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    if ($me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        Fail 'This window has administrator rights, and CODEC''s files would then not belong to you: open PowerShell the normal way and start this again.'
    }
    if ([Environment]::OSVersion.Version.Build -lt 22000) { Fail 'CODEC needs Windows 11.' }

    # On an Arm PC an emulated PowerShell may be told "AMD64". Nothing invents "ARM64", so one source that says it is trusted.
    $machine = @($env:PROCESSOR_ARCHITEW6432, $env:PROCESSOR_ARCHITECTURE,
        [Environment]::GetEnvironmentVariable('PROCESSOR_ARCHITECTURE', 'Machine'))
    try { $machine += [Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString() } catch { }
    if ($machine -contains 'ARM64') { $build = $builds.arm64 }
    elseif ($machine -contains 'AMD64') { $build = $builds.x64 }
    else { Fail 'CODEC needs a PC with a 64-bit Intel, AMD or Arm processor.' }

    foreach ($folder in $root, $env:USERPROFILE) {
        if ($folder.StartsWith('\\') -or (New-Object IO.DriveInfo ([IO.Path]::GetPathRoot($folder))).DriveType -eq 'Network') {
            Fail "$folder is on the network: CODEC's folder and your user folder must both be on this PC."
        }
    }
    # Whoever can change these files decides what runs as this user. Folders made in C:\ or on a second drive are open to
    # every account of the PC. Not counted: this user, Windows itself (S-1-5-18, S-1-5-80), administrators, app packages.
    $self = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $change = 0x500D0156   # write, append, attributes, delete, rights, owner, and the general forms of write and all
    $exposed = $true
    try {
        $exposed = @((Get-Acl -LiteralPath $root).GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]) | Where-Object {
            "$($_.AccessControlType)" -eq 'Allow' -and ([int]$_.FileSystemRights -band $change) -ne 0 -and
            $_.IdentityReference.Value -notmatch "^($self|S-1-5-18|S-1-5-32-544|S-1-3-[04]|S-1-5-80-.+|S-1-15-.+)$"
        }).Count -gt 0
    } catch { }
    if ($exposed) {
        Fail "Other accounts of this PC can change the files in $root, and CODEC runs from it: move the folder into your own one, for example $env:USERPROFILE\CODEC, and start install.ps1 there."
    }
    $drive = New-Object IO.DriveInfo ([IO.Path]::GetPathRoot($env:USERPROFILE))
    $first = -not (Test-Path -LiteralPath $py)
    if ($first -and $drive.AvailableFreeSpace -lt 3gb) {
        Fail "CODEC needs 3 GB and drive $($drive.Name) has less than that free: make room and start this again."
    }

    $guard = ''
    try { $guard = [string](Get-MpComputerStatus -ErrorAction Stop).SmartAppControlState } catch { }
    if ($guard -eq 'On') {
        Write-Host 'Smart App Control is on, so Windows may block programs CODEC needs: they carry no signature. CODEC does not change that setting.'
        if ($first -and $canAsk -and (Read-Host 'Go on all the same? (y/n)') -notmatch '^\s*y') { Fail 'Nothing was installed.' }
    }

    # ---- What is there from before, and is it running? ----

    $changing = $true
    $env:PYTHONUTF8 = '1'
    $env:PYTHONNOUSERSITE = '1'   # pip would count packages in the user's own Python folder as CODEC's
    $env:PYTHONPATH = $null
    $env:PYTHONHOME = $null
    $env:PIP_CONFIG_FILE = 'nul'  # pip also obeys C:\ProgramData\pip\pip.ini, a file any account of this PC can make
    $update = Test-Path -LiteralPath $config
    Remove-Folder $work
    if ((Get-PythonVersion $pyDir) -eq '' -and (Get-PythonVersion $pyOld) -ne '') {   # cut off while they changed places
        Remove-Folder $pyDir
        Move-Folder $pyOld $pyDir
    }
    if ((Get-PythonVersion $pyDir) -ne '') {
        $null = & $py $sup status
        $ran = $LASTEXITCODE -eq 0
        if ($ran) {
            Write-Host 'CODEC is stopped for this and starts again at the end.'
            & $py $sup quit
            if ($LASTEXITCODE -ne 0) { Fail 'CODEC did not stop: restart the PC and start this again.' }
        }
    }

    # ---- Python in CODEC's own folder ----

    if ((Get-PythonVersion $pyDir) -ne "Python $version") {
        Write-Host "Downloading Python $version for CODEC ($([math]::Round($build.Size / 1mb)) MB) ..."
        $null = [IO.Directory]::CreateDirectory($work)
        $archive = Join-Path $work 'python.tar.gz'
        try { Invoke-WebRequest -UseBasicParsing -Uri ($release + $build.Name.Replace('+', '%2B')) -OutFile $archive }
        catch { Fail "Python could not be downloaded ($($_.Exception.Message)): check the internet connection and start this again." }
        if ((Get-Item -LiteralPath $archive).Length -ne $build.Size -or
            (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $build.Sha256) {
            Fail 'The downloaded Python is not the file CODEC expects, so it was not opened: start this again, and if that repeats, something changes your downloads.'
        }

        # Windows' own tar by its full name: the one of Git reads "C:" as the name of a computer. Sysnative is what a
        # 32-bit PowerShell calls System32.
        $tar = "$env:SystemRoot\System32\tar.exe"
        if (-not [Environment]::Is64BitProcess) { $tar = "$env:SystemRoot\Sysnative\tar.exe" }
        Push-Location -LiteralPath $work
        try { & $tar -xzf python.tar.gz } finally { Pop-Location }
        if ($LASTEXITCODE -ne 0) { Fail 'Python could not be unpacked, the lines above say why: start this again.' }
        $new = Join-Path $work 'python'
        if ((Get-PythonVersion $new) -ne "Python $version") {
            Fail 'CODEC''s Python did not start, so CODEC cannot run here: Smart App Control, a virus scanner or a rule of this PC may have blocked it.'
        }

        # 0o700 makes Python write a list of rights for the user alone (from 3.12.4 on). Rights that exist stay as they are.
        & (Join-Path $new 'python.exe') -I -c 'import os, sys; os.path.isdir(sys.argv[1]) or os.makedirs(sys.argv[1], 0o700)' $codec
        if ($LASTEXITCODE -ne 0) { Fail "The folder $codec could not be made, the lines above say why." }
        try {
            # A python.old that works is the last good one: the Python beside it belongs to a run that did not finish.
            if ((Get-PythonVersion $pyDir) -ne '' -and (Get-PythonVersion $pyOld) -eq '') {
                Remove-Folder $pyOld
                Move-Folder $pyDir $pyOld
            } else {
                Remove-Folder $pyDir
            }
            Move-Folder $new $pyDir
        } catch {
            Fail 'Another program uses CODEC''s Python, for example Claude''s desktop app: close it and start this again.'
        }
    }
    foreach ($name in 'skills', 'skill_output', 'backups', 'logs') {
        $null = [IO.Directory]::CreateDirectory((Join-Path $codec $name))
    }

    # ---- An update: the newer files, and a copy of the data before they are used ----

    if ($update) {
        $copy = $true
        $label = 'folder without git'
        $found = Get-Command git.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found -and (Test-Path -LiteralPath (Join-Path $root '.git'))) {
            $git = $found.Path
            $before = & $git -C $root rev-parse HEAD
            if ($LASTEXITCODE -ne 0) { Fail 'git cannot read this folder, its lines above say why.' }
            & $git -C $root pull --ff-only
            if ($LASTEXITCODE -ne 0) { Fail 'The newer CODEC could not be fetched, the lines of git above say why.' }
            $copy = (& $git -C $root rev-parse HEAD) -ne $before
            $label = "git $before"
        } else {
            Write-Host 'This folder does not come from git, so its files are used as they are. A newer CODEC: unpack its ZIP file over this folder, then start this again.'
        }
        if ($copy) {
            & $py (Join-Path $root 'codec_preupdate.py') --src $codec --label $label
            if ($LASTEXITCODE -ne 0) { Fail 'No copy of your data could be made, so CODEC was not updated; the line above says why.' }
        }
    }

    # ---- The packages, and does CODEC work with them? ----

    Write-Host 'Installing the packages CODEC needs. The first time this takes a few minutes.'
    # -P: a file in the folder this was started from must not take the place of one of Python's own.
    & $py -P -m pip install '--only-binary=:all:' --no-warn-script-location --disable-pip-version-check -r (Join-Path $root 'requirements.txt')
    if ($LASTEXITCODE -ne 0) {
        Fail 'The packages could not be installed, the last lines above say why: check the internet connection, close programs that use CODEC, and start this again.'
    }
    # By itself and without docopt, which it needs only as a command and which has no ready-made package.
    & $py -P -m pip install '--only-binary=:all:' --no-deps --no-warn-script-location --disable-pip-version-check 'num2words==0.5.14'
    if ($LASTEXITCODE -ne 0) { Write-Host 'One package of the voice could not be installed. CODEC works without its voice: start this again later for it.' }
    & $py (Join-Path $root 'scripts\smoke.py')
    if ($LASTEXITCODE -ne 0) { Fail 'CODEC''s own check failed, the lines above say where.' }
    $done = $true
    try { Remove-Folder $pyOld } catch { Write-Host "The old Python can be deleted by hand: $pyOld" }

    # ---- The voice and the hearing: about 300 MB, once ----

    & $py (Join-Path $root 'codec_win_speech.py') fetch
    if ($LASTEXITCODE -ne 0) { Write-Host 'CODEC works, without its voice and its hearing for now. Start this again later for them.' }

    # ---- The first settings ----

    if (-not (Test-Path -LiteralPath $config)) {
        $setup = Join-Path $root 'setup_codec.py'
        if ($canAsk) { & $py $setup }
        if (-not (Test-Path -LiteralPath $config)) { & $py $setup --defaults }
        if (-not (Test-Path -LiteralPath $config)) { Fail 'CODEC''s settings could not be written, the lines above say why.' }
    }

    # ---- Start menu, start at sign-in, start now ----
    # Closing the page or the browser stops nothing, so stopping CODEC gets an entry of its own.

    $open = '"' + $sup + '" open'
    $pyw = Join-Path $pyDir 'pythonw.exe'
    $known = $false
    try {
        $entry = Join-Path ([Environment]::GetFolderPath('Programs')) 'CODEC.lnk'
        $known = Test-Path -LiteralPath $entry
        $icon = Join-Path $codec 'codec.ico'
        & $py -I -c 'import sys; from PIL import Image; Image.open(sys.argv[1]).save(sys.argv[2], sizes=[(256, 256), (48, 48), (32, 32), (16, 16)])' (Join-Path $root 'static\icons\icon-512.png') $icon
        if ($LASTEXITCODE -ne 0) { Write-Host 'The Start menu entry gets no picture. CODEC works without it.' }
        $link = (New-Object -ComObject WScript.Shell).CreateShortcut($entry)
        $link.TargetPath = $pyw
        $link.Arguments = $open
        $link.WorkingDirectory = $root
        if (Test-Path -LiteralPath $icon) { $link.IconLocation = "$icon,0" }
        $link.Save()
        $stop = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path ([Environment]::GetFolderPath('Programs')) 'Stop CODEC.lnk'))
        $stop.TargetPath = $pyw
        $stop.Arguments = '"' + $sup + '" quit'
        $stop.WorkingDirectory = $root
        if (Test-Path -LiteralPath $icon) { $stop.IconLocation = "$icon,0" }
        $stop.Save()
    } catch {
        Write-Host "CODEC has no entry in the Start menu ($($_.Exception.Message)). This opens it: & `"$pyw`" $open"
    }

    $atSignIn = $null -ne (Get-ItemProperty -LiteralPath 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -Name 'CODEC' -ErrorAction SilentlyContinue)
    if (-not $NoStart) {
        if ($atSignIn -or -not $known) {   # an entry without it: the user switched it off
            & $py $sup autostart on
            $atSignIn = $LASTEXITCODE -eq 0
        }
        Write-Host 'CODEC starts now. Its page opens in the browser in a moment.'
        & $py $sup start
        if ($LASTEXITCODE -ne 0) { Fail "CODEC is installed but did not start: look into $codec\logs\supervisor.log, then open CODEC from the Start menu." }
        $started = $true
        Start-Process -FilePath $pyw -ArgumentList $open
    }

    Write-Host ''
    Write-Host 'CODEC is installed. Open it from the Start menu or at http://127.0.0.1:8090'
    Write-Host "It runs from this folder, so keep it: $root"
    if ($atSignIn) {
        Write-Host "It is set to start when you sign in. This switches that off: & `"$py`" `"$sup`" autostart off"
    } else {
        Write-Host "It does not start by itself when you sign in. This switches that on: & `"$py`" `"$sup`" autostart on"
    }
    $result = 0
}
catch {
    Write-Host ''
    if ($plain) { Write-Host $_.Exception.Message }
    else { Write-Host "Something unexpected stopped install.ps1 at line $($_.InvocationInfo.ScriptLineNumber): $($_.Exception.Message)" }
}
finally {
    if ($changing -and -not $done) {
        if ($before) {
            try {
                if ((& $git -C $root rev-parse HEAD) -ne $before) {
                    & $git -C $root reset --keep $before
                    if ($LASTEXITCODE -eq 0) { Write-Host 'The files of CODEC are the ones from before the update again.' }
                    else {
                        $result = 2
                        Write-Host 'The update could not be taken back, because a file it changed has edits of yours.'
                        Write-Host "Save your edits, then run: git reset --keep $before"
                    }
                }
            } catch { $result = 2; Write-Host "The update could not be taken back. Run: git reset --keep $before" }
        }
        try {
            if ((Get-PythonVersion $pyOld) -ne '') {
                Remove-Folder $pyDir
                Move-Folder $pyOld $pyDir
            }
        } catch { Write-Host 'The Python from before is not back in its place yet: start install.ps1 again.' }
    }
    if ($changing) { try { Remove-Folder $work } catch { Write-Host "This folder can be deleted by hand: $work" } }
    if ($ran -and -not $started) {
        try {
            & $py $sup start
            if ($LASTEXITCODE -eq 0) { Write-Host 'CODEC runs again.' }
            else { Write-Host 'CODEC does not run: open it from the Start menu.' }
        } catch { Write-Host 'CODEC does not run: start install.ps1 again.' }
    }
}
if ($canAsk) { $null = Read-Host 'Press Enter to finish' }   # a window opened by a right-click closes at once
exit $result
