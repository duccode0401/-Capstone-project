param(
    [ValidateSet("menu", "build", "flash", "flash-full", "flash-nvs", "provision", "monitor", "size", "test")]
    [string]$Action = "build",
    [ValidatePattern('^COM[1-9][0-9]*$')]
    [string]$Port = "COM3",
    [string]$NvsPath = "provisioning/device/nvs.bin"
)
$ErrorActionPreference = "Stop"
$idfProfile = "C:\Espressif\tools\Microsoft.v5.5.1.PowerShell_profile.ps1"
if (-not (Test-Path -LiteralPath $idfProfile)) { throw "ESP-IDF profile not found: $idfProfile" }
. $idfProfile

function Read-DevicePort {
    $ports = @([System.IO.Ports.SerialPort]::GetPortNames())
    $defaultPort = if ($ports.Count -eq 1) { $ports[0] } else { $Port }
    if ($ports.Count) { Write-Host ("Serial ports: " + ($ports -join ", ")) }
    $answer = Read-Host "ESP32 port [Enter = $defaultPort, B = back]"
    if ($answer -eq 'B') { return }
    if (-not $answer) { return $defaultPort }
    if ($answer -notmatch '^COM[1-9][0-9]*$') { throw "Invalid serial port: $answer" }
    return $answer.ToUpperInvariant()
}

function Invoke-SmartCharge([string]$Command, [string]$DevicePort, [string]$ImagePath) {
    switch ($Command) {
        "build" { & idf.py -B build-smartcharge build }
        "monitor" { & idf.py -B build-smartcharge -p $DevicePort monitor }
        "size" { & idf.py -B build-smartcharge size }
        "test" { & python -m unittest discover -s tests -v }
        "flash" { & python tools/initial_flash.py --port $DevicePort --quick }
        "flash-full" {
            $backup = "provisioning/flash-before-$DevicePort-$(Get-Date -Format yyyyMMdd-HHmmssfff).bin"
            & python tools/initial_flash.py --port $DevicePort --backup $backup
        }
        "flash-nvs" {
            if (-not (Test-Path -LiteralPath $ImagePath -PathType Leaf)) {
                throw "NVS image not found: $ImagePath. Generate it from device.json first."
            }
            Write-Host "This replaces NVS on $DevicePort using $ImagePath. Existing NVS will be saved first."
            if ((Read-Host "Type NVS to continue") -cne 'NVS') { return }
            $backup = "provisioning/nvs-before-$DevicePort-$(Get-Date -Format yyyyMMdd-HHmmssfff).bin"
            & python tools/initial_flash.py --port $DevicePort --nvs-only --nvs $ImagePath --backup $backup
        }
        "provision" {
            $config = 'provisioning/device.json'
            if (-not (Test-Path -LiteralPath $config -PathType Leaf)) {
                throw "Create $config from provision.example.json before generating NVS."
            }
            $output = Split-Path -Parent $ImagePath
            if ((Split-Path -Leaf $ImagePath) -ne 'nvs.bin' -or -not $output) {
                throw "The provision output path must end in /nvs.bin."
            }
            if (Test-Path -LiteralPath $output) {
                throw "Output folder already exists: $output. Use its nvs.bin, or choose a new output folder."
            }
            & python tools/provision.py --config $config --out $output
        }
    }
    if ($LASTEXITCODE -ne 0) { throw "SmartCharge command failed: $LASTEXITCODE" }
}

Push-Location -LiteralPath $PSScriptRoot
try {
    if ($Action -ne 'menu') {
        Invoke-SmartCharge $Action $Port $NvsPath
        return
    }

    $commands = @{
        '1' = 'build'
        '2' = 'flash'
        '3' = 'flash-full'
        '4' = 'provision'
        '5' = 'flash-nvs'
        '6' = 'monitor'
    }
    while ($true) {
        Write-Host ""
        Write-Host "SmartCharge firmware 2.1 - ESP-IDF 5.5.1"
        Write-Host "  1. Build firmware"
        Write-Host "  2. Quick flash firmware (keep NVS)"
        Write-Host "  3. Full firmware flash with backup (keep NVS)"
        Write-Host "  4. Generate NVS from device.json"
        Write-Host "  5. Flash NVS only (backup existing NVS)"
        Write-Host "  6. Monitor serial output"
        Write-Host "  7. Exit"
        $selection = Read-Host "Choose [1-7]"
        if ($selection -eq '7' -or $null -eq $selection) { break }
        if (-not $commands.ContainsKey($selection)) { continue }
        $command = $commands[$selection]
        try {
            $devicePort = $Port
            if ($command -in @('flash', 'flash-full', 'flash-nvs', 'monitor')) {
                $devicePort = Read-DevicePort
                if (-not $devicePort) { continue }
            }
            $imagePath = $NvsPath
            if ($command -in @('provision', 'flash-nvs')) {
                $answer = Read-Host "NVS image path [Enter = $NvsPath]"
                if ($answer) { $imagePath = $answer.Trim('"') }
            }
            Invoke-SmartCharge $command $devicePort $imagePath
        } catch {
            Write-Host $_.Exception.Message -ForegroundColor Red
            $null = Read-Host "Press Enter to return to the menu"
        }
    }
} finally { Pop-Location }
