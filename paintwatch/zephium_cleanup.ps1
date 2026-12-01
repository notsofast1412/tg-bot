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
$wanted = 'PaintWatch ' + $env:PAINTWATCH_KEEPER
$button = ByType $ct::Button
$rowType = ByType $ct::ListItem
$keeperButton = New-Object System.Windows.Automation.AndCondition($button, (ByName $wanted))
$group = $null
$deadline = [DateTime]::UtcNow.AddSeconds(12)
while (!$group -and [DateTime]::UtcNow -lt $deadline) {
    foreach ($proc in (Get-Process -Name ([IO.Path]::GetFileNameWithoutExtension($env:PAINTWATCH_ZEPHIUM_EXE)) -ErrorAction SilentlyContinue)) {
        if ($proc.Path -ne $env:PAINTWATCH_ZEPHIUM_EXE) { continue }
        $pidMatch = New-Object System.Windows.Automation.PropertyCondition($ae::ProcessIdProperty, [int]$proc.Id)
        foreach ($win in $ae::RootElement.FindAll($children, $pidMatch)) {
            foreach ($sidebarName in @('Browser sidebar', 'Боковая панель браузера')) {
                foreach ($sidebar in $win.FindAll($desc, (ByName $sidebarName))) {
                    foreach ($groupName in @('Open tabs','Открытые вкладки')) {
                        foreach ($candidate in $sidebar.FindAll($desc, (ByName $groupName))) {
                            if ($candidate.FindFirst($desc, $keeperButton)) {
                                if ($group) { throw 'Ambiguous keeper' }
                                $group = $candidate
                            }
                        }
                    }
                }
            }
        }
    }
    if (!$group) { Start-Sleep -Milliseconds 250 }
}
if (!$group) { throw 'No visible sidebar with the verified keeper' }
$initial = $group.FindAll($desc, $rowType).Count
$limit = [DateTime]::UtcNow.AddSeconds(88)
while ([DateTime]::UtcNow -lt $limit) {
    if (!$group.FindFirst($desc, $keeperButton)) { throw 'Keeper disappeared' }
    $rows = $group.FindAll($desc, $rowType)
    if ($rows.Count -eq 1 -and $rows[0].FindFirst($desc, $keeperButton)) {
        Write-Output ($initial - 1)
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
            $progress++
        } catch [System.Windows.Automation.ElementNotAvailableException] { continue }
    }
    if (!$progress) { throw 'No closable rows in this tab group' }
    Start-Sleep -Milliseconds 250
}
throw 'Timed out confirming the sidebar'
