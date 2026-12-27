# Instala el plugin en GOG Galaxy. Cierra Galaxy antes de ejecutarlo.
$ErrorActionPreference = 'Stop'
if (Get-Process GalaxyClient -ErrorAction SilentlyContinue) { throw 'Cierra GOG Galaxy (tambien en la bandeja) y vuelve a ejecutarlo.' }
$plugins = Join-Path $env:LOCALAPPDATA 'GOG.com\Galaxy\plugins\installed'
$target = Join-Path $plugins 'origin_7f53219b-4e2b-4591-9f4f-dfc5f4ba9eb0'
if (-not (Test-Path -LiteralPath $plugins)) { throw "No se encuentra $plugins" }
if (Test-Path -LiteralPath $target) {
    # Fuera de "installed": Galaxy carga todas las carpetas que haya dentro.
    $backup = Join-Path ([Environment]::GetFolderPath('MyDocuments')) ('GOG-ea-plugin-backup-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
    Move-Item -LiteralPath $target -Destination $backup
    "Copia de seguridad: $backup"
}
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'src') -Destination $target -Recurse
'README.md', 'CHANGELOG.md', 'LICENSE' | ForEach-Object { Copy-Item -LiteralPath (Join-Path $PSScriptRoot $_) -Destination $target }
'Instalado: ' + (Get-Content -LiteralPath (Join-Path $target 'manifest.json') -Raw | ConvertFrom-Json).version