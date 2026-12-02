$ErrorActionPreference = 'Stop'
$ProgressPreference = 'Continue'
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

function Download-InstallerWithProgress([string]$Uri, [string]$Path) {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $request = [Net.HttpWebRequest]::Create($Uri)
    $request.UserAgent = 'JobFinder-PY setup'
    $response = $request.GetResponse()
    $inputStream = $response.GetResponseStream()
    $outputStream = [IO.File]::Create($Path)
    $buffer = New-Object byte[] 65536
    $downloaded = [int64]0
    $total = $response.ContentLength
    $lastUpdate = [DateTime]::MinValue
    try {
        while (($count = $inputStream.Read($buffer, 0, $buffer.Length)) -gt 0) {
            $outputStream.Write($buffer, 0, $count)
            $downloaded += $count
            if (([DateTime]::UtcNow - $lastUpdate).TotalMilliseconds -ge 250) {
                $downloadedMb = [Math]::Round($downloaded / 1MB, 1)
                if ($total -gt 0) {
                    $totalMb = [Math]::Round($total / 1MB, 1)
                    $percent = [Math]::Min(100, [Math]::Floor(100 * $downloaded / $total))
                    Write-Progress -Activity 'Preparando IA local' -Status "Descargando Ollama: $downloadedMb de $totalMb MB ($percent%)" -PercentComplete ([Math]::Floor(25 * $percent / 100))
                } else {
                    Write-Progress -Activity 'Preparando IA local' -Status "Descargando Ollama: $downloadedMb MB" -PercentComplete 5
                }
                $lastUpdate = [DateTime]::UtcNow
            }
        }
    } finally {
        $outputStream.Dispose()
        $inputStream.Dispose()
        $response.Dispose()
    }
    Write-Progress -Activity 'Preparando IA local' -Status 'Descarga de Ollama completada' -PercentComplete 25
}

try {
    if (-not $ollamaExe) {
        Write-Host ''
        Write-Host 'PRIMER INICIO: descargando Ollama para habilitar la IA local.' -ForegroundColor Cyan
        Write-Host 'Este paso puede tardar unos minutos; despues tambien se descargara un modelo de varios GB.' -ForegroundColor Cyan
        Write-Host 'Manten abierta esta ventana mientras termina la preparacion.' -ForegroundColor Cyan
        $installer = Join-Path $env:TEMP 'OllamaSetup.exe'
        Download-InstallerWithProgress -Uri 'https://ollama.com/download/OllamaSetup.exe' -Path $installer
        $signature = Get-AuthenticodeSignature -FilePath $installer
        if ($signature.Status -ne 'Valid') {
            throw 'No se pudo validar la firma digital del instalador oficial de Ollama.'
        }
        Write-Progress -Activity 'Preparando IA local' -Status 'Instalando Ollama para este usuario...' -PercentComplete 30
        Write-Host 'Instalando Ollama para este usuario...'
        $ollamaTouched = $true
        # Ollama may launch its tray app while installing. -Wait can then wait
        # for that child app to close instead of only waiting for the installer.
        # This marker asks Ollama to start hidden during this first installation.
        $markerDir = Join-Path $localAppData 'Ollama'
        $markerFile = Join-Path $markerDir 'upgraded'
        if (-not (Test-Path -LiteralPath $markerDir)) {
            New-Item -ItemType Directory -Path $markerDir -Force | Out-Null
        }
        New-Item -ItemType File -Path $markerFile -Force | Out-Null
        try {
            $install = Start-Process -FilePath $installer -ArgumentList '/VERYSILENT', '/NORESTART', '/SUPPRESSMSGBOXES' -PassThru
            $install.WaitForExit()
        } finally {
            Remove-Item -LiteralPath $markerFile -Force -ErrorAction SilentlyContinue
        }
        if ($install.ExitCode -ne 0) {
            throw "El instalador de Ollama termino con el codigo $($install.ExitCode)."
        }
        Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue
        $ollamaExe = @(
            (Join-Path $localAppData 'Programs\Ollama\ollama.exe'),
            (Join-Path $localAppData 'Ollama\ollama.exe'),
            (Join-Path $programFiles 'Ollama\ollama.exe')
        ) | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
        if (-not $ollamaExe) { throw 'La instalacion termino, pero no se encontro ollama.exe.' }
    }

    # Ollama's Windows app registers a login startup item. Remove it so it only
    # runs during a JobFinder session.
    $ollamaTouched = $true
    Disable-OllamaStartup
    Stop-OllamaProcesses
    Write-Progress -Activity 'Preparando IA local' -Status 'Comprobando el modelo local...' -PercentComplete 35
    Write-Host "Comprobando el modelo local $model..."

    $service = Start-Process -FilePath $ollamaExe -ArgumentList 'serve' -WindowStyle Hidden -PassThru
    try {
        $ready = $false
        for ($i = 0; $i -lt 90; $i++) {
            if ($service.HasExited) { throw 'El servicio local de Ollama se cerro durante la preparacion.' }
            try {
                Invoke-RestMethod -Uri 'http://127.0.0.1:11434/api/tags' -TimeoutSec 2 | Out-Null
                $ready = $true
                break
            } catch { Start-Sleep -Seconds 2 }
        }
        if (-not $ready) { throw 'Ollama no respondio en http://127.0.0.1:11434.' }

        $installed = (& $ollamaExe list 2>&1 | Out-String)
        if ($LASTEXITCODE -ne 0) { throw "No se pudo consultar los modelos: $installed" }
        if ($installed -notmatch [regex]::Escape($model)) {
            Write-Progress -Activity 'Preparando IA local' -Status "Primera descarga: bajando $model; ocupa varios GB y puede tardar varios minutos..." -PercentComplete 40
            Write-Host "Primera descarga: bajando $model. Ocupa varios GB y puede tardar varios minutos segun la conexion."
            Write-Host 'Ollama mostrara el progreso de descarga del modelo a continuacion.'
            & $ollamaExe pull $model
            if ($LASTEXITCODE -ne 0) { throw "No se pudo descargar el modelo $model." }
        } else {
            Write-Host "El modelo $model ya esta instalado."
        }
    } finally {
        Stop-OllamaProcesses
        if (-not $service.HasExited) { Stop-Process -Id $service.Id -Force -ErrorAction SilentlyContinue }
    }
    Write-Progress -Activity 'Preparando IA local' -Status 'IA local lista' -PercentComplete 100 -Completed
    Write-Host 'Ollama esta listo. JobFinder lo iniciara solo mientras uses esta ventana.'
    exit 0
} catch {
    if ($ollamaTouched) { Stop-OllamaProcesses }
    Write-Progress -Activity 'Preparando IA local' -Completed
    Write-Host "No se pudo preparar la IA local: $($_.Exception.Message)" -ForegroundColor Yellow
    exit 1
}
