# Python's own "embeddable package" from python.org, checked against a fixed hash.
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$url = "https://www.python.org/ftp/python/3.13.9/python-3.13.9-embed-amd64.zip"
$sha = "91d828c2da3a029b41699e918674a0cb379c02cf20dab9c501306885f837402a"
$zip = Join-Path $PSScriptRoot "python.zip"
try {
    Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing
    if ((Get-FileHash $zip -Algorithm SHA256).Hash -ne $sha) { throw "the downloaded file is not the expected one" }
    Expand-Archive -Path $zip -DestinationPath (Join-Path $PSScriptRoot "runtime") -Force
} catch {
    Write-Host $_.Exception.Message
    exit 1
} finally {
    if (Test-Path $zip) { Remove-Item $zip }
}
