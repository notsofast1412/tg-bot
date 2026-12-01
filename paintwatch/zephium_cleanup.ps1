# Called by PaintWatch with a unique keeper title verified by the paired extension.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$ae = [System.Windows.Automation.AutomationElement]
$ct = [System.Windows.Automation.ControlType]
$desc = [System.Windows.Automation.TreeScope]::Descendants
$children = [System.Windows.Automation.TreeScope]::Children
function ByType($kind) {
    New-Object System.Windows.Automation.PropertyCondition($ae::ControlTypeProperty, $kind)
}
function ByName($name) {
    New-Object System.Windows.Automation.PropertyCondition($ae::NameProperty, $name)
}
$button = ByType $ct::Button
$rowType = ByType $ct::ListItem
function Get-TabGroups {
    foreach ($proc in (Get-Process -Name ([IO.Path]::GetFileNameWithoutExtension($env:PAINTWATCH_ZEPHIUM_EXE)) -ErrorAction SilentlyContinue)) {
        if ($proc.Path -ne $env:PAINTWATCH_ZEPHIUM_EXE) { continue }
        $pidMatch = New-Object System.Windows.Automation.PropertyCondition($ae::ProcessIdProperty, [int]$proc.Id)
        foreach ($win in $ae::RootElement.FindAll($children, $pidMatch)) {
            foreach ($sidebarName in @('Browser sidebar', 'Боковая панель браузера')) {
                foreach ($sidebar in $win.FindAll($desc, (ByName $sidebarName))) {
                    foreach ($groupName in @('Open tabs','Открытые вкладки')) {
                        foreach ($candidate in $sidebar.FindAll($desc, (ByName $groupName))) {
                            $candidate
                        }
                    }
                }
            }
        }
    }
}

# A receipt is returned only for a row actually invoked and subsequently
# absent from the same still-visible group. Missing tabs are never receipts.
function Close-FinishedRows($markers) {
    $titles = @{}
    foreach ($marker in $markers) { $titles["PaintWatch done $marker"] = $marker }
    foreach ($g in Get-TabGroups) {
        $invoked = @{}
        foreach ($row in $g.FindAll($desc, $rowType)) {
            try {
                $actions = $row.FindAll($children, $button)
                if ($actions.Count -lt 2) { continue }
                $title = $actions[0].Current.Name
                if (!$titles.ContainsKey($title)) { continue }
                $close = $actions[$actions.Count - 1]
                if ($close.Current.Name -cnotin @("Close $title", ('Закрыть «' + $title + '»'))) { continue }
                $close.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke()
                $invoked[$title] = $true
            } catch [System.Windows.Automation.ElementNotAvailableException] { continue }
        }
        if (!$invoked.Count) { continue }
        for ($i = 0; $i -lt 10 -and $invoked.Count; $i++) {
            Start-Sleep -Milliseconds 100
            $rows = $g.FindAll($desc, $rowType)
            if (!$rows.Count -or $g.Current.IsOffscreen) { continue }
            $remaining = @{}
            foreach ($row in $rows) {
                $open = $row.FindFirst($children, $button)
                if ($open) { $remaining[$open.Current.Name] = $true }
            }
            if (!$remaining.Count) { continue }
            foreach ($title in @($invoked.Keys)) {
                if (!$remaining.ContainsKey($title)) {
                    $titles[$title]
                    $invoked.Remove($title)
                }
            }
        }
    }
}

if ($env:PAINTWATCH_CLOSE_MODE -eq 'finished') {
    while ($null -ne ($line = [Console]::ReadLine())) {
        $markers = @($line.Split(' ') | Where-Object { $_ -cmatch '^[0-9]{10}-[0-9a-f]{32}$' })
        $closed = @()
        try { $closed = @(Close-FinishedRows $markers) } catch {}
        [Console]::WriteLine(($closed -join ' '))
    }
    exit 0
}

$wanted = 'PaintWatch ' + $env:PAINTWATCH_KEEPER
$keeperButton = New-Object System.Windows.Automation.AndCondition($button, (ByName $wanted))
$group = $null
$deadline = [DateTime]::UtcNow.AddSeconds(12)
while (!$group -and [DateTime]::UtcNow -lt $deadline) {
    foreach ($candidate in Get-TabGroups) {
        if ($candidate.FindFirst($desc, $keeperButton)) {
            if ($group) { throw 'Ambiguous keeper' }
            $group = $candidate
        }
    }
    if (!$group) { Start-Sleep -Milliseconds 250 }
}
if (!$group) { throw 'No visible sidebar with the verified keeper' }
$initial = $group.FindAll($desc, $rowType).Count
$swept = @{}
$limit = [DateTime]::UtcNow.AddSeconds(88)
while ([DateTime]::UtcNow -lt $limit) {
    if (!$group.FindFirst($desc, $keeperButton)) { throw 'Keeper disappeared' }
    $rows = $group.FindAll($desc, $rowType)
    if ($rows.Count -eq 1 -and $rows[0].FindFirst($desc, $keeperButton)) {
        Write-Output (([string]($initial - 1)) + ' ' + ($swept.Keys -join ' '))
        exit 0
    }
    $progress = 0
    foreach ($row in $rows) {
        try {
            $actions = $row.FindAll($children, $button)
            if ($actions.Count -lt 2) { continue }
            $title = $actions[0].Current.Name
            if ($title -ceq $wanted) { continue }
            $close = $actions[$actions.Count - 1]
            if ($close.Current.Name -cnotin @("Close $title", ('Закрыть «' + $title + '»'))) { continue }
            $close.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke()
            if ($title -cmatch '^PaintWatch done ([0-9]{10}-[0-9a-f]{32})$') { $swept[$Matches[1]] = $true }
            $progress++
        } catch [System.Windows.Automation.ElementNotAvailableException] { continue }
    }
    if (!$progress) { throw 'No closable rows in this tab group' }
    Start-Sleep -Milliseconds 250
}
throw 'Timed out confirming the sidebar'
