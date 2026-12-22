<# Restart ONLY the Elvin Ace dev server listening on :8777 (never other python processes). #>
$c = Get-NetTCPConnection -LocalPort 8777 -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($c) {
  $p = Get-CimInstance Win32_Process -Filter "ProcessId=$($c.OwningProcess)"
  $parent = Get-CimInstance Win32_Process -Filter "ProcessId=$($p.ParentProcessId)" -ErrorAction SilentlyContinue
  Stop-Process -Id $c.OwningProcess -Force
  if ($parent -and $parent.CommandLine -match "manage.py run") { Stop-Process -Id $parent.ProcessId -Force -ErrorAction SilentlyContinue }
  "stopped server pid $($c.OwningProcess)"
} else { "server was not running" }
