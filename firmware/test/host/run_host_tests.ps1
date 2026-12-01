param([string]$Compiler = 'g++')
$ErrorActionPreference = 'Stop'
$firmwareRoot = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$buildDirectory = Join-Path $firmwareRoot '.pio/host-tests'
New-Item -ItemType Directory -Force $buildDirectory | Out-Null
$testExecutable = Join-Path $buildDirectory 'calibration-tests.exe'
$compilerArgs = @('-std=c++11', '-Wall', '-Wextra', '-Werror', '-I', (Join-Path $PSScriptRoot 'mocks'), '-I', (Join-Path $firmwareRoot 'include'), (Join-Path $PSScriptRoot 'test_calibration.cpp'), '-o', $testExecutable)
if ([IO.Path]::GetFileNameWithoutExtension($Compiler) -eq 'zig') {
    $compilerArgs = @('c++') + $compilerArgs
    # All cache writes stay in the ignored PlatformIO build directory.
    $env:ZIG_GLOBAL_CACHE_DIR = Join-Path $buildDirectory 'zig-global-cache'
    $env:ZIG_LOCAL_CACHE_DIR = Join-Path $buildDirectory 'zig-local-cache'
}
& $Compiler @compilerArgs
if ($LASTEXITCODE -ne 0) { throw 'Host test compilation failed' }
& $testExecutable
if ($LASTEXITCODE -ne 0) { throw 'Host tests failed' }
$driverExecutable = Join-Path $buildDirectory 'hx711-driver-tests.exe'
$driverArgs = @('-std=c++11', '-Wall', '-Wextra', '-Werror', '-I', (Join-Path $PSScriptRoot 'driver_mocks'), '-I', (Join-Path $firmwareRoot 'include'), (Join-Path $PSScriptRoot 'test_hx711_driver.cpp'), '-o', $driverExecutable)
if ([IO.Path]::GetFileNameWithoutExtension($Compiler) -eq 'zig') { $driverArgs = @('c++') + $driverArgs }
& $Compiler @driverArgs
if ($LASTEXITCODE -ne 0) { throw 'HX711 driver test compilation failed' }
& $driverExecutable
if ($LASTEXITCODE -ne 0) { throw 'HX711 driver tests failed' }
