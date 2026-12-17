# Windows PowerShell 5.1. No administrator rights needed. No network requests.
$ErrorActionPreference = 'Stop'
$script:skips = 0
$script:lines = [Collections.Generic.List[string]]::new()

function Show-Line([string]$value) {
    $script:lines.Add($value)
    Write-Host $value
}
function Size-Text([long]$bytes) {
    if ($bytes -lt 0) { return 'нет данных' }
    if ($bytes -ge 1GB) { return ('{0:N2} ГБ' -f ($bytes / 1GB)) }
    if ($bytes -gt 0 -and $bytes -lt 1MB) { return '<1 МБ' }
    return ('{0:N0} МБ' -f ($bytes / 1MB))
}
function Show-Size([string]$label,[long]$bytes) {
    Show-Line ('{0,-40} {1,14}' -f $label, (Size-Text $bytes))
}
function Get-FileBytes([string]$path) {
    try {
        $f = [IO.FileInfo]::new($path)
        if ($f.Exists -and -not ($f.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            return [long]$f.Length
        }
    } catch { $script:skips++ }
    return [long]-1
}
function Measure-Tree([string]$path, [switch]$Chrome) {
    $totals = [pscustomobject]@{ Size=[long]0; Cache=[long]0; Archives=[long]0 }
    if (-not $path -or $path.StartsWith('\\') -or -not [IO.Directory]::Exists($path)) {
        $totals.Size = -1
        return $totals
    }
    $stack = [Collections.Generic.Stack[IO.DirectoryInfo]]::new()
    $stack.Push([IO.DirectoryInfo]::new($path))
    while ($stack.Count) {
        $dir = $stack.Pop()
        try {
            if ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint) { $script:skips++; continue }
            $items = $dir.GetFileSystemInfos()
        } catch { $script:skips++; continue }
        $cacheDir = $Chrome -and ($dir.FullName -match '[\\/](Cache|Code Cache|GPUCache|DawnCache|DawnGraphiteCache|GrShaderCache|ShaderCache|GraphiteDawnCache|Media Cache)([\\/]|$)')
        foreach ($item in $items) {
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { $script:skips++; continue }
            if ($item -is [IO.DirectoryInfo]) { $stack.Push($item); continue }
            try { $length = $item.Length } catch { $script:skips++; continue }
            $totals.Size += $length
            if ($cacheDir) { $totals.Cache += $length }
            if ($item.Name -like 'PaintWatch*.zip') { $totals.Archives += $length }
        }
    }
    return $totals
}
function Show-Folder([string]$label,[string]$path) {
    $size = (Measure-Tree $path).Size
    if ($size -ge 0) { Show-Size $label $size }
}
function Show-Report {
    $driveRoot = [IO.Path]::GetPathRoot($env:windir)
    $disk = [IO.DriveInfo]::new($driveRoot)
    $base = [Environment]::GetFolderPath('LocalApplicationData')
    if (-not $base) { $base = $env:LOCALAPPDATA }
    $pw = Join-Path $base 'PaintWatch'
    if ($env:PAINTWATCH_DATA_DIR -and -not $env:PAINTWATCH_DATA_DIR.StartsWith('\\')) { $pw = $env:PAINTWATCH_DATA_DIR }
    Show-Line ('Место на диске  ·  ' + (Get-Date -Format 'dd.MM.yyyy HH:mm'))
    Show-Line ($disk.Name + '  свободно ' + (Size-Text $disk.AvailableFreeSpace) + ' из ' + (Size-Text $disk.TotalSize))
    Show-Line 'Вложенные строки входят в итог своей папки.'
    Show-Line ''
    Show-Size 'PaintWatch' (Measure-Tree $pw).Size
    Show-Size '  База prices.sqlite3' (Get-FileBytes (Join-Path $pw 'prices.sqlite3'))
    $wal = Get-FileBytes (Join-Path $pw 'prices.sqlite3-wal')
    if ($wal -ge 0) { Show-Size '  Журнал SQLite WAL' $wal }
    $backup = Join-Path $pw 'backups'
    Show-Folder '  Папка backups' $backup
    if ([IO.Directory]::Exists($backup) -and -not ([IO.DirectoryInfo]::new($backup).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        try {
            $copies = @([IO.DirectoryInfo]::new($backup).GetFiles('prices-*.sqlite3') | Where-Object { $_.Name -match '^prices-[0-9]{8}-[0-9]{6}-[0-9]{6}\.sqlite3$' } | Sort-Object Name)
            Show-Line ('  Суточных копий по шаблону имени — ' + $copies.Count)
            if ($copies.Count -ge 2) {
                Show-Size ('  Первая копия, ' + $copies[0].LastWriteTime.ToString('dd.MM')) $copies[0].Length
                Show-Size ('  Последняя копия, ' + $copies[-1].LastWriteTime.ToString('dd.MM')) $copies[-1].Length
            }
        } catch { $script:skips++ }
    }
    Show-Folder '  Старые профили браузера' (Join-Path $pw 'profiles')
    Show-Line ''
    Write-Host 'Считаю размер данных Chrome и Windows…' -ForegroundColor Cyan
    $chrome = Measure-Tree (Join-Path $base 'Google/Chrome/User Data') -Chrome
    Show-Size 'Chrome, все стандартные профили' $chrome.Size
    if ($chrome.Size -ge 0) { Show-Size '  В том числе обычный кэш' $chrome.Cache }
    Show-Folder 'Данные Chromium и Playwright' (Join-Path $base 'ms-playwright')
    Show-Folder 'Данные Microsoft Edge' (Join-Path $base 'Microsoft/Edge/User Data')
    Show-Folder 'Данные Telegram Desktop' (Join-Path $env:APPDATA 'Telegram Desktop')
    Show-Folder 'Временные файлы пользователя' $env:TEMP
    $downloads = Measure-Tree (Join-Path $env:USERPROFILE 'Downloads')
    if ($downloads.Size -ge 0) {
        Show-Size 'Загрузки' $downloads.Size
        if ($downloads.Archives) { Show-Size '  Архивы PaintWatch' $downloads.Archives }
    }
    Show-Folder 'Рабочий стол' ([Environment]::GetFolderPath('DesktopDirectory'))
    Show-Folder 'Программы в Apps' (Join-Path $driveRoot 'Apps')
    Show-Folder 'Временные файлы Windows' (Join-Path $env:windir 'Temp')
    Show-Folder 'Загруженные обновления Windows' (Join-Path $env:windir 'SoftwareDistribution/Download')
    foreach ($name in 'pagefile.sys','hiberfil.sys','swapfile.sys','Windows/MEMORY.DMP') {
        $size = Get-FileBytes (Join-Path $driveRoot $name)
        if ($size -gt 0) { Show-Size $name $size }
    }
    Show-Line ''
    Show-Line ('Пропущено ссылок и недоступных объектов — ' + $script:skips)
    Show-Line 'Оценка по размерам файлов. Это не полный подсчёт диска.'
    Show-Line 'Сравните два замера через несколько часов. Данные не удалялись.'
}
Show-Report
try {
    $result = Join-Path $PSScriptRoot ('Disk-' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff') + '.txt')
    $stream = [IO.File]::Open($result,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write)
    try {
        $data = [Text.Encoding]::UTF8.GetBytes([char]0xFEFF + ($script:lines -join [Environment]::NewLine))
        $stream.Write($data, 0, $data.Length)
    } finally { $stream.Dispose() }
    Write-Host ('Рядом с программой сохранён ' + [IO.Path]::GetFileName($result)) -ForegroundColor Green
} catch {
    Write-Host 'Не удалось записать отчёт. Можно прислать скриншот этого окна.'
}
