$ErrorActionPreference = 'Stop'
$ollamaTouched = $false
$model = 'llama3.1:8b'
$envFile = Join-Path $PSScriptRoot '.env'
if (Test-Path -LiteralPath $envFile) {
    $configuredModel = Get-Content -LiteralPath $envFile | Where-Object { $_ -match '^\s*OLLAMA_MODEL\s*=' } | Select-Object -Last 1
    if ($configuredModel -match '^\s*OLLAMA_MODEL\s*=\s*["'']?([^"''#\s]+)') { $model = $Matches[1] }
}
$localAppData = [Environment]::GetFolderPath('LocalApplicationData')
$programFiles = [Environment]::GetFolderPath('ProgramFiles')
$ollamaExe = @(
    (Join-Path $localAppData 'Programs\Ollama\ollama.exe'),
    (Join-Path $localAppData 'Ollama\ollama.exe'),
    (Join-Path $programFiles 'Ollama\ollama.exe')
) | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1

function Disable-OllamaStartup {
    $startupFolders = @(
        [Environment]::GetFolderPath('Startup'),
        (Join-Path ([Environment]::GetFolderPath('Programs')) 'Startup')
    ) | Select-Object -Unique
    foreach ($folder in $startupFolders) {
        if (Test-Path -LiteralPath $folder) {
            Get-ChildItem -LiteralPath $folder -Filter '*ollama*' -ErrorAction SilentlyContinue |
                Remove-Item -Force -ErrorAction SilentlyContinue
        }
    }
    $runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
    if (Test-Path $runKey) {
        $runValues = Get-ItemProperty -Path $runKey
        foreach ($property in $runValues.PSObject.Properties) {
            if ($property.Name -match 'ollama' -or "$($property.Value)" -match 'ollama') {
                Remove-ItemProperty -Path $runKey -Name $property.Name -ErrorAction SilentlyContinue
            }
        }
    }
}

function Stop-OllamaProcesses {
    Get-Process -Name 'ollama', 'ollama app', 'ollama_llama_server' -ErrorAction SilentlyContinue |
        Stop-Process -Force -ErrorAction SilentlyContinue
}

try {
    if (-not $ollamaExe) {
        Write-Host 'Ollama no está instalado. Descargando el instalador oficial...'
        $installer = Join-Path $env:TEMP 'OllamaSetup.exe'
        Invoke-WebRequest -Uri 'https://ollama.com/download/OllamaSetup.exe' -OutFile $installer
        $signature = Get-AuthenticodeSignature -FilePath $installer
        if ($signature.Status -ne 'Valid') {
            throw 'No se pudo validar la firma digital del instalador oficial de Ollama.'
        }
        Write-Host 'Instalando Ollama para este usuario...'
        $ollamaTouched = $true
        $install = Start-Process -FilePath $installer -ArgumentList '/VERYSILENT', '/NORESTART', '/SUPPRESSMSGBOXES' -Wait -PassThru
        if ($install.ExitCode -ne 0) {
            throw "El instalador de Ollama terminó con el código $($install.ExitCode)."
        }
        Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue
        $ollamaExe = @(
            (Join-Path $localAppData 'Programs\Ollama\ollama.exe'),
            (Join-Path $localAppData 'Ollama\ollama.exe'),
            (Join-Path $programFiles 'Ollama\ollama.exe')
        ) | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
        if (-not $ollamaExe) { throw 'La instalación terminó, pero no se encontró ollama.exe.' }
    }

    # Ollama's Windows app registers a login startup item. Remove it so it only
    # runs during a JobFinder session.
    $ollamaTouched = $true
    Disable-OllamaStartup
    Stop-OllamaProcesses
    Write-Host "Preparando el modelo local $model (la primera descarga puede tardar y ocupa varios GB)..."

    $service = Start-Process -FilePath $ollamaExe -ArgumentList 'serve' -WindowStyle Hidden -PassThru
    try {
        $ready = $false
        for ($i = 0; $i -lt 90; $i++) {
            if ($service.HasExited) { throw 'El servicio local de Ollama se cerró durante la preparación.' }
            try {
                Invoke-RestMethod -Uri 'http://127.0.0.1:11434/api/tags' -TimeoutSec 2 | Out-Null
                $ready = $true
                break
            } catch { Start-Sleep -Seconds 2 }
        }
        if (-not $ready) { throw 'Ollama no respondió en http://127.0.0.1:11434.' }

        $installed = (& $ollamaExe list 2>&1 | Out-String)
        if ($LASTEXITCODE -ne 0) { throw "No se pudo consultar los modelos: $installed" }
        if ($installed -notmatch [regex]::Escape($model)) {
            & $ollamaExe pull $model
            if ($LASTEXITCODE -ne 0) { throw "No se pudo descargar el modelo $model." }
        } else {
            Write-Host "El modelo $model ya está instalado."
        }
    } finally {
        Stop-OllamaProcesses
        if (-not $service.HasExited) { Stop-Process -Id $service.Id -Force -ErrorAction SilentlyContinue }
    }
    Write-Host 'Ollama está listo. JobFinder lo iniciará solo mientras uses esta ventana.'
    exit 0
} catch {
    if ($ollamaTouched) { Stop-OllamaProcesses }
    Write-Host "No se pudo preparar la IA local: $($_.Exception.Message)" -ForegroundColor Yellow
    exit 1
}
