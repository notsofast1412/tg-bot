#requires -Version 5.1
param(
    [ValidateSet('Menu','Measure','Apply','Restore','ListApps','RemoveApps')][string]$Action = 'Menu',
    [ValidateRange(1,60)][int]$Samples = 12
)
$ErrorActionPreference = 'Stop'
$folder = Join-Path $env:LOCALAPPDATA 'PaintWatch-VM'
$backup = Join-Path $folder 'original-settings.json'
$personalize = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize'
New-Item -ItemType Directory -Force $folder | Out-Null

function Measure-VM {
    $cores = (Get-CimInstance Win32_ComputerSystem).NumberOfLogicalProcessors
    $os = Get-CimInstance Win32_OperatingSystem
    $loads = @()
    $available = @()
    $groups = @{}
    Write-Host "Снимаем $Samples отсчётов с интервалом 5 секунд."
    for ($i = 0; $i -lt $Samples; $i++) {
        Start-Sleep -Seconds 5
        $loads += (Get-CimInstance Win32_PerfFormattedData_PerfOS_Processor -Filter "Name='_Total'").PercentProcessorTime
        $available += (Get-CimInstance Win32_PerfFormattedData_PerfOS_Memory).AvailableMBytes
        foreach ($proc in (Get-CimInstance Win32_PerfFormattedData_PerfProc_Process)) {
            if (!$proc.IDProcess -or $proc.Name -eq '_Total') { continue }
            $name = $proc.Name -replace '#\d+$',''
            if (!$groups.ContainsKey($name)) { $groups[$name] = @{Cpu=0.0; Memory=0.0} }
            $groups[$name].Cpu += $proc.PercentProcessorTime / $cores
            $groups[$name].Memory += $proc.WorkingSetPrivate / 1MB
        }
    }
    $rows = foreach ($entry in $groups.GetEnumerator()) {
        [pscustomobject]@{Process=$entry.Key; CPU_pct=[Math]::Round($entry.Value.Cpu/$Samples,1); Private_RAM_MiB=[Math]::Round($entry.Value.Memory/$Samples)}
    }
    $report = [ordered]@{
        Time=(Get-Date -Format o); Windows=$os.Caption; vCPU=$cores; Samples=$Samples
        CPU_pct=[Math]::Round(($loads | Measure-Object -Average).Average,1)
        RAM_total_MiB=[Math]::Round($os.TotalVisibleMemorySize/1024)
        RAM_available_min_MiB=($available | Measure-Object -Minimum).Minimum
        Top_CPU=@($rows | Sort-Object CPU_pct -Descending | Select-Object -First 10)
        Top_RAM=@($rows | Sort-Object Private_RAM_MiB -Descending | Select-Object -First 10)
    }
    $path = Join-Path $folder ("measure-" + (Get-Date -Format 'yyyyMMdd-HHmmss-fff') + ".json")
    $report | ConvertTo-Json -Depth 4 | Set-Content -Encoding UTF8 $path
    Write-Host "CPU в среднем $($report.CPU_pct)%. Минимум доступной памяти $($report.RAM_available_min_MiB) МиБ."
    $report.Top_CPU | Format-Table -AutoSize | Out-Host
    Write-Host "Полный отчёт с крупнейшими потребителями памяти сохранён в $path"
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
    ListApps { Review-Apps $false }
    RemoveApps { Review-Apps $true }
    Measure { Measure-VM }
    Apply { Edit-Effects $false }
    Restore { Edit-Effects $true }
    Menu {
        do {
            Write-Host "`n1. Измерить CPU и память (~1 минута)`n2. Отключить анимацию элементов интерфейса и прозрачность`n3. Восстановить эти настройки`n4. Открыть список автозагрузки Windows`n5. Показать необязательные приложения`n6. Удалить необязательные приложения из списка`n7. Открыть список остальных установленных программ`n0. Выход"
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
                }
            } catch { Write-Host $_.Exception.Message -ForegroundColor Red }
        } while ($choice -ne '0')
    }
}
