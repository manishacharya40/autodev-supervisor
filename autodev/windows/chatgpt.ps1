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
    $root = [System.Windows.Automation.AutomationElement]::RootElement
    function Get-ChatWindow {
        $windows = @($root.FindAll(
            [System.Windows.Automation.TreeScope]::Children,
            [System.Windows.Automation.Condition]::TrueCondition) |
            Where-Object { $_.Current.ProcessId -in $ids -and -not $_.Current.IsOffscreen })
        if ($windows.Count -eq 1) { return $windows[0] }
    }

    $window = Get-ChatWindow
    if (-not $window -or $window.Current.NativeWindowHandle -eq 0) { exit 4 }
    $handle = [IntPtr]$window.Current.NativeWindowHandle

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

    function Get-Composer($document) {
        $editCondition = [System.Windows.Automation.PropertyCondition]::new(
            $typeProperty, [System.Windows.Automation.ControlType]::Edit)
        $editorCondition = [System.Windows.Automation.OrCondition]::new($editCondition, $documentCondition)
        $names = @('Ask ChatGPT', 'Ask anything', 'Work with ChatGPT', 'Message ChatGPT', 'Chat with ChatGPT')
        $visible = @($document.FindAll($descendants, $editorCondition) | Where-Object {
            -not $_.Current.IsOffscreen -and $_.Current.IsEnabled
        })
        $editors = @($visible | Where-Object { $_.Current.AutomationId -ceq 'prompt-textarea' })
        if ($editors.Count -eq 0) {
            $editors = @($visible | Where-Object { $_.Current.Name -in $names })
        }
        if ($editors.Count -eq 0) { exit 6 }
        if ($editors.Count -gt 1) { exit 7 }
        return $editors[0]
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
        $visibleWindow = Get-ChatWindow
        if (-not $visibleWindow -or [IntPtr]$visibleWindow.Current.NativeWindowHandle -ne $handle) {
            throw 'One matching native ChatGPT window must stay visible.'
        }
        $candidates = @(
            foreach ($document in $visibleWindow.FindAll($descendants, $documentCondition)) {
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

    $editor = Get-Composer $document
    $editorId = $editor.GetRuntimeId() -join ':'
    $documentId = $document.GetRuntimeId() -join ':'
    if (-not $editorId -or -not $documentId) { exit 4 }

    $document = Get-VerifiedDocument
    if (($document.GetRuntimeId() -join ':') -cne $documentId) { exit 4 }
    $editor = Get-Composer $document
    if (($editor.GetRuntimeId() -join ':') -cne $editorId) { exit 4 }
    $composer = Get-Pattern $editor $valuePattern
    if (-not $composer -or $composer.Current.IsReadOnly) { exit 8 }
    if (-not [string]::IsNullOrEmpty($composer.Current.Value)) { exit 9 }

    $composer.SetValue([string]$request.prompt)
    $buttonCondition = [System.Windows.Automation.PropertyCondition]::new(
        $typeProperty, [System.Windows.Automation.ControlType]::Button)
    $buttons = @()
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        $document = Get-VerifiedDocument
        if (($document.GetRuntimeId() -join ':') -cne $documentId) { exit 4 }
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
    $document = Get-VerifiedDocument
    if (($document.GetRuntimeId() -join ':') -cne $documentId -or
        ((Get-Composer $document).GetRuntimeId() -join ':') -cne $editorId -or
        $composer.Current.Value -cne $request.prompt -or
        -not $buttons[0].Current.IsEnabled -or $buttons[0].Current.IsOffscreen) { exit 4 }
    $invoking = $true
    $send.Invoke()
    exit 0
} catch {
    if ($invoking) { exit 5 }
    exit 4
}
