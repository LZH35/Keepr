[CmdletBinding()]
param(
  [Parameter(Mandatory = $true)]
  [string]$AppDir
)

$ErrorActionPreference = "Stop"
$root = [System.IO.Path]::GetFullPath($AppDir).TrimEnd('\')
$prefix = $root + '\'
$processes = @(Get-CimInstance Win32_Process | Where-Object {
  $_.ExecutablePath -and
  [System.IO.Path]::GetFullPath($_.ExecutablePath).StartsWith(
    $prefix,
    [System.StringComparison]::OrdinalIgnoreCase
  )
})
$processIds = @($processes | ForEach-Object { [int]$_.ProcessId })

if ($processIds.Count -eq 0) {
  exit 0
}

Write-Host "Closing $($processIds.Count) Keepr process(es)..."
foreach ($processId in $processIds) {
  Stop-Process -Id $processId -Force -ErrorAction SilentlyContinue
}

$deadline = [DateTime]::UtcNow.AddSeconds(15)
do {
  $remaining = @($processIds | Where-Object {
    Get-Process -Id $_ -ErrorAction SilentlyContinue
  })
  if ($remaining.Count -eq 0) {
    exit 0
  }
  Start-Sleep -Milliseconds 250
} while ([DateTime]::UtcNow -lt $deadline)

Write-Error "Keepr processes are still running: $($remaining -join ', ')"
exit 1
