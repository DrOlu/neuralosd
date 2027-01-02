$ErrorActionPreference = 'Stop'

$packageName = 'neuralosd'
$toolsDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$url = 'https://github.com/DrOlu/neuralosd/releases/download/v3.12.1/neuralosd-windows-x64.exe'
$checksum = 'f78e6b460e077f64b42141a9745e5eb7c20047ed82f2b0e169fe0d8e0ee8ea4c'
$exePath = Join-Path $toolsDir 'neuralosd-windows-x64.exe'

Get-ChocolateyWebFile -PackageName $packageName -FileFullPath $exePath -Url $url -Checksum $checksum -ChecksumType 'sha256'
Install-BinFile -Name 'neuralosd' -Path $exePath

Write-Host 'neuralOSd installed. Run "neuralosd --version" to verify.'
Write-Host 'Docs: https://drolu.github.io/neuralosd/'
