<#
╔══════════════════════════════════════════════════════════════════════════╗
║  Сборка ISO SparkOS на Windows                                           ║
║                                                                          ║
║  Запуск: двойной клик по build-windows.bat (лежит рядом)                 ║
║  Диагностика: build-windows.bat -Diagnose                                ║
║                                                                          ║
║  Что делает:                                                             ║
║   1. проверяет WSL и дистрибутив Debian/Ubuntu                           ║
║   2. копирует проект ВНУТРЬ Linux-файловой системы (~/sparkos-build)      ║
║      — в /mnt/c/ live-build падает на правах noexec                      ║
║   3. ставит live-build                                                   ║
║   4. собирает образ                                                      ║
║   5. копирует готовый .iso обратно в корень проекта                      ║
║                                                                          ║
║  Требуется: Windows 10 (2004+) или 11, ~15 ГБ свободно, интернет.         ║
╚══════════════════════════════════════════════════════════════════════════╝
#>

[CmdletBinding()]
param(
    [string]$Distro = "",          # Debian, Ubuntu, Ubuntu-24.04 … (авто-определение)
    [switch]$InstallWsl,           # попытаться установить WSL/Debian автоматически
    [switch]$NoApt,                # не ставить live-build (если уже есть)
    [string]$KeepBuild = "",       # где собирать внутри WSL (по умолчанию /root/sparkos-build)
    [switch]$Diagnose,             # только показать состояние WSL и выйти
    [switch]$NetFix               # найти и починить .wslconfig, выйти
)

# ВАЖНО: в PowerShell 5.1 любой вывод wsl.exe в stderr превращается в
# исключение NativeCommandError и убивает скрипт, даже если это просто
# предупреждение. Поэтому здесь "Continue": за ошибки отвечают коды возврата,
# которые мы проверяем сами.
$ErrorActionPreference = "Continue"

# Функция ниже кладёт $ErrorActionPreference в область видимости функции —
# иначе глобальное "Continue" не действует внутри неё.
Set-StrictMode -Off

# ── вывод ────────────────────────────────────────────────────────────────
function Say($t)  { Write-Host "▸ $t" -ForegroundColor Cyan }
function Ok($t)   { Write-Host "  ✓ $t" -ForegroundColor Green }
function Warn($t) { Write-Host "  ! $t" -ForegroundColor Yellow }
function Die($t, $hint) {
    Write-Host ""
    Write-Host "  ✗ $t" -ForegroundColor Red
    if ($hint) { Write-Host ""; Write-Host $hint -ForegroundColor Gray }
    Write-Host ""
    exit 1
}

# ── PATH: убираем папки на отключённых дисках ────────────────────────────
# Если в PATH есть каталог недоступного диска (например G:\Scripts\ при
# отсутствующем G:), wsl.exe пишет в stderr "Failed to translate 'G:\Scripts\'",
# а PowerShell 5.1 превращает это в NativeCommandError и обрывает скрипт.
# Проще убрать такие каталоги из PATH — на сборку они не влияют.
$script:DeadPaths = @()
# Системный каталог — для Windows это %SystemRoot%\System32 (в нём wsl.exe)
$sys32 = $null
if ($env:SystemRoot) {
    $sys32 = $env:SystemRoot.TrimEnd('\') + '\System32'
    # на Windows путь в PATH пишется с обратными слэшами
    $sys32 = $sys32.Replace('/', '\')
}
$origPath = $env:PATH
$aliveDirs = @()
# разделитель PATH платформенный: ';' на Windows, ':' на Linux/macOS
$sep = [System.IO.Path]::PathSeparator
foreach ($dir in ($origPath -split [regex]::Escape($sep))) {
    if (-not $dir) { continue }
    $clean = $dir.TrimEnd('\')
    # Windows сам подставляет текущий каталог вместо "." — такие не выбрасываем
    if ($clean -eq '.' -or $clean -eq '') { $aliveDirs += $dir; continue }
    # Test-Path для каталога: -PathType Container даёт предсказуемый результат
    if (Test-Path -LiteralPath $clean -PathType Container -ErrorAction SilentlyContinue) {
        $aliveDirs += $dir
    } else {
        $script:DeadPaths += $clean
    }
}
# System32 в PATH обязан остаться — иначе пропадёт сам wsl.exe
if ($sys32 -and ($aliveDirs -notcontains $sys32)) { $aliveDirs = @($sys32) + $aliveDirs }
if ($script:DeadPaths.Count -gt 0) {
    $env:PATH = ($aliveDirs -join $sep)
}

# ── кодировка ────────────────────────────────────────────────────────────
# wsl.exe отдаёт UTF-16, а PowerShell 5.1 по умолчанию читает OEM-кодовую
# страницу — отсюда «↔♦5♦ C♦A♦B♦0♦=…» вместо русского текста.
# WSL_UTF8 заставляет wsl.exe говорить UTF-8; OutputEncoding — читать UTF-8.
try {
    $env:WSL_UTF8 = "1"
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch { }

# ── поиск корня проекта ──────────────────────────────────────────────────
# Скрипт лежит в image\ и может запускаться откуда угодно — ищем вверх
# каталог, где рядом есть image/build.sh и sparkos/
function Find-KitRoot([string]$start) {
    $dir = $start
    for ($i = 0; $i -lt 5; $i++) {
        if ((Test-Path (Join-Path $dir "image/build.sh")) -and
            (Test-Path (Join-Path $dir "sparkos"))) { return $dir }
        $parent = Split-Path $dir -Parent
        if (-not $parent -or $parent -eq $dir) { break }
        $dir = $parent
    }
    return $null
}

# ── Windows-путь → путь внутри WSL ───────────────────────────────────────
function To-WslPath([string]$p) {
    # .Replace — литеральная замена: один "\" → "/"
    $p = $p.Replace('\', '/')
    if ($p -match '^([A-Za-z]):/(.*)$') { return '/mnt/' + $Matches[1].ToLower() + '/' + $Matches[2] }
    return $p
}

# ── вызов wsl.exe с чистым текстом ───────────────────────────────────────
function Invoke-Wsl([string[]]$Arguments) {
    # Через cmd.exe: в PowerShell 5.1 stderr от wsl.exe вызывает
    # NativeCommandError. Через cmd вывод приходит обычным текстом.
    $quoted = ($Arguments | ForEach-Object {
        if ($_ -match '[\s"]') { '"' + ($_ -replace '"','\"') + '"' } else { $_ }
    }) -join ' '
    $cmdLine = 'wsl.exe ' + $quoted + ' 2>&1'

    $out = ""
    $code = 1
    try {
        $out = (& cmd.exe /d /c $cmdLine | Out-String)
        $code = $LASTEXITCODE
    } catch {
        try {
            $ErrorActionPreference = "Continue"
            $out = (& wsl.exe @Arguments 2>&1 | Out-String)
            $code = $LASTEXITCODE
        } catch {
            $out = "$_"
            $code = 1
        }
    }
    $text = $out -replace "`0", ""           # остатки UTF-16 на старых WSL
    if ($null -eq $text) { $text = "" }
    return @{ Text = $text.Trim(); Code = $code }
}

# Справка вместо результата — типичный признак, что команда не поддерживается
function Test-HelpText([string]$t) {
    if (-not $t) { return $false }
    return [bool]($t -match '(?im)^\s*(usage|использование)\s*[::]' -or
                  $t -match '(?i)--no-distribution' -or
                  $t -match '(?i)--web-download')
}

# ── состояние WSL ────────────────────────────────────────────────────────
function Get-WslState {
    $s = @{
        ExeFound     = $false
        Modern       = $false      # умеет --version (WSL из Store / 2004+)
        Version      = ""
        Dists        = @()
        DistVersions = @{}
        StatusText   = ""
        RawListText  = ""
    }
    if (-not (Get-Command wsl.exe -ErrorAction SilentlyContinue)) { return $s }
    $s.ExeFound = $true

    $ver = Invoke-Wsl @("--version")
    if ($ver.Code -eq 0 -and -not (Test-HelpText $ver.Text)) {
        $s.Modern = $true
        if ($ver.Text -match '(?im)^\s*WSL\s*(?:version|версия)?\s*[:\uFF1A]\s*([0-9][^\s]*)') { $s.Version = $Matches[1] }
        elseif ($ver.Text -match '([0-9]+\.[0-9]+\.[0-9]+(?:\.[0-9]+)?)') { $s.Version = $Matches[1] }
    }

    $st = Invoke-Wsl @("--status")
    if (-not (Test-HelpText $st.Text)) { $s.StatusText = $st.Text }

    $ls = Invoke-Wsl @("-l", "-q")
    $s.RawListText = $ls.Text
    if ($ls.Code -eq 0 -and -not (Test-HelpText $ls.Text)) {
        $s.Dists = @(
            ($ls.Text -split "`r?`n") |
            ForEach-Object { $_.Trim() } |
            Where-Object {
                $_ -and
                $_ -notmatch '(?i)windows subsystem|no installed|не установлен' -and
                $_ -notmatch '(?i)distributions can be installed|распространяемые|установить из' -and
                # предупреждения самого wsl.exe о недоступных дисках — не имена
                $_ -notmatch '(?i)failed to translate' -and
                $_ -notmatch '(?i)^wsl:' -and
                $_ -notmatch '(?i)^\s*wsl\s'
            }
        )
    }

    $lv = Invoke-Wsl @("-l", "-v")
    if ($lv.Code -eq 0 -and -not (Test-HelpText $lv.Text)) {
        foreach ($line in ($lv.Text -split "`r?`n")) {
            if ($line -match '(?i)failed to translate|^wsl:') { continue }
            if ($line -match '^\s*\*?\s*(\S+)\s+\S+\s+([0-9])') { $s.DistVersions[$Matches[1]] = $Matches[2] }
        }
    }
    return $s
}

# ── .wslconfig: какой файл настоящий ────────────────────────────────────
# WSL читает ТОЛЬКО один файл: %USERPROFILE%\.wslconfig
# (для пользователя, от которого запущен wsl.exe).
# Всё остальное — случайные копии, скачанные или сохранённые где попало.
function Get-WslConfigPaths {
    $cands = @()
    if ($env:USERPROFILE) {
        $cands += ($env:USERPROFILE.TrimEnd('\') + '\.wslconfig')
    }
    # второй по важности: профиль пользователя Windows из переменных среды
    if ($env:HOMEDRIVE -and $env:HOMEPATH) {
        $cands += ($env:HOMEDRIVE + $env:HOMEPATH.TrimEnd('\') + '\.wslconfig')
    }
    return ($cands | Select-Object -Unique)
}

function Show-WslConfigReport {
    Write-Host ""
    Write-Host "  ─── .wslconfig ───" -ForegroundColor White
    $target = $(if ($env:USERPROFILE) { $env:USERPROFILE.TrimEnd('\') + '\.wslconfig' } else { $null })

    if (-not $target) {
        Write-Host "  Не удалось определить профиль пользователя (USERPROFILE пуст)." -ForegroundColor Yellow
        return
    }
    Write-Host "  НУЖНЫЙ файл (только его читает WSL):" -ForegroundColor Green
    Write-Host "      $target"

    if (Test-Path -LiteralPath $target) {
        Write-Host "  существует: да" -ForegroundColor Green
        $cfg = Get-Content -LiteralPath $target -Raw -ErrorAction SilentlyContinue
        $netline = ($cfg -split "`r?`n" | Where-Object { $_ -match '(?i)networkingMode' })
        if ($netline) {
            Write-Host "  строка сети: $($netline -join ' | ')" -ForegroundColor $(if ($netline -match '(?i)mirrored') { 'Yellow' } else { 'Gray' })
        } else {
            Write-Host "  строка сети: не задана (используется NAT по умолчанию)" -ForegroundColor Gray
        }
    } else {
        Write-Host "  существует: нет — DNS-проблема не в нём" -ForegroundColor Yellow
    }

    Write-Host ""
    Write-Host "  Другие .wslconfig на диске (WSL их НЕ читает):" -ForegroundColor DarkGray
    $found = 0
    foreach ($drive in (Get-PSDrive -PSProvider FileSystem -ErrorAction SilentlyContinue)) {
        try {
            Get-ChildItem -LiteralPath "$($drive.Root)" -Filter '.wslconfig' -Recurse -Force `
                -ErrorAction SilentlyContinue -Depth 3 |
                ForEach-Object {
                    $same = $false
                    try { $same = ((Resolve-Path -LiteralPath $_.FullName).Path -eq (Resolve-Path -LiteralPath $target).Path) } catch { }
                    if (-not $same) { Write-Host "      $($_.FullName)" -ForegroundColor DarkGray; $found++ }
                }
        } catch { }
        if ($found -ge 12) { break }
    }
    if ($found -eq 0) { Write-Host "      (других не найдено)" -ForegroundColor DarkGray }
    Write-Host ""
}

function Repair-WslConfig {
    $target = $(if ($env:USERPROFILE) { Join-Path $env:USERPROFILE '.wslconfig' } else { $null })
    if (-not $target) {
        Warn "USERPROFILE не определён — файл .wslconfig править некуда"
        return $false
    }
    Say "правлю $target"

    $cfg = ""
    if (Test-Path -LiteralPath $target) {
        $backup = $target + ".backup-" + (Get-Date -Format 'yyyyMMdd-HHmmss')
        Copy-Item -LiteralPath $target -Destination $backup -Force -ErrorAction SilentlyContinue
        Ok "резервная копия: $backup"
        $cfg = Get-Content -LiteralPath $target -Raw -ErrorAction SilentlyContinue
    }
    if (-not $cfg) { $cfg = "[wsl2]`r`n" }
    if ($cfg -notmatch '(?im)^\s*\[wsl2\]') { $cfg = "[wsl2]`r`n" + $cfg }

    # networkingMode: убрать старую строку, вписать nat сразу после [wsl2]
    $lines = ($cfg -split "`r?`n") | Where-Object { $_ -notmatch '(?i)^\s*networkingMode\s*=' }
    $out = New-Object System.Collections.ArrayList
    $inserted = $false
    foreach ($line in $lines) {
        [void]$out.Add($line)
        if (-not $inserted -and $line -match '(?i)^\s*\[wsl2\]\s*$') {
            [void]$out.Add("networkingMode=nat")
            $inserted = $true
        }
    }
    if (-not $inserted) { [void]$out.Add("networkingMode=nat") }

    $content = ($out -join "`r`n")
    try {
        Set-Content -LiteralPath $target -Value $content -Encoding UTF8 -Force -ErrorAction Stop
    } catch {
        Warn "не удалось записать $target : $($_.Exception.Message)"
        return $false
    }

    # проверяем, что записалось именно то, что нужно — иначе не рапортуем об успехе
    $check = Get-Content -LiteralPath $target -Raw
    if ($check -notmatch '(?i)networkingMode\s*=\s*nat') {
        Warn "файл не изменился — проверьте права на $target"
        return $false
    }
    Ok "networkingMode=nat записан в $target"

    Say "перезапускаю WSL, чтобы настройка применилась"
    Invoke-Wsl @("--shutdown") | Out-Null
    Start-Sleep -Seconds 3
    return $true
}

# ── отчёт диагностики ────────────────────────────────────────────────────
function Show-Diagnostics($st) {
    Write-Host ""
    Write-Host "  ─── состояние системы ───" -ForegroundColor White

    $onWin = ($env:OS -eq "Windows_NT")
    if ($onWin) {
        $os = [System.Environment]::OSVersion.Version
        Write-Host ("  Windows          : {0}.{1} (build {2})" -f $os.Major, $os.Minor, $os.Build)
    } else {
        Write-Host "  Windows          : нет (запуск вне Windows)"
    }

    $hv = "неизвестно"
    try {
        $cs = Get-CimInstance Win32_ComputerSystem -ErrorAction Stop
        if ($cs.HypervisorPresent) { $hv = "включена" } else { $hv = "ВЫКЛЮЧЕНА (нужна в BIOS/UEFI)" }
    } catch { }
    Write-Host "  Виртуализация    : $hv"

    if (-not $st.ExeFound) {
        Write-Host "  wsl.exe          : НЕ НАЙДЕН" -ForegroundColor Red
    } else {
        Write-Host "  wsl.exe          : найден"
        Write-Host ("  версия WSL       : {0}" -f $(if ($st.Version) { $st.Version } else { "старая (флаг --version не поддерживается)" }))
        Write-Host ("  умеет -d/--install: {0}" -f $(if ($st.Modern) { "да" } else { "НЕТ — нужна команда wsl --update" }))
    }

    $d = $(if ($st.Dists.Count) { $st.Dists -join ", " } else { "нет ни одного" })
    Write-Host "  дистрибутивы     : $d"

    if ($script:DeadPaths.Count -gt 0) {
        Write-Host "  PATH             : недоступные папки — $($script:DeadPaths -join ', ')" -ForegroundColor Yellow
    } else {
        Write-Host "  PATH             : в порядке"
    }

    if ($st.StatusText) {
        Write-Host "  ─── wsl --status ───" -ForegroundColor DarkGray
        ($st.StatusText -split "`r?`n") | ForEach-Object { if ($_.Trim()) { Write-Host "  $($_.Trim())" -ForegroundColor DarkGray } }
    }
    Write-Host ""
}

# ════════════════════════════════════════════════════════════════════════
#  ОСНОВНОЙ ПОТОК
# ════════════════════════════════════════════════════════════════════════

$KitDir = Find-KitRoot $PSScriptRoot
if (-not $KitDir) {
    Die "Не нашёл корень проекта рядом со скриптом: $PSScriptRoot" @"
  Нужны две папки на одном уровне: image\ и sparkos\.

  Если архив распакован частично — распакуйте заново целиком
  и запустите image\build-windows.bat оттуда.
"@
}
Say "проект: $KitDir"

# ── 1. Проверка Windows ──────────────────────────────────────────────────
$onWindows = ($env:OS -eq "Windows_NT")
if (-not $onWindows) {
    if (-not $env:SPARKOS_ALLOW_NONWINDOWS) {
        Die "Этот скрипт — для Windows. На Linux собирайте: sudo bash image/build.sh" `
            "Для отладки самого скрипта: `$env:SPARKOS_ALLOW_NONWINDOWS=1"
    }
    Warn "запуск вне Windows — режим отладки"
} else {
    $os = [System.Environment]::OSVersion.Version
    if ($os.Major -lt 10) { Die "Нужна Windows 10 или 11 (у вас $($os.Major).$($os.Minor))." }
    Ok "Windows $($os.Major).$($os.Build)"
}

if ($script:DeadPaths.Count -gt 0) {
    Warn "в PATH есть недоступные папки: $($script:DeadPaths -join ', ')"
    Write-Host "    Это они дают «wsl: Failed to translate». На время сборки убраны из PATH." -ForegroundColor DarkGray
}

# ── 2. Состояние WSL ─────────────────────────────────────────────────────
Say "проверяю WSL"
$wsl = Get-WslState

if ($Diagnose) {
    Show-Diagnostics $wsl
    Show-WslConfigReport
    exit 0
}

if ($NetFix) {
    Show-WslConfigReport
    if (Repair-WslConfig) {
        Write-Host ""
        Ok "готово. Теперь запустите:  build-windows.bat"
        Write-Host "    Если DNS всё ещё не работает — интернет, скорее всего, только" -ForegroundColor Gray
        Write-Host "    через VPN/прокси. Тогда соберите ISO в облаке: docs\СБОРКА-ISO.md" -ForegroundColor Gray
    }
    exit 0
}

if (-not $wsl.ExeFound) {
    if ($InstallWsl) {
        Say "ставлю WSL (потребуются права администратора и, возможно, перезагрузка)"
        Start-Process wsl.exe -ArgumentList "--install" -Verb RunAs -Wait
        Die "WSL установлен. Перезагрузите компьютер и запустите скрипт снова." $null
    }
    Die "wsl.exe не найден — WSL не установлен." @"
  PowerShell ОТ ИМЕНИ АДМИНИСТРАТОРА:

      wsl --install

  Затем перезагрузитесь и запустите build-windows.bat снова.

  ── Без установки чего-либо ──────────────────────────────────
  Соберите ISO в облаке (GitHub Actions), 30–50 минут:
      см. docs\СБОРКА-ISO.md, раздел «Облако»
  Или через Docker Desktop:  bash image\build-docker.sh
"@
}

# старая WSL: --version / -d не поддерживаются
if (-not $wsl.Modern -and $wsl.Dists.Count -eq 0) {
    Show-Diagnostics $wsl
    Die "Ваша версия WSL устарела: она не понимает 'wsl --install -d Debian'." @"
  Поэтому вместо установки вы видите справку.

  ── Вариант 1 (5 минут): обновить WSL ────────────────────────
  PowerShell ОТ ИМЕНИ АДМИНИСТРАТОРА:

      wsl --update
      wsl --set-default-version 2
      wsl --install -d Debian

  Если 'wsl --update' тоже не работает — включите компоненты вручную
  (тоже от администратора):

      dism.exe /online /enable-feature /featurename:Microsoft-Windows-Subsystem-Linux /all /norestart
      dism.exe /online /enable-feature /featurename:VirtualMachinePlatform /all /norestart

  Перезагрузитесь, затем:

      wsl --set-default-version 2

  Debian поставьте из Microsoft Store («Debian»), после установки
  запустите build-windows.bat снова.

  ── Вариант 2 (0 установок): собрать в облаке ────────────────
  GitHub Actions, бесплатно, Windows подойдёт любая:
      docs\СБОРКА-ISO.md → раздел «Облако»
  Через 30–50 минут готовый ISO лежит в Artifacts.

  ── Вариант 3: Docker Desktop ────────────────────────────────
      bash image\build-docker.sh
"@
}

# дистрибутива нет
if ($wsl.Dists.Count -eq 0) {
    Show-Diagnostics $wsl
    Die "WSL есть, но ни одного дистрибутива Linux не установлено." @"
  PowerShell ОТ ИМЕНИ АДМИНИСТРАТОРА:

      wsl --install -d Debian

  Перезагрузитесь, затем снова запустите build-windows.bat.

  Если снова печатается справка — сначала обновите WSL:
      wsl --update
"@
}

# выбираем дистрибутив
if (-not $Distro) {
    foreach ($c in @("Debian", "Debian-12", "Ubuntu", "Ubuntu-24.04", "Ubuntu-22.04")) {
        if ($wsl.Dists -contains $c) { $Distro = $c; break }
    }
    if (-not $Distro) {
        $any = $wsl.Dists | Where-Object { $_ -match "Debian|Ubuntu" } | Select-Object -First 1
        if ($any) { $Distro = $any }
    }
}
if (-not $Distro) {
    Die "Не нашёл Debian или Ubuntu. Установлены: $($wsl.Dists -join ', ')" @"
  Установите Debian (PowerShell от администратора):

      wsl --install -d Debian

  Затем перезагрузитесь и запустите build-windows.bat снова.
"@
}
Ok "дистрибутив WSL: $Distro (WSL $(if ($wsl.Version) { $wsl.Version } else { 'старая' }))"

# ── WSL 1 → WSL 2 ────────────────────────────────────────────────────────
# live-build монтирует loop-устройства и делает chroot — на WSL 1 это
# невозможно. Если версия дистрибутива не определилась, проверим практикой.
$distVersion = $wsl.DistVersions[$Distro]
if (-not $distVersion) {
    $probe = Invoke-Wsl @("-d", $Distro, "-u", "root", "--", "uname", "-r")
    if ($probe.Code -eq 0 -and $probe.Text -match "microsoft-standard") { $distVersion = "2" }
    elseif ($probe.Code -eq 0) { $distVersion = "1" }
}

if ($distVersion -eq "1") {
    Say "$Distro работает в WSL 1 — переключаю на WSL 2 (live-build иначе не сможет работать)"
    Write-Host "  (это может занять несколько минут, прервать: Ctrl+C)" -ForegroundColor DarkGray

    # сначала пробуем от текущего пользователя, потом от админа
    $conv = Invoke-Wsl @("--set-version", $Distro, "2")
    if ($conv.Code -ne 0) {
        Warn "без прав администратора не вышло — запрашиваю повышение"
        try {
            $psi = Start-Process wsl.exe -ArgumentList @("--set-version", $Distro, "2") -Verb RunAs -Wait -PassThru
            $conv = @{ Code = $psi.ExitCode; Text = "exit $($psi.ExitCode)" }
        } catch {
            # Уточняем причину по тексту ошибки: чаще всего это выключенная
            # виртуализация или незапущенный компонент Virtual Machine Platform
            $err = "$($conv.Text) $($_.Exception.Message)"
            if ($err -match '(?i)0x80370102|Virtual Machine Platform|виртуализац|virtualiz') {
                Die "WSL 2 не включается: виртуализация выключена." @"
  Текст ошибки указывает на одно из двух:

  1) В BIOS/UEFI выключена аппаратная виртуализация.
     Включите «Intel VT-x» / «AMD SVM» (Virtualization Technology,
     у AMD — SVM Mode), сохраните и перезагрузитесь.

  2) Не включён компонент Windows «Платформа виртуальной машины».
     PowerShell ОТ ИМЕНИ АДМИНИСТРАТОРА:

         dism.exe /online /enable-feature /featurename:VirtualMachinePlatform /all /norestart

     Перезагрузитесь, затем:

         wsl --set-default-version 2
         wsl --set-version $Distro 2

  Проверить, что виртуализация включена:
      build-windows.bat -Diagnose

  ── Обходной путь без всякой виртуализации ───────────────────
  GitHub Actions, бесплатно, 30–50 минут:
      docs\СБОРКА-ISO.md → раздел «Облако»
"@
            }
            Die "Не удалось переключить $Distro на WSL 2." @"
  PowerShell ОТ ИМЕНИ АДМИНИСТРАТОРА:

      wsl --set-version $Distro 2

  Если появится ошибка про виртуализацию — она выключена в BIOS/UEFI.
  Включите «Intel VT-x» / «AMD SVM» (Virtualization Technology) и повторите.

  Обходной путь без WSL вообще — соберите ISO в облаке:
      docs\СБОРКА-ISO.md, раздел «Облако»
"@
        }
    }

    # проверяем, что получилось
    $after = Invoke-Wsl @("-l", "-v")
    $nowV2 = $false
    foreach ($line in ($after.Text -split "`r?`n")) {
        if ($line -match "^\s*\*?\s*" + [regex]::Escape($Distro) + "\s+\S+\s+2\b") { $nowV2 = $true }
    }
    if (-not $nowV2) {
        Die "Дистрибутив $Distro всё ещё в WSL 1." @"
  Выполните вручную (PowerShell от администратора):

      wsl --set-version $Distro 2

  Если ошибка про виртуализацию — включите в BIOS/UEFI:
      Intel VT-x / AMD SVM (Virtualization Technology)

  Затем: wsl --set-default-version 2 и запустите скрипт снова.
"@
    }
    Ok "$Distro переключён на WSL 2"
}

# ── 3. Запуск скриптов внутри WSL ────────────────────────────────────────
# Пишем bash-скрипт в файл и скармливаем его bash — так PowerShell не
# перевирает кавычки и обратные слэши при передаче аргументов в wsl.exe.
$script:StepNo = 0
function Wsl([string]$body) {
    $script:StepNo++
    $sh = Join-Path $env:TEMP ("sparkos-step-{0}.sh" -f $script:StepNo)
    $text = $body -replace "`r`n", "`n"      # LF обязательны
    [System.IO.File]::WriteAllText($sh, $text, (New-Object System.Text.UTF8Encoding($false)))

    $shWsl = To-WslPath $sh

    # Вызываем wsl.exe через cmd с окном вывода: в PowerShell 5.1 любой байт
    # в stderr (например, "wsl: Failed to translate 'G:\Scripts\'") вызывает
    # NativeCommandError и обрывает скрипт. Через cmd этого не происходит.
    $argv = @("-d", $Distro, "-u", "root", "--", "/bin/bash", $shWsl)
    $quoted = ($argv | ForEach-Object { if ($_ -match '[\s"]') { '"' + ($_ -replace '"','\"') + '"' } else { $_ } }) -join ' '
    $cmdLine = 'wsl.exe ' + $quoted + ' 2>&1'

    $out = ""
    $code = 1
    try {
        $out = & cmd.exe /d /c $cmdLine | Out-String
        $code = $LASTEXITCODE
    } catch {
        # запасной путь: прямой вызов, ошибки stderr не считаем фатальными
        try {
            $ErrorActionPreference = "Continue"
            $out = (& wsl.exe @argv 2>&1 | Out-String)
            $code = $LASTEXITCODE
        } catch {
            $out = "$_"
            $code = 1
        }
    }
    Remove-Item $sh -Force -ErrorAction SilentlyContinue
    return @{ Out = $out; Code = $code }
}

# ── 4. Проверка окружения внутри WSL ─────────────────────────────────────
Say "проверяю Linux-окружение"
$r = Wsl @"
set -e
echo "READY"
id -u
df -BG --output=avail / | tail -1
"@
if ($r.Code -ne 0) {
    Die "Не удалось запустить bash в WSL ($Distro, код $($r.Code))." $r.Out
}
$availGb = 0
if ($r.Out -match "(?m)^\s*(\d+)G") { $availGb = [int]$Matches[1] }
if ($availGb -gt 0 -and $availGb -lt 16) {
    Warn "в WSL свободно $availGb ГБ, для сборки нужно ~15 ГБ — может не хватить"
}
Ok "окружение готово (свободно ${availGb} ГБ)"

$r = Wsl @"
command -v apt-get >/dev/null && echo HAVE_APT || echo NO_APT
"@
if ($r.Out -notmatch "HAVE_APT") {
    Die "В $Distro нет apt-get. Сборка поддерживается только на Debian/Ubuntu."
}

# ── 4.5. Сеть и DNS внутри WSL ───────────────────────────────────────────
# Самая частая причина «Temporary failure resolving 'deb.debian.org'»:
# в .wslconfig включён networkingMode=mirrored, а при нём DNS из Windows
# в Linux не переезжает. Лечится тремя способами — пробуем по порядку.
function Repair-WslNetwork {
    $probe = Wsl @"
timeout 8 getent hosts deb.debian.org >/dev/null 2>&1 && echo DNS_OK || echo DNS_FAIL
"@
    if ($probe.Out -match "DNS_OK") { return $true }

    Say "в WSL не работает DNS — чиню"

    # 1) прописываем резервные серверы DNS
    $r = Wsl @"
set -e
cp -n /etc/resolv.conf /etc/resolv.conf.bak 2>/dev/null || true
# снимаем флаг «только для чтения», если стоит
mount -o remount,rw /etc/resolv.conf 2>/dev/null || true
cat > /etc/resolv.conf <<'EOF'
nameserver 1.1.1.1
nameserver 8.8.8.8
nameserver 9.9.9.9
EOF
chattr -i /etc/resolv.conf 2>/dev/null || true
timeout 8 getent hosts deb.debian.org >/dev/null 2>&1 && echo FIXED || echo STILL_FAIL
"@
    if ($r.Out -match "FIXED") { return $true }

    # 2) переключаемся на NAT с автоматическим DNS
    $r = Wsl @"
cat > /etc/wsl.conf <<'EOF'
[network]
generateResolvConf = true
EOF
echo SET_WSL_CONF
"@
    # 3) mirrored → NAT через .wslconfig (файл Windows)
    # если в НАСТОЯЩЕМ .wslconfig стоит mirrored — правим его сами
    $mirrored = $false
    if ($env:USERPROFILE) {
        $wslenv = $env:USERPROFILE.TrimEnd('\') + '\.wslconfig'
        if (Test-Path -LiteralPath $wslenv) {
            $cfg = Get-Content -LiteralPath $wslenv -Raw -ErrorAction SilentlyContinue
            if ($cfg -match '(?i)networkingMode\s*=\s*mirrored') { $mirrored = $true }
        }
    }
    if ($mirrored) {
        if (-not $wslenv) { $wslenv = "%USERPROFILE%\.wslconfig" }
        Warn "в $wslenv стоит networkingMode=mirrored — это и ломает DNS, переключаю на nat"
        Repair-WslConfig | Out-Null
        $probe3 = Wsl @"
timeout 10 getent hosts deb.debian.org >/dev/null 2>&1 && echo DNS_OK || echo DNS_FAIL
"@
        if ($probe3.Out -match "DNS_OK") { return $true }
    }

    # перезапуск WSL применяет новые настройки
    Invoke-Wsl @("--shutdown") | Out-Null
    Start-Sleep -Seconds 2

    $probe2 = Wsl @"
timeout 10 getent hosts deb.debian.org >/dev/null 2>&1 && echo DNS_OK || echo DNS_FAIL
"@
    if ($probe2.Out -match "DNS_OK") { return $true }

    return $false
}

$netOk = Repair-WslNetwork
Write-Host "    (проверка сети: $(if ($netOk) { 'DNS отвечает' } else { 'DNS не отвечает' }))" -ForegroundColor DarkGray
if (-not $netOk) {
    Die "Внутри WSL нет доступа к интернету: не работает DNS." @"
  Скрипт уже попробовал: прописать DNS 1.1.1.1 / 8.8.8.8 и переключить
  режим сети. Не помогло — значит дело в настройках Windows.

  ── Самое частое: mirrored networking ────────────────────────
  Откройте (или создайте) файл:

      %USERPROFILE%\.wslconfig

  Уберите строку networkingMode=mirrored (или замените её на
  networkingMode=nat), сохраните и в PowerShell выполните:

      wsl --shutdown

  Затем запустите build-windows.bat снова.

  ── Автоматически ───────────────────────────────────────────
      build-windows.bat -NetFix

  Найдёт НУЖНЫЙ .wslconfig (только %USERPROFILE%\.wslconfig читается
  системой), сделает резервную копию и впишет networkingMode=nat.

  ── Проверка руками ─────────────────────────────────────────
      wsl -d $Distro -u root -- ping -c1 1.1.1.1
      wsl -d $Distro -u root -- getent hosts deb.debian.org

  Если ping по IP работает, а по имени нет — это точно DNS.

  ── Интернет есть только через прокси/VPN? ──────────────────
  Тогда сборка в WSL не пройдёт. Соберите ISO в облаке:
      docs\СБОРКА-ISO.md → раздел «Облако»
  (GitHub Actions, никакого локального интернета не нужно)
"@
}
Ok "сеть и DNS в WSL работают"

# ── 5. Копируем проект ВНУТРЬ ext4 ───────────────────────────────────────
if (-not $KeepBuild) { $KeepBuild = "/root/sparkos-build" }

Say "упаковываю проект (это ~5 МБ, несколько секунд)"
$tmpTar = Join-Path $env:TEMP ("sparkos-kit-" + [guid]::NewGuid().ToString("N") + ".tar.gz")
try {
    Push-Location $KitDir
    $tarExe = if ($onWindows) { "tar.exe" } else { "tar" }
    & $tarExe -czf $tmpTar --exclude=.git --exclude=.venv --exclude=node_modules --exclude=release .
    $tarCode = $LASTEXITCODE
    Pop-Location
    if ($tarCode -ne 0 -or -not (Test-Path $tmpTar)) { Die "Не удалось создать архив проекта (tar)." }
} catch {
    Die "Ошибка упаковки: $_"
}
$tarMb = [math]::Round((Get-Item $tmpTar).Length / 1MB, 1)
Ok "архив проекта: $tarMb МБ"

$tarWsl = To-WslPath $tmpTar
Say "копирую внутрь Linux-файловой системы → $KeepBuild"
$r = Wsl @"
rm -rf '$KeepBuild' && mkdir -p '$KeepBuild' && tar -xzf '$tarWsl' -C '$KeepBuild' && ls '$KeepBuild' | head -5
"@
if ($r.Code -ne 0) { Die "Не удалось распаковать проект в WSL." $r.Out }
Ok "проект распакован"

# ── 6. live-build ────────────────────────────────────────────────────────
if (-not $NoApt) {
    Say "проверяю live-build (первый раз качает ~50 МБ)"
    $r = Wsl @"
command -v lb >/dev/null && echo HAS_LB || echo NO_LB
"@
    if ($r.Out -match "NO_LB") {
        Say "устанавливаю live-build — это может занять пару минут"
        # ВАЖНО: live-build из Ubuntu (3.0~a57, 2013 г.) имеет умолчания
        # precise/archive.ubuntu.com — debootstrap уходит за Ubuntu 12.04
        # и сборка падает. Ставим пакет из Debian bookworm.
        $r = Wsl @"
set -e
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq debootstrap rsync curl debian-archive-keyring >/dev/null 2>&1 || true
# на Ubuntu-хосте пакета debian-archive-keyring может не быть — добираем вручную
if [ ! -s /usr/share/keyrings/debian-archive-keyring.gpg ]; then
    cd /tmp
    curl -sSLO https://deb.debian.org/debian/pool/main/d/debian-archive-keyring/debian-archive-keyring_2023.3+deb12u2_all.deb
    dpkg -i debian-archive-keyring_*.deb >/dev/null 2>&1 || true
fi
cd /tmp
curl -sSLO https://deb.debian.org/debian/pool/main/l/live-build/live-build_20230502_all.deb
dpkg -i live-build_20230502_all.deb >/dev/null 2>&1 || apt-get -f install -y >/dev/null 2>&1
command -v lb || echo STILL_MISSING
"@
        if ($r.Code -ne 0 -or $r.Out -notmatch "/lb") {
            Die "Не удалось установить live-build." $r.Out
        }
    }

    # Ubuntu-вариант live-build опасен: у него дефолт precise
    $verCheck = Wsl @"
grep -qs 'LB_DISTRIBUTION="\${LB_DISTRIBUTION:-precise}"' /usr/share/live/build/functions/defaults.sh && echo UBUNTU_LB || echo OK_LB
"@
    if ($verCheck.Out -match "UBUNTU_LB") {
        Warn "стоит Ubuntu-вариант live-build (умолчание precise) — заменяю на Debian"
        $r = Wsl @"
set -e
export DEBIAN_FRONTEND=noninteractive
cd /tmp
curl -sSLO https://deb.debian.org/debian/pool/main/l/live-build/live-build_20230502_all.deb
dpkg -i live-build_20230502_all.deb >/dev/null 2>&1 || apt-get -f install -y >/dev/null 2>&1
grep -qs 'LB_DISTRIBUTION="\${LB_DISTRIBUTION:-precise}"' /usr/share/live/build/functions/defaults.sh && echo STILL_UBUNTU || echo FIXED
"@
        if ($r.Out -match "STILL_UBUNTU") {
            Die "Не удалось заменить live-build на Debian-вариант." $r.Out
        }
        Ok "live-build заменён на Debian-вариант"
    }
    Ok "live-build на месте"
}

# ── 7. Сборка ────────────────────────────────────────────────────────────
Say "начинаю сборку образа (20–60 минут, прогресс ниже)"
Write-Host ""
# pipefail обязателен: без него код возврата съедает tail и ошибка сборки
# выглядит как «ISO не появился»
$build = Wsl @"
set -o pipefail
cd '$KeepBuild' && bash image/build.sh 2>&1 | tail -n 40
"@
# "Failed to translate" — безобидное предупреждение WSL про недоступный
# диск в PATH; на результат не влияет, показывать его незачем
$cleanOut = ($build.Out -split "`r?`n" | Where-Object {
    $_ -notmatch "Failed to translate" -and $_ -notmatch "^\s*wsl:\s*$"
}) -join "`n"
Write-Host $cleanOut
if ($build.Code -ne 0) {
    Die "Сборка завершилась с ошибкой (код $($build.Code))." @"
  Полный лог внутри WSL:

      wsl -d $Distro -u root cat /tmp/sparkos-build.log

  Частые причины:
    · нет интернета в WSL        → wsl -d $Distro -u root -- ping -c1 deb.debian.org
    · кончилось место (~15 ГБ)   → wsl -d $Distro -u root -- df -h /
    · не установился live-build  → запустите скрипт ещё раз
    · ошибки loop-устройств      → bash image\build-docker.sh
"@
}

# ── 8. Забираем ISO обратно в Windows ────────────────────────────────────
Say "ищу готовый образ"
$r = Wsl @"
ls -1 '$KeepBuild'/image/*.iso 2>/dev/null | head -1
"@
$isoWsl = ($r.Out -split "`n" | Where-Object { $_ -match "\.iso\s*$" } | Select-Object -First 1)
if (-not $isoWsl) { Die "ISO внутри WSL не появился, хотя сборка не упала." }
$isoWsl = $isoWsl.Trim()

$isoName = Split-Path $isoWsl -Leaf
$destWin = Join-Path $KitDir $isoName
$destWsl = To-WslPath $destWin

Say "копирую $isoName → $KitDir"
$r = Wsl @"
cp -f '$isoWsl' '$destWsl' && ls -l '$destWsl'
"@
if ($r.Code -ne 0) { Die "Не удалось скопировать ISO в Windows." $r.Out }
if (-not (Test-Path $destWin)) { Die "Файл не появился: $destWin" }

$isoMb = [math]::Round((Get-Item $destWin).Length / 1MB, 0)
Remove-Item $tmpTar -Force -ErrorAction SilentlyContinue

# ── 9. Итог ──────────────────────────────────────────────────────────────
Write-Host ""
Ok "готово: $destWin  ($isoMb МБ)"
Write-Host ""
Write-Host "  Дальше — записать на флешку:" -ForegroundColor White
Write-Host "    · Rufus (Windows): выберите этот .iso → флешка → СТАРТ"
Write-Host "      https://rufus.ie"
Write-Host "    · WebUSB writer отключён и не включён в поставку; используйте проверенный native tool"
Write-Host ""
Write-Host "  Потом: вставить флешку → загрузиться с неё (F12/F8/F2 при включении)"
Write-Host "         → мастер: Далее → выбрать диск → Установить → Готово" -ForegroundColor Gray
Write-Host ""
