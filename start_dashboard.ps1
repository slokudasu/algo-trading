# Starts the paper signal dashboard with the settings that keep signals live all day.
# Registered as a weekday 08:55 scheduled task; run interactively so sound alerts are audible.
$repo     = 'E:\TRADE\VS_ALGO_TRADING'
$python   = 'C:\Python313\python.exe'
$port     = 8899
$argument = 'upstox_dashboard.py', '--no-browser', '--port', $port

Set-Location -LiteralPath $repo

$logs = Join-Path $repo 'logs'
New-Item -ItemType Directory -Force -Path $logs | Out-Null
$log = Join-Path $logs ("dashboard-{0}.log" -f (Get-Date -Format 'yyyyMMdd'))

Add-Content -LiteralPath $log -Value "=== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') start | port $port ==="

# Log every line and echo it to the console, so a failed start is diagnosable later.
& $python -u @argument 2>&1 | ForEach-Object {
    $text = $_.ToString()
    Add-Content -LiteralPath $log -Value $text
    Write-Host $text
}

Add-Content -LiteralPath $log -Value "=== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') exit ==="
