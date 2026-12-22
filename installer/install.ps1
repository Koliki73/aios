# ════════════════════════════════════════════════════════════════════
#  SparkOS — установка для Windows 10/11
#  Ярлык «SparkOS» в меню «Пуск», запуск в отдельном окне.
#  Запуск: правой кнопкой → «Выполнить с PowerShell»
#  (если ругается на политику: powershell -ExecutionPolicy Bypass -File install.ps1)
# ════════════════════════════════════════════════════════════════════
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$AppDir = Join-Path $env:LOCALAPPDATA "SparkOS"
$Venv   = Join-Path $AppDir "venv"

function Say($t)  { Write-Host "  > $t" -ForegroundColor Cyan }
function Ok($t)   { Write-Host "    OK  $t" -ForegroundColor Green }
function Warn($t) { Write-Host "    !   $t" -ForegroundColor Yellow }

Write-Host ""
Write-Host "  SparkOS - ИИ-операционная система (установка)" -ForegroundColor White
Write-Host "  чат - файлы - локальные модели - и ничего лишнего" -ForegroundColor DarkGray
Write-Host ""

# 1. Python
$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) { $py = Get-Command py -ErrorAction SilentlyContinue }
if (-not $py) {
  Write-Host "  Python не найден. Установите с https://python.org (галочка 'Add to PATH')" -ForegroundColor Red
  Start-Process "https://www.python.org/downloads/windows/"
  exit 1
}
Ok "Python: $(& $py.Source --version 2>&1)"

# 2. Код
Say "Копирую SparkOS в $AppDir"
if (Test-Path $AppDir) { Remove-Item $AppDir -Recurse -Force }
New-Item -ItemType Directory -Path $AppDir | Out-Null
Copy-Item "$Root\sparkos" $AppDir -Recurse
Copy-Item "$Root\web" (Join-Path $AppDir "web") -Recurse
Copy-Item "$Root\sparkos_launch.py" $AppDir
Ok "Код на месте"

# 3. Окружение
Say "Готовлю окружение Python (один раз)"
& $py.Source -m venv $Venv
$pip = Join-Path $Venv "Scripts\pip.exe"
& $pip install -q --upgrade pip
& $pip install -q fastapi uvicorn websockets python-multipart requests pywebview pypdf
if ($LASTEXITCODE -ne 0) { Write-Host "  Не удалось установить зависимости (нужен интернет)" -ForegroundColor Red; exit 1 }
Ok "Серверная часть установлена"

Say "Ставлю runtime локальной генерации изображений (модель и веса отдельно)"
& $pip install -q -r (Join-Path $Root "image\image-runtime-windows.txt")
if ($LASTEXITCODE -ne 0) { Write-Host "  Не удалось установить image runtime: torch/diffusers/safetensors/Pillow" -ForegroundColor Red; exit 1 }
Ok "Image runtime установлен"

Say "Ставлю ядро локальных моделей llama.cpp (готовое колесо, ~2 мин)"
& $pip install -q llama-cpp-python --extra-index-url https://abetlen.github.io/llama-cpp-python/whl/cpu
if ($LASTEXITCODE -ne 0) {
  Warn "llama.cpp не установлен - позже: pip install llama-cpp-python"
} else { Ok "Ядро llama.cpp установлено" }

# 4. Лаунчер
$bat = Join-Path $AppDir "SparkOS.bat"
@"
@echo off
start "" /b "$Venv\Scripts\pythonw.exe" "$AppDir\sparkos_launch.py"
"@ | Set-Content -Path $bat -Encoding ASCII

$shell = New-Object -ComObject WScript.Shell
$menus = @(
  (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"),
  ([Environment]::GetFolderPath("Desktop"))
)
foreach ($m in $menus) {
  $lnk = $shell.CreateShortcut((Join-Path $m "SparkOS.lnk"))
  $lnk.TargetPath = $bat
  $lnk.WorkingDirectory = $AppDir
  $lnk.IconLocation = Join-Path $AppDir "web\sparkos.ico"
  $lnk.Description = "SparkOS - чат с локальным ИИ"
  $lnk.Save()
}
Ok "Ярлык добавлен в меню Пуск и на рабочий стол"

Write-Host ""
Write-Host "  Готово. Запуск: ярлык SparkOS" -ForegroundColor Green
Write-Host "  Первый шаг: в окне откройте 'Модели' и скачайте рекомендованную." -ForegroundColor DarkGray
Write-Host ""
