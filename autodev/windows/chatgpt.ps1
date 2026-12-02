# Candidate native ChatGPT adapter. The exact route must be exposed by the UIA document.
$ErrorActionPreference = 'Stop'
$invoking = $false

try {
    Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class AutoDevWindow {
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
}
'@
    $request = $env:AUTODEV_CHATGPT_REQUEST | ConvertFrom-Json
    $session = (Get-Process -Id $PID).SessionId
    $ids = @(Get-Process -Name 'ChatGPT', 'ChatGPTClassic', 'ChatGPT Classic' -ErrorAction SilentlyContinue |
        Where-Object { $_.SessionId -eq $session } | ForEach-Object { $_.Id })
    $window = $null
    if ($request.inspect) {
        $root = [System.Windows.Automation.AutomationElement]::RootElement
        $windows = @($root.FindAll(
            [System.Windows.Automation.TreeScope]::Children,
            [System.Windows.Automation.Condition]::TrueCondition) |
            Where-Object { $_.Current.ProcessId -in $ids -and -not $_.Current.IsOffscreen })
        if ($windows.Count -eq 1) { $window = $windows[0] }
    } else {
        $handle = [AutoDevWindow]::GetForegroundWindow()
        if ($handle -ne [IntPtr]::Zero) {
            $active = [System.Windows.Automation.AutomationElement]::FromHandle($handle)
            if ($active.Current.ProcessId -in $ids) { $window = $active }
        }
    }
    if (-not $window) { exit 4 }

    $descendants = [System.Windows.Automation.TreeScope]::Descendants
    $typeProperty = [System.Windows.Automation.AutomationElement]::ControlTypeProperty
    $documentCondition = [System.Windows.Automation.PropertyCondition]::new(
        $typeProperty, [System.Windows.Automation.ControlType]::Document)
    $valuePattern = [System.Windows.Automation.ValuePattern]::Pattern
    $invokePattern = [System.Windows.Automation.InvokePattern]::Pattern

    function Get-Pattern($element, $pattern) {
        $value = $null
        if ($element.TryGetCurrentPattern($pattern, [ref]$value)) { return $value }
    }

    function Get-ChatRoute([string]$address) {
        # Ignore presentation-only suffixes and preserve the exact project path.
        $pattern = '\A(?i:https://chatgpt\.com)(?<project>/g/g-p-[A-Za-z0-9-]+)?/c/(?<chat>[0-9A-Fa-f-]{36})/?(?:\?[^#\s]*)?(?:#[^\s]*)?\z'
        if ($address -cnotmatch $pattern) { return }
        $project = $Matches['project']
        $chat = [Guid]::Empty
        if (-not [Guid]::TryParseExact($Matches['chat'], 'D', [ref]$chat)) { return }
        return "$project/c/$($chat.ToString('D'))"
    }

    $expectedRoute = Get-ChatRoute $request.conversation_url
    if (-not $expectedRoute) { exit 4 }

    function Get-VerifiedDocument {
        if (-not $request.inspect -and [AutoDevWindow]::GetForegroundWindow() -ne $handle) {
            throw 'ChatGPT foreground window changed.'
        }
        $candidates = @(
            foreach ($document in $window.FindAll($descendants, $documentCondition)) {
                if ($document.Current.IsOffscreen) { continue }
                $value = Get-Pattern $document $valuePattern
                if ($value -and (Get-ChatRoute $value.Current.Value)) {
                    $document
                }
            }
        )
        if ($candidates.Count -ne 1) { throw 'One visible conversation route could not be verified.' }
        $url = (Get-Pattern $candidates[0] $valuePattern).Current.Value
        if ((Get-ChatRoute $url) -cne $expectedRoute) { throw 'The active conversation route does not match.' }
        return $candidates[0]
    }

    if ($request.inspect) {
        [void](Get-VerifiedDocument)
        exit 0
    }

    try {
        $document = Get-VerifiedDocument
    } catch {
        if ([AutoDevWindow]::GetForegroundWindow() -ne $handle) { exit 4 }
        $linkCondition = [System.Windows.Automation.PropertyCondition]::new(
            $typeProperty, [System.Windows.Automation.ControlType]::Hyperlink)
        $targets = @(
            foreach ($link in $window.FindAll($descendants, $linkCondition)) {
                if ($link.Current.IsOffscreen -or -not $link.Current.IsEnabled) { continue }
                $value = Get-Pattern $link $valuePattern
                if ($value -and (Get-ChatRoute $value.Current.Value) -ceq $expectedRoute) { $link }
            }
        )
        if ($targets.Count -ne 1) { exit 4 }
        $navigate = Get-Pattern $targets[0] $invokePattern
        if (-not $navigate -or [AutoDevWindow]::GetForegroundWindow() -ne $handle) { exit 4 }
        $navigate.Invoke()
        $document = $null
        for ($attempt = 0; $attempt -lt 30; $attempt++) {
            if ([AutoDevWindow]::GetForegroundWindow() -ne $handle) { exit 4 }
            try { $document = Get-VerifiedDocument; break } catch { Start-Sleep -Milliseconds 100 }
        }
        if (-not $document) { exit 4 }
    }

    $byId = [System.Windows.Automation.PropertyCondition]::new(
        [System.Windows.Automation.AutomationElement]::AutomationIdProperty, 'prompt-textarea')
    $editors = @($document.FindAll($descendants, $byId) |
        Where-Object { -not $_.Current.IsOffscreen -and $_.Current.IsEnabled })
    if ($editors.Count -ne 1) { exit 4 }
    $composer = Get-Pattern $editors[0] $valuePattern
    if (-not $composer -or $composer.Current.IsReadOnly -or
        -not [string]::IsNullOrWhiteSpace($composer.Current.Value)) { exit 4 }

    [void](Get-VerifiedDocument)
    $composer.SetValue([string]$request.prompt)
    $buttonCondition = [System.Windows.Automation.PropertyCondition]::new(
        $typeProperty, [System.Windows.Automation.ControlType]::Button)
    $buttons = @()
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        $document = Get-VerifiedDocument
        $buttons = @($document.FindAll($descendants, $buttonCondition) | Where-Object {
            -not $_.Current.IsOffscreen -and $_.Current.IsEnabled -and
            $_.Current.Name -in @('Send', 'Send prompt', 'Send message')
        })
        if ($buttons.Count -eq 1 -and $composer.Current.Value -ceq $request.prompt) { break }
        Start-Sleep -Milliseconds 100
    }
    if ($buttons.Count -ne 1 -or $composer.Current.Value -cne $request.prompt) { exit 4 }
    $send = Get-Pattern $buttons[0] $invokePattern
    if (-not $send) { exit 4 }
    [void](Get-VerifiedDocument)
    $invoking = $true
    $send.Invoke()
    exit 0
} catch {
    if ($invoking) { exit 5 }
    exit 4
}
