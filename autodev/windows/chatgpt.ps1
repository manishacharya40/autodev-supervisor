# Candidate native ChatGPT adapter. The exact route must be exposed by the UIA document.
$ErrorActionPreference = 'Stop'
$invoking = $false
$stage = 'startup'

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
    $stage = 'window'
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
    if (-not $window -or $window.Current.NativeWindowHandle -eq 0) { exit 13 }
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

    function Find-Named($scope, $names, $types) {
        foreach ($name in $names) {
            $condition = [System.Windows.Automation.PropertyCondition]::new(
                [System.Windows.Automation.AutomationElement]::NameProperty, $name)
            foreach ($item in $scope.FindAll($descendants, $condition)) {
                if (-not $item.Current.IsOffscreen -and $item.Current.ControlType.ProgrammaticName -in $types) {
                    $item
                }
            }
        }
    }

    function Get-Composer {
        $types = @('ControlType.Edit', 'ControlType.Document')
        $names = @('Work with ChatGPT', 'Message ChatGPT', 'Chat with ChatGPT', 'Ask anything', 'Ask ChatGPT')
        # The native window can expose the conversation URL and composer in different UIA branches.
        $editors = @(Find-Named $window $names $types)
        if ($editors.Count -eq 0) {
            $condition = [System.Windows.Automation.PropertyCondition]::new(
                [System.Windows.Automation.AutomationElement]::AutomationIdProperty, 'prompt-textarea')
            $editors = @($window.FindAll($descendants, $condition) | Where-Object {
                -not $_.Current.IsOffscreen -and $_.Current.ControlType.ProgrammaticName -in $types
            })
        }
        if ($editors.Count -eq 0) { exit 6 }
        if ($editors.Count -gt 1) { exit 7 }
        if (-not $editors[0].Current.IsEnabled) { exit 8 }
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

    $stage = 'route'
    function Get-ActiveDocument {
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
        return $candidates[0]
    }

    if ($request.discover) {
        $active = Get-ActiveDocument
        $route = Get-ChatRoute (Get-Pattern $active $valuePattern).Current.Value
        if (-not $route) { exit 14 }
        Write-Output "https://chatgpt.com$route"
        exit 0
    }

    $expectedRoute = Get-ChatRoute $request.conversation_url
    if (-not $expectedRoute) { exit 14 }
    function Get-VerifiedDocument {
        $active = Get-ActiveDocument
        if ((Get-ChatRoute (Get-Pattern $active $valuePattern).Current.Value) -cne $expectedRoute) {
            throw 'The active conversation route does not match.'
        }
        return $active
    }

    if ($request.inspect) {
        [void](Get-VerifiedDocument)
        exit 0
    }

    try {
        $document = Get-VerifiedDocument
    } catch {
        if ([AutoDevWindow]::GetForegroundWindow() -ne $handle) { exit 14 }
        $linkCondition = [System.Windows.Automation.PropertyCondition]::new(
            $typeProperty, [System.Windows.Automation.ControlType]::Hyperlink)
        $targets = @(
            foreach ($link in $window.FindAll($descendants, $linkCondition)) {
                if ($link.Current.IsOffscreen -or -not $link.Current.IsEnabled) { continue }
                $value = Get-Pattern $link $valuePattern
                if ($value -and (Get-ChatRoute $value.Current.Value) -ceq $expectedRoute) { $link }
            }
        )
        if ($targets.Count -ne 1) { exit 14 }
        $navigate = Get-Pattern $targets[0] $invokePattern
        if (-not $navigate -or [AutoDevWindow]::GetForegroundWindow() -ne $handle) { exit 14 }
        $navigate.Invoke()
        $document = $null
        for ($attempt = 0; $attempt -lt 30; $attempt++) {
            if ([AutoDevWindow]::GetForegroundWindow() -ne $handle) { exit 14 }
            try { $document = Get-VerifiedDocument; break } catch { Start-Sleep -Milliseconds 100 }
        }
        if (-not $document) { exit 14 }
    }

    $documentId = $document.GetRuntimeId() -join ':'
    if (-not $documentId) { exit 14 }
    $initialForeground = [AutoDevWindow]::GetForegroundWindow()
    function Assert-Target {
        $foreground = [AutoDevWindow]::GetForegroundWindow()
        if ($foreground -eq [IntPtr]::Zero -or ($foreground -ne $initialForeground -and $foreground -ne $handle)) {
            exit 10
        }
        if (((Get-VerifiedDocument).GetRuntimeId() -join ':') -cne $documentId) { exit 14 }
    }

    $buttonTypes = @('ControlType.Button')
    $busyNames = @('Stop generating', 'Stop response', 'Stop streaming')
    $readyDeadline = [DateTime]::UtcNow.AddSeconds(10)
    Assert-Target
    while (@(Find-Named $window $busyNames $buttonTypes).Count -gt 0) {
        if ([DateTime]::UtcNow -ge $readyDeadline) { exit 11 }
        Start-Sleep -Milliseconds 250
        Assert-Target
    }

    $stage = 'composer'
    $editor = Get-Composer
    $editorId = $editor.GetRuntimeId() -join ':'
    if (-not $editorId) { exit 15 }
    function Get-VerifiedComposerValue {
        $currentEditor = Get-Composer
        if (($currentEditor.GetRuntimeId() -join ':') -cne $editorId) { exit 15 }
        $value = Get-Pattern $currentEditor $valuePattern
        if (-not $value -or $value.Current.IsReadOnly) { exit 8 }
        return $value
    }

    function Normalize-Prompt([string]$value) {
        return $value.Replace("`r`n", "`n").Trim()
    }

    $prompt = [string]$request.prompt
    $expectedPrompt = Normalize-Prompt $prompt
    if (-not $expectedPrompt) { exit 16 }
    Assert-Target
    $composer = Get-VerifiedComposerValue
    if (-not [string]::IsNullOrWhiteSpace($composer.Current.Value)) { exit 9 }
    $stage = 'fill'
    $composer.SetValue($prompt)

    function Get-SendButtons {
        Find-Named $window @('Send prompt', 'Send message', 'Send') $buttonTypes |
            Where-Object { $_.Current.IsEnabled }
    }

    $stage = 'send-check'
    $sendId = $null
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        Assert-Target
        $buttons = @(Get-SendButtons)
        if ($buttons.Count -eq 1 -and
            (Normalize-Prompt (Get-VerifiedComposerValue).Current.Value) -ceq $expectedPrompt) {
            $sendId = $buttons[0].GetRuntimeId() -join ':'
            break
        }
        Start-Sleep -Milliseconds 100
    }
    if (-not $sendId) { exit 12 }
    Assert-Target
    $buttons = @(Get-SendButtons)
    if ($buttons.Count -ne 1 -or ($buttons[0].GetRuntimeId() -join ':') -cne $sendId -or
        (Normalize-Prompt (Get-VerifiedComposerValue).Current.Value) -cne $expectedPrompt) { exit 12 }
    $send = Get-Pattern $buttons[0] $invokePattern
    if (-not $send) { exit 12 }
    Assert-Target
    $invoking = $true
    $send.Invoke()
    exit 0
} catch {
    if ($invoking) { exit 5 }
    Write-Output "AUTODEV_STAGE:$stage"
    exit 4
}
