function Resolve-PortConflict([int]$Port, [int[]]$OwnerIds) {
    $owners = @(foreach ($ownerId in ($OwnerIds | Sort-Object -Unique)) {
        Get-Process -Id $ownerId -ErrorAction Stop
    })
    if (-not $owners.Count) { throw "Port $Port is unavailable. Windows reported no listening process." }
    foreach ($owner in $owners) {
        Write-Host "Port $Port listener: $($owner.ProcessName) (PID $($owner.Id))"
    }
    if ($owners | Where-Object { $_.Id -le 4 -or $_.Id -eq $PID -or $_.ProcessName -in 'tailscaled','tailscale','svchost','services','lsass','wininit','csrss' }) {
        throw "Port $Port is shared with a system or Tailscale process. For an existing MQTT broker run .\run-tailscale.bat -WithoutMqtt. Otherwise change the conflicting listener address or port."
    }
    foreach ($owner in $owners) {
        $started = $owner.StartTime
        if (-not $started) { throw "Cannot verify PID $($owner.Id)." }
        $answer = Read-Host "Type STOP $($owner.Id) to terminate $($owner.ProcessName), or press Enter to cancel"
        if ($answer -cne "STOP $($owner.Id)") { throw "Startup cancelled." }
        $current = Get-Process -Id $owner.Id -ErrorAction Stop
        if ($current.StartTime -ne $started -or -not (Get-NetTCPConnection -State Listen -LocalPort $Port -OwningProcess $current.Id -ErrorAction SilentlyContinue)) {
            throw "Port ownership changed. Run the launcher again."
        }
        Stop-Process -InputObject $current -ErrorAction Stop
        if (-not $current.WaitForExit(5000)) { throw "PID $($current.Id) is still running." }
    }
}
