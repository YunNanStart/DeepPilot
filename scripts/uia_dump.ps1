param(
    [Parameter(Mandatory=$true)][int]$ProcessId,
    [string]$Filter = ""
)
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$proc = Get-Process -Id $ProcessId -ErrorAction Stop
$root = [System.Windows.Automation.AutomationElement]::RootElement
$cond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ProcessIdProperty, $ProcessId)
$wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, $cond)
$out = @()
foreach ($w in $wins) {
    $all = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
    foreach ($el in $all) {
        try {
            $ct = $el.Current.ControlType.ProgrammaticName
            $name = $el.Current.Name
            $aid = $el.Current.AutomationId
            $isPw = $el.Current.IsPassword
            $rect = $el.Current.BoundingRectangle
            $val = $null
            $vp = $null
            if ($el.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) {
                if (-not $isPw) { $val = $vp.Current.Value }
            }
            $ip = $null
            $hasInvoke = $el.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$ip)
            if ($Filter -eq "" -or $name -like "*$Filter*" -or $val -like "*$Filter*" -or $ct -like "*$Filter*") {
                $out += [PSCustomObject]@{
                    ct = $ct
                    name = $name
                    id = $aid
                    value = $val
                    pw = $isPw
                    invoke = $hasInvoke
                    x = [int]$rect.X; y = [int]$rect.Y; w = [int]$rect.Width; h = [int]$rect.Height
                    hwnd = $el.Current.NativeWindowHandle
                }
            }
        } catch {}
    }
}
$out | ConvertTo-Json -Compress -Depth 3
