#requires -Version 5.1
param(
    [ValidateSet('Menu','Measure','Apply','Restore','ListApps','RemoveApps','Registry')][string]$Action = 'Menu',
    [ValidateRange(1,60)][int]$Samples = 12
)
$ErrorActionPreference = 'Stop'
$folder = Join-Path $env:LOCALAPPDATA 'PaintWatch-VM'
$backup = Join-Path $folder 'original-settings.json'
$personalize = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize'
New-Item -ItemType Directory -Force $folder | Out-Null

function Get-HostSample {
    if (!('PaintWatchVM.HostCounters' -as [type])) {
        Add-Type -Namespace PaintWatchVM -Name HostCounters -MemberDefinition @'
[System.Runtime.InteropServices.StructLayout(System.Runtime.InteropServices.LayoutKind.Sequential)]
public struct Memory {
    public uint Length, Load;
    public ulong Total, Available, TotalPage, AvailablePage, TotalVirtual, AvailableVirtual, Extended;
}
[System.Runtime.InteropServices.DllImport("kernel32.dll", SetLastError=true)]
public static extern bool GlobalMemoryStatusEx(ref Memory memory);
[System.Runtime.InteropServices.DllImport("kernel32.dll", SetLastError=true)]
public static extern bool GetSystemTimes(out ulong idle, out ulong kernel, out ulong user);
'@
    }
    [uint64]$idle = 0; [uint64]$kernel = 0; [uint64]$user = 0
    if (![PaintWatchVM.HostCounters]::GetSystemTimes([ref]$idle,[ref]$kernel,[ref]$user)) {
        throw "GetSystemTimes: $([Runtime.InteropServices.Marshal]::GetLastWin32Error())"
    }
    $mem = New-Object 'PaintWatchVM.HostCounters+Memory'
    $mem.Length = [Runtime.InteropServices.Marshal]::SizeOf($mem)
    if (![PaintWatchVM.HostCounters]::GlobalMemoryStatusEx([ref]$mem)) {
        throw "GlobalMemoryStatusEx: $([Runtime.InteropServices.Marshal]::GetLastWin32Error())"
    }
    [pscustomobject]@{Idle=$idle; Total=($kernel+$user); RAM=$mem.Total; Free=$mem.Available}
}

function Get-ProcessSample {
    $snapshot = @{}
    foreach ($proc in [Diagnostics.Process]::GetProcesses()) {
        try {
            if (!$proc.Id) { continue }
            $start = $proc.StartTime.ToUniversalTime()
            $snapshot["$($proc.Id)-$($start.Ticks)"] = [pscustomobject]@{
                Name=$proc.ProcessName; Start=$start; Cpu=$proc.TotalProcessorTime.TotalSeconds; RAM=$proc.WorkingSet64
            }
        } catch [ComponentModel.Win32Exception] {
            continue # Protected process.
        } catch [InvalidOperationException] {
            continue # Process ended during the snapshot.
        } finally { $proc.Dispose() }
    }
    return $snapshot
}

function Measure-VM {
    $cores = [Environment]::ProcessorCount
    $groups = @{}
    $previous = Get-ProcessSample
    $boundary = [DateTime]::UtcNow
    $timer = [Diagnostics.Stopwatch]::StartNew()
    $first = Get-HostSample
    $minFree = $first.Free
    Write-Host "Снимаем $Samples отсчётов с интервалом 5 секунд."
    for ($i = 0; $i -lt $Samples; $i++) {
        Start-Sleep -Seconds 5
        $current = Get-ProcessSample
        $nextBoundary = [DateTime]::UtcNow
        $hostSample = Get-HostSample
        $minFree = [Math]::Min($minFree,$hostSample.Free)
        foreach ($key in $current.Keys) {
            $proc = $current[$key]
            if (!$groups.ContainsKey($proc.Name)) { $groups[$proc.Name] = @{Cpu=0.0; Memory=0.0} }
            if ($previous.ContainsKey($key)) { $groups[$proc.Name].Cpu += $proc.Cpu - $previous[$key].Cpu }
            elseif ($proc.Start -ge $boundary) { $groups[$proc.Name].Cpu += $proc.Cpu }
            $groups[$proc.Name].Memory += $proc.RAM / 1MB
        }
        $previous = $current
        $boundary = $nextBoundary
    }
    $timer.Stop()
    $total = $hostSample.Total - $first.Total
    if ($total -le 0) { throw 'Windows не обновила счётчик времени CPU. Повторите замер.' }
    $cpu = 100 * (1 - ($hostSample.Idle - $first.Idle) / $total)
    $rows = foreach ($entry in $groups.GetEnumerator()) {
        [pscustomobject]@{Process=$entry.Key; CPU_pct=[Math]::Round(100*$entry.Value.Cpu/($timer.Elapsed.TotalSeconds*$cores),1); WorkingSet_MiB=[Math]::Round($entry.Value.Memory/$Samples)}
    }
    $report = [ordered]@{
        Time=(Get-Date -Format o); WindowsBuild=[Environment]::OSVersion.Version.Build; vCPU=$cores; Samples=$Samples
        CPU_pct=[Math]::Round($cpu,1); RAM_total_MiB=[Math]::Round($hostSample.RAM/1MB)
        RAM_available_min_MiB=[Math]::Round($minFree/1MB)
        Top_CPU=@($rows | Sort-Object CPU_pct -Descending | Select-Object -First 10)
        Top_RAM=@($rows | Sort-Object WorkingSet_MiB -Descending | Select-Object -First 10)
    }
    $path = Join-Path $folder ("measure-" + (Get-Date -Format 'yyyyMMdd-HHmmss-fff') + ".json")
    $report | ConvertTo-Json -Depth 4 | Set-Content -Encoding UTF8 $path
    Write-Host "CPU в среднем $($report.CPU_pct)%. Минимум доступной памяти $($report.RAM_available_min_MiB) МиБ."
    $report.Top_CPU | Format-Table -AutoSize | Out-Host
    Write-Host "В отчёте рабочие наборы процессов суммируются по имени и могут включать общие страницы памяти. Короткие процессы между отсчётами могут не попасть в таблицу."
    Write-Host "Полный отчёт: $path"
}

function Show-Registry {
    $version = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion'
    $build = [int]$version.CurrentBuildNumber
    $lines = @("Windows: сборка $build, $($version.EditionID), $($version.InstallationType)",
        'Автозагрузка Run. Запись может быть отключена в диспетчере задач. Показаны только имена.')
    foreach ($key in @('HKCU:\Software\Microsoft\Windows\CurrentVersion\Run',
                        'HKLM:\Software\Microsoft\Windows\CurrentVersion\Run',
                        'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run')) {
        if (Test-Path -LiteralPath $key) {
            foreach ($name in ((Get-Item -LiteralPath $key).GetValueNames() | Sort-Object)) {
                if ($name) { $lines += "$key  |  $name" }
            }
        }
    }
    $policies = @(
        @('HKLM:\SOFTWARE\Policies\Microsoft\Edge','StartupBoostEnabled'),
        @('HKLM:\SOFTWARE\Policies\Microsoft\Edge','BackgroundModeEnabled'),
        @('HKCU:\SOFTWARE\Policies\Microsoft\Edge','StartupBoostEnabled'),
        @('HKCU:\SOFTWARE\Policies\Microsoft\Edge','BackgroundModeEnabled')
    )
    if ($version.InstallationType -eq 'Client' -and $build -ge 22000) {
        $policies += ,@('HKLM:\SOFTWARE\Policies\Microsoft\Dsh','AllowNewsAndInterests')
    } elseif ($version.InstallationType -eq 'Client' -and $build -ge 19041) {
        $policies += ,@('HKLM:\SOFTWARE\Policies\Microsoft\Windows\Windows Feeds','EnableFeeds')
    }
    $lines += 'Значения локальных политик. Отсутствующая запись означает, что здесь политика не задана.'
    foreach ($pair in $policies) {
        $value = $null
        if (Test-Path -LiteralPath $pair[0]) { $value = (Get-Item -LiteralPath $pair[0]).GetValue($pair[1]) }
        if ($null -eq $value) { $value = 'не задана' }
        $lines += "$($pair[0])  |  $($pair[1]) = $value"
    }
    $path = Join-Path $folder ("registry-" + (Get-Date -Format 'yyyyMMdd-HHmmss-fff') + ".txt")
    $lines | Set-Content -Encoding UTF8 $path
    $lines | Out-Host
    Write-Host "Отчёт сохранён в $path"
}

function Edit-Effects([bool]$restore) {
    if (!( 'PaintWatchVM.Effects' -as [type])) {
        Add-Type -Namespace PaintWatchVM -Name Effects -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll",EntryPoint="SystemParametersInfoW",SetLastError=true)]
public static extern bool Get(uint action, uint param, out int enabled, uint flags);
[System.Runtime.InteropServices.DllImport("user32.dll",EntryPoint="SystemParametersInfoW",SetLastError=true)]
public static extern bool Set(uint action, uint param, System.IntPtr enabled, uint flags);
'@
    }
    $lockPath = Join-Path $folder 'settings.lock'
    $lock = [IO.File]::Open($lockPath, 'OpenOrCreate','ReadWrite','None')
    try {
        if ($restore -and !(Test-Path $backup)) { Write-Host 'Сохранённых настроек нет.'; return }
        if (!(Test-Path $backup)) {
            $before = 0
            if (![PaintWatchVM.Effects]::Get(0x1042,0,[ref]$before,0)) { throw 'Windows не вернула настройку анимации.' }
            $old = Get-ItemPropertyValue -Path $personalize -Name EnableTransparency -ErrorAction SilentlyContinue
            $tmp = "$backup.tmp"
            @{Animation=$before; Transparency=$old} | ConvertTo-Json | Set-Content -Path $tmp -Encoding UTF8
            [IO.File]::Move($tmp,$backup)
        }
        $saved = Get-Content $backup -Raw | ConvertFrom-Json
        $value = if ($restore) { [int]$saved.Animation } else { 0 }
        if (![PaintWatchVM.Effects]::Set(0x1043,0,[IntPtr]$value,3)) { throw 'Windows не применила настройку анимации.' }
        if ($restore -and $null -eq $saved.Transparency) {
            if ($null -ne (Get-ItemPropertyValue $personalize EnableTransparency -ErrorAction SilentlyContinue)) {
                Remove-ItemProperty $personalize EnableTransparency
            }
        } else {
            $value = if ($restore) { [int]$saved.Transparency } else { 0 }
            if (!(Test-Path $personalize)) { New-Item -Path $personalize -Force | Out-Null }
            New-ItemProperty $personalize EnableTransparency -Value $value -PropertyType DWord -Force | Out-Null
        }
        if ($restore) { Remove-Item $backup; Write-Host 'Исходные параметры восстановлены.' }
        else { Write-Host "Анимация элементов интерфейса и прозрачность выключены. Копия настроек в $backup" }
    } finally { $lock.Dispose() }
}

function Get-OptionalApps {
    $optionalNames = @(
        'Microsoft.BingNews','Microsoft.BingWeather','Microsoft.GamingApp',
        'Microsoft.XboxApp','Microsoft.XboxGameOverlay','Microsoft.XboxGamingOverlay',
        'Microsoft.XboxSpeechToTextOverlay','Microsoft.MicrosoftSolitaireCollection',
        'Microsoft.YourPhone','Microsoft.SkypeApp','MicrosoftTeams','MSTeams',
        'Microsoft.ZuneMusic','Microsoft.ZuneVideo','Microsoft.Todos',
        'Clipchamp.Clipchamp','Microsoft.WindowsFeedbackHub','Microsoft.MixedReality.Portal'
    )
    Get-AppxPackage | Where-Object {
        $optionalNames -contains $_.Name -and !$_.IsFramework -and !$_.NonRemovable -and !$_.IsResourcePackage
    } | Sort-Object Name
}

function Review-Apps([bool]$remove) {
    $apps = @(Get-OptionalApps)
    if (!$apps.Count) { Write-Host 'В этом профиле нет приложений из списка удаления.'; return }
    $apps | Select-Object Name,Version | Format-Table -AutoSize | Out-Host
    if (!$remove) { return }
    Write-Host 'Удаление затронет перечисленные приложения текущего пользователя и может стереть их локальные данные. Пункт 3 восстанавливает только визуальные настройки.'
    if ((Read-Host 'Для удаления введите УДАЛИТЬ') -cne 'УДАЛИТЬ') { Write-Host 'Отменено.'; return }
    $log = Join-Path $folder ("apps-" + (Get-Date -Format 'yyyyMMdd-HHmmss-fff') + ".txt")
    foreach ($app in $apps) {
        try {
            Remove-AppxPackage -Package $app.PackageFullName -ErrorAction Stop
            $line = "Удалено: $($app.PackageFullName)"
        } catch { $line = "Ошибка: $($app.Name): $($_.Exception.Message)" }
        $line | Out-File -FilePath $log -Encoding utf8 -Append
        Write-Host $line
    }
    Write-Host "Журнал: $log"
}

switch ($Action) {
    Registry { Show-Registry }
    ListApps { Review-Apps $false }
    RemoveApps { Review-Apps $true }
    Measure { Measure-VM }
    Apply { Edit-Effects $false }
    Restore { Edit-Effects $true }
    Menu {
        do {
            Write-Host "`n1. Измерить CPU и память (~1 минута)`n2. Отключить анимацию элементов интерфейса и прозрачность`n3. Восстановить эти настройки`n4. Открыть список автозагрузки Windows`n5. Показать необязательные приложения`n6. Удалить необязательные приложения из списка`n7. Открыть список остальных установленных программ`n8. Отчёт по реестру и автозагрузке (только чтение)`n0. Выход"
            $choice = Read-Host 'Номер'
            try {
                switch ($choice) {
                    '1' { Measure-VM }
                    '2' { Edit-Effects $false }
                    '3' { Edit-Effects $true }
                    '4' { Start-Process 'ms-settings:startupapps' }
                    '5' { Review-Apps $false }
                    '6' { Review-Apps $true }
                    '7' { Start-Process 'ms-settings:appsfeatures' }
                    '8' { Show-Registry }
                }
            } catch { Write-Host $_.Exception.Message -ForegroundColor Red }
        } while ($choice -ne '0')
    }
}
