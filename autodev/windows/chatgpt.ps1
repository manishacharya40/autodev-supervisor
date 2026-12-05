# Native ChatGPT adapter. Review messages always require an exact conversation route.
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
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr window);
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
    $textPattern = [System.Windows.Automation.TextPattern]::Pattern
    $invokePattern = [System.Windows.Automation.InvokePattern]::Pattern
    $selectionPattern = [System.Windows.Automation.SelectionItemPattern]::Pattern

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

    function Find-BackupChatTarget($scope, [string]$name) {
        $rowTypes = @('ControlType.Hyperlink', 'ControlType.Button', 'ControlType.TreeItem',
                      'ControlType.ListItem', 'ControlType.Custom')
        $labelTypes = $rowTypes + @('ControlType.Text', 'ControlType.Group')
        $walker = [System.Windows.Automation.TreeWalker]::RawViewWalker
        $seen = @{}
        $scopeId = $scope.GetRuntimeId() -join ':'
        foreach ($label in @(Find-Named $scope @($name) $labelTypes)) {
            $candidate = $label
            for ($depth = 0; $candidate -and $depth -lt 4; $depth++) {
                $info = $candidate.Current
                if ($info.ProcessId -ne $window.Current.ProcessId -or
                    $info.ControlType.ProgrammaticName -in @('ControlType.Window', 'ControlType.Document')) { break }
                $key = $candidate.GetRuntimeId() -join ':'
                if ($key -ceq $scopeId) { break }
                if ($info.IsEnabled -and -not $info.IsOffscreen -and
                    $info.ControlType.ProgrammaticName -in $rowTypes -and
                    ($info.IsKeyboardFocusable -or (Get-Pattern $candidate $invokePattern) -or
                        (Get-Pattern $candidate $selectionPattern))) {
                    if ($key -and -not $seen.ContainsKey($key)) {
                        $seen[$key] = $true
                        $candidate
                    }
                    break
                }
                $candidate = $walker.GetParent($candidate)
            }
        }
    }

    function Get-BackupSearchField($focused) {
        if (-not $focused) { $focused = [System.Windows.Automation.AutomationElement]::FocusedElement }
        if (-not $focused) { return }
        $info = $focused.Current
        $labels = @('Search chats', 'Search conversations', 'Search ChatGPT', 'Search')
        $name = ([string]$info.Name).Trim().TrimEnd([char[]]@('.', [char]0x2026))
        $help = ([string]$info.HelpText).Trim().TrimEnd([char[]]@('.', [char]0x2026))
        # Classic exposes the focused Search box this way even when its container is not a dialog.
        $isClassicSearch = $name -ceq 'Search' -and $help -ceq 'Search'
        if (($info.ControlType.ProgrammaticName -ne 'ControlType.Edit' -and
                (-not $isClassicSearch -or $info.ControlType.ProgrammaticName -notin @('ControlType.Document', 'ControlType.Custom'))) -or
            $info.AutomationId -ceq 'prompt-textarea' -or -not $info.IsEnabled -or $info.IsOffscreen) { return }
        $value = Get-Pattern $focused $valuePattern
        if ($value -and $value.Current.IsReadOnly) { return }
        $text = if (-not $value -and $isClassicSearch) { Get-Pattern $focused $textPattern }
        if (-not $value -and -not $text) { return }
        $walker = [System.Windows.Automation.TreeWalker]::RawViewWalker
        $parent = $walker.GetParent($focused)
        $windowId = $window.GetRuntimeId() -join ':'
        if (-not $windowId) { return }
        $region = $null
        for ($depth = 0; $parent -and $depth -lt 24; $depth++) {
            if (($parent.GetRuntimeId() -join ':') -ceq $windowId) {
                if ($region) { return @{ Region = $region; Value = $value; Text = $text; Editor = $focused } }
                return
            }
            $type = $parent.Current.ControlType.ProgrammaticName
            $regionName = ([string]$parent.Current.Name).Trim().TrimEnd([char[]]@('.', [char]0x2026))
            $namedRegion = $regionName -in $labels
            $isDialog = $parent.Current.LocalizedControlType -eq 'dialog'
            if (-not $region -and (($type -eq 'ControlType.Document' -and $isClassicSearch) -or
                ($isDialog -and ($namedRegion -or $name -in $labels -or $help -in $labels)) -or
                ($type -in @('ControlType.Pane', 'ControlType.Group') -and $namedRegion))) {
                $region = $parent
            }
            $parent = $walker.GetParent($parent)
        }
    }

    function Get-ReadyBackupSearchField {
        $field = Get-BackupSearchField
        if ($field) { return $field }
        $fields = @(
            foreach ($candidate in @(Find-Named $window @('Search') @('ControlType.Edit', 'ControlType.Document', 'ControlType.Custom'))) {
                Get-BackupSearchField $candidate
            }
        )
        if ($fields.Count -ne 1 -or -not $fields[0].Editor.Current.IsKeyboardFocusable) { return }
        if ([AutoDevWindow]::GetForegroundWindow() -ne $handle) { exit 26 }
        $editor = $fields[0].Editor
        $editorId = $editor.GetRuntimeId() -join ':'
        if (-not $editorId) { return }
        $editor.SetFocus()
        $field = Get-BackupSearchField
        if ($field -and ($field.Editor.GetRuntimeId() -join ':') -ceq $editorId) { return $field }
    }

    function Get-BackupSearchQuery($field) {
        if ($field.Value) { return [string]$field.Value.Current.Value }
        return ([string]$field.Text.DocumentRange.GetText(-1)).Trim()
    }

    function Find-BackupThroughSearch([string]$name) {
        Add-Type -AssemblyName System.Windows.Forms
        if ([AutoDevWindow]::GetForegroundWindow() -ne $handle) { exit 26 }
        $field = Get-ReadyBackupSearchField
        if (-not $field) {
            [System.Windows.Forms.SendKeys]::SendWait('^k')
            $deadline = [DateTime]::UtcNow.AddSeconds(3)
            do {
                if ([AutoDevWindow]::GetForegroundWindow() -ne $handle) { exit 26 }
                $field = Get-ReadyBackupSearchField
                if ($field) { break }
                Start-Sleep -Milliseconds 100
            } while ([DateTime]::UtcNow -lt $deadline)
        }
        if (-not $field) { exit 33 }
        $query = Get-BackupSearchQuery $field
        if (-not [string]::IsNullOrWhiteSpace($query) -and $query -cne $name) { exit 35 }
        if ([AutoDevWindow]::GetForegroundWindow() -ne $handle) { exit 26 }
        if ($query -cne $name) {
            if ($field.Value) {
                $field.Value.SetValue($name)
            } else {
                $editorId = $field.Editor.GetRuntimeId() -join ':'
                $focused = [System.Windows.Automation.AutomationElement]::FocusedElement
                if ($name -cnotmatch '\A[A-Za-z0-9 ._-]{1,120}\z' -or
                    -not $editorId -or -not $focused -or
                    ($focused.GetRuntimeId() -join ':') -cne $editorId) { exit 36 }
                [System.Windows.Forms.SendKeys]::SendWait($name)
            }
        }
        $deadline = [DateTime]::UtcNow.AddSeconds(5)
        do {
            if ([AutoDevWindow]::GetForegroundWindow() -ne $handle) { exit 26 }
            if ((Get-BackupSearchQuery $field) -ceq $name) {
                $results = @(Find-BackupChatTarget $field.Region $name)
                if ($results.Count -eq 1) { return $results[0] }
                if ($results.Count -gt 1) { exit 34 }
            }
            Start-Sleep -Milliseconds 100
        } while ([DateTime]::UtcNow -lt $deadline)
        exit 34
    }

    function Get-ComposerCandidates {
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
        $editors
    }

    function Get-Composer {
        $editors = @(Get-ComposerCandidates)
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

    function Get-TargetRoute([string]$address) {
        if ($request.create -and $address -cmatch '\A(?i:https://chatgpt\.com)(?<root>/g/g-p-[A-Za-z0-9-]+)(?:/project)?/?(?:\?[^#\s]*)?(?:#[^\s]*)?\z') {
            return "$($Matches['root'])/project"
        }
        return Get-ChatRoute $address
    }

    $stage = 'route'
    function Get-RouteDocuments {
        $visibleWindow = Get-ChatWindow
        if (-not $visibleWindow -or [IntPtr]$visibleWindow.Current.NativeWindowHandle -ne $handle) {
            throw 'One matching native ChatGPT window must stay visible.'
        }
        foreach ($document in $visibleWindow.FindAll($descendants, $documentCondition)) {
            if ($document.Current.IsOffscreen) { continue }
            $value = Get-Pattern $document $valuePattern
            if ($value -and (Get-TargetRoute $value.Current.Value)) {
                $document
            }
        }
    }

    function Get-ActiveDocument {
        $candidates = @(Get-RouteDocuments)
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

    $expectedRoute = Get-TargetRoute $request.conversation_url
    if (-not $expectedRoute) { exit 14 }
    function Get-VerifiedDocument {
        $active = Get-ActiveDocument
        if ((Get-TargetRoute (Get-Pattern $active $valuePattern).Current.Value) -cne $expectedRoute) {
            throw 'The active conversation route does not match.'
        }
        return $active
    }

    function Get-BackupNavigationBlocker([string]$previous, [string]$expected, [string[]]$routes) {
        if ($routes.Count -ne 1) { return 30 }
        if ($routes[0] -ceq $previous) { return 31 }
        $expectedChat = $expected -replace '^.*/c/', ''
        if ($routes[0] -ceq "/c/$expectedChat") { return 32 }
        return 29
    }

    if ($request.inspect) {
        [void](Get-VerifiedDocument)
        exit 0
    }
    if ($request.check_limit) {
        $active = Get-VerifiedDocument
        $banner = @(
            "You've reached the maximum length for this conversation, but you can keep talking by starting a new chat.",
            ("You{0}ve reached the maximum length for this conversation, but you can keep talking by starting a new chat." -f [char]0x2019)
        )
        if (@(Find-Named $active $banner @('ControlType.Text', 'ControlType.Group')).Count -gt 0) { exit 17 }
        exit 0
    }

    function Get-VisibleProjectEditors {
        $editCondition = [System.Windows.Automation.PropertyCondition]::new(
            $typeProperty, [System.Windows.Automation.ControlType]::Edit)
        $condition = [System.Windows.Automation.OrCondition]::new($editCondition, $documentCondition)
        $window.FindAll($descendants, $condition) | Where-Object {
            -not $_.Current.IsOffscreen -and $_.Current.IsEnabled
        }
    }

    function Get-ProjectLandingComposer([string]$knownEditorId = '') {
        # Only used after navigating directly from the verified outgoing conversation.
        $script:projectComposerBlocker = 20
        if ([AutoDevWindow]::GetForegroundWindow() -ne $handle) { return }
        $routeDocuments = @(Get-RouteDocuments)
        if ($routeDocuments.Count -gt 1) {
            $script:projectComposerBlocker = 21
            return
        }
        if ($routeDocuments.Count -eq 1 -and
            (Get-TargetRoute (Get-Pattern $routeDocuments[0] $valuePattern).Current.Value) -cne $expectedRoute) {
            $script:projectComposerBlocker = 22
            return
        }
        $name = [string]$request.project_name
        if (-not $name) { return }
        $label = "New chat in $name"
        $visibleEditors = @(Get-VisibleProjectEditors)
        $scopedEditors = @($visibleEditors | Where-Object {
            $_.Current.Name -ceq $label -or $_.Current.HelpText -ceq $label
        })
        if ($scopedEditors.Count -eq 1) { return $scopedEditors[0] }
        if ($scopedEditors.Count -gt 1) {
            $script:projectComposerBlocker = 23
            return
        }
        if ($knownEditorId) {
            $previous = @($visibleEditors | Where-Object { ($_.GetRuntimeId() -join ':') -ceq $knownEditorId })
            if ($previous.Count -eq 1) { return $previous[0] }
            return
        }

        $script:projectComposerBlocker = if ($visibleEditors.Count) { 24 } else { 25 }
        $headings = @(Find-Named $window @($name) @('ControlType.Text', 'ControlType.Header', 'ControlType.Group'))
        $markers = @(Find-Named $window @($label) @('ControlType.Text', 'ControlType.Group'))
        if ($headings.Count -eq 0 -or $markers.Count -eq 0) { return }
        $editors = @(Get-ComposerCandidates)
        if ($editors.Count -eq 1 -and $editors[0].Current.IsEnabled) { return $editors[0] }
    }

    $script:projectComposerBlocker = 20
    $landingEditor = $null
    try {
        $document = Get-VerifiedDocument
    } catch {
        if ($request.require_active) { exit 14 }
        $namedBackup = $request.conversation_name -and -not $request.create
        if ($namedBackup) {
            $projectPrefix = $expectedRoute -replace '/c/[^/]+$', ''
            $currentRoute = Get-ChatRoute (Get-Pattern (Get-ActiveDocument) $valuePattern).Current.Value
            if (-not $projectPrefix.StartsWith('/g/g-p-', [System.StringComparison]::Ordinal) -or
                -not $currentRoute -or
                -not $currentRoute.StartsWith("$projectPrefix/c/", [System.StringComparison]::Ordinal)) { exit 27 }
            # Saving or retrying from the dashboard briefly puts that window in front.
            if ([AutoDevWindow]::GetForegroundWindow() -ne $handle) {
                [void][AutoDevWindow]::SetForegroundWindow($handle)
            }
            $focusDeadline = [DateTime]::UtcNow.AddSeconds(6)
            while ([AutoDevWindow]::GetForegroundWindow() -ne $handle) {
                if ([DateTime]::UtcNow -ge $focusDeadline) { exit 26 }
                Start-Sleep -Milliseconds 100
            }
        }
        if ([AutoDevWindow]::GetForegroundWindow() -ne $handle) { exit 14 }
        $previousRoute = ''
        if ($request.conversation_name -and -not $request.create) {
            try {
                $previousRoute = Get-ChatRoute (Get-Pattern (Get-ActiveDocument) $valuePattern).Current.Value
            } catch {
                # The absence of a baseline only limits diagnostics after navigation.
            }
        }
        if ($request.create) {
            $active = Get-ActiveDocument
            if ((Get-TargetRoute (Get-Pattern $active $valuePattern).Current.Value) -cne
                (Get-ChatRoute $request.outgoing_url)) { exit 14 }
        }
        if ($namedBackup) {
            $targets = @(Find-BackupThroughSearch ([string]$request.conversation_name))
        } else {
            $linkCondition = [System.Windows.Automation.PropertyCondition]::new(
                $typeProperty, [System.Windows.Automation.ControlType]::Hyperlink)
            $targets = @(
                foreach ($link in $window.FindAll($descendants, $linkCondition)) {
                    if ($link.Current.IsOffscreen -or -not $link.Current.IsEnabled) { continue }
                    $value = Get-Pattern $link $valuePattern
                    if ($value -and (Get-TargetRoute $value.Current.Value) -ceq $expectedRoute) { $link }
                }
            )
        }
        if ($targets.Count -eq 0 -and $request.create -and $request.project_name) {
            $types = @('ControlType.Hyperlink', 'ControlType.Button', 'ControlType.TreeItem', 'ControlType.ListItem')
            $targets = @(Find-Named $window @([string]$request.project_name) $types |
                Where-Object { $_.Current.IsEnabled -and (Get-Pattern $_ $invokePattern) })
        }
        if ($targets.Count -ne 1) {
            if ($request.create) { exit 19 }
            if ($request.conversation_name) { exit 28 }
            exit 14
        }
        $navigate = Get-Pattern $targets[0] $invokePattern
        if ([AutoDevWindow]::GetForegroundWindow() -ne $handle) { exit 14 }
        if ($navigate) {
            $navigate.Invoke()
        } elseif ($namedBackup -and $targets[0].Current.IsKeyboardFocusable) {
            $resultId = $targets[0].GetRuntimeId() -join ':'
            if (-not $resultId) { exit 28 }
            $targets[0].SetFocus()
            $focused = [System.Windows.Automation.AutomationElement]::FocusedElement
            if ([AutoDevWindow]::GetForegroundWindow() -ne $handle -or -not $focused -or
                ($focused.GetRuntimeId() -join ':') -cne $resultId) { exit 28 }
            [System.Windows.Forms.SendKeys]::SendWait('{ENTER}')
        } elseif ($request.conversation_name -and -not $request.create) {
            $selection = Get-Pattern $targets[0] $selectionPattern
            if (-not $selection) { exit 28 }
            $selection.Select()
        } else {
            exit 14
        }
        $document = $null
        for ($attempt = 0; $attempt -lt 30; $attempt++) {
            if ([AutoDevWindow]::GetForegroundWindow() -ne $handle) { exit 14 }
            try {
                if ($request.create) {
                    $landingEditor = Get-ProjectLandingComposer
                    if ($landingEditor) { break }
                }
                $document = Get-VerifiedDocument
                break
            } catch {
                Start-Sleep -Milliseconds 100
            }
        }
        if (-not $document -and -not $landingEditor) {
            if ($request.create) { exit $script:projectComposerBlocker }
            if ($request.conversation_name) {
                $routes = @(foreach ($candidate in @(Get-RouteDocuments)) {
                    Get-ChatRoute (Get-Pattern $candidate $valuePattern).Current.Value
                })
                exit (Get-BackupNavigationBlocker $previousRoute $expectedRoute $routes)
            }
            exit 14
        }
    }

    if ($landingEditor) {
        $landingEditorId = $landingEditor.GetRuntimeId() -join ':'
        if (-not $landingEditorId) { exit 15 }
    } else {
        $documentId = $document.GetRuntimeId() -join ':'
        if (-not $documentId) { exit 14 }
    }
    $initialForeground = [AutoDevWindow]::GetForegroundWindow()
    function Assert-Target {
        $foreground = [AutoDevWindow]::GetForegroundWindow()
        if ($foreground -eq [IntPtr]::Zero -or ($foreground -ne $initialForeground -and $foreground -ne $handle)) {
            exit 10
        }
        if ($landingEditor) {
            $current = Get-ProjectLandingComposer $landingEditorId
            if (-not $current) { exit $script:projectComposerBlocker }
            if (($current.GetRuntimeId() -join ':') -cne $landingEditorId) { exit 15 }
        } elseif (((Get-VerifiedDocument).GetRuntimeId() -join ':') -cne $documentId) { exit 14 }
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
    $editor = if ($landingEditor) { $landingEditor } else { Get-Composer }
    $editorId = $editor.GetRuntimeId() -join ':'
    if (-not $editorId) { exit 15 }
    function Get-VerifiedComposerValue {
        $currentEditor = if ($landingEditor) { Get-ProjectLandingComposer $landingEditorId } else { Get-Composer }
        if (-not $currentEditor -or ($currentEditor.GetRuntimeId() -join ':') -cne $editorId) { exit 15 }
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
    if ($request.probe_project_composer) { exit 0 }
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
    if ($request.create) {
        $projectPath = $expectedRoute -replace '/project$', ''
        $outgoingRoute = Get-ChatRoute $request.outgoing_url
        for ($attempt = 0; $attempt -lt 40; $attempt++) {
            $foreground = [AutoDevWindow]::GetForegroundWindow()
            if ($foreground -eq [IntPtr]::Zero -or ($foreground -ne $initialForeground -and $foreground -ne $handle)) {
                exit 18
            }
            try {
                $newDocument = Get-ActiveDocument
                $route = Get-ChatRoute (Get-Pattern $newDocument $valuePattern).Current.Value
                if ($route -and -not $route.StartsWith("$projectPath/c/", [System.StringComparison]::Ordinal)) {
                    exit 18
                }
                if ($route -and $route -cne $outgoingRoute -and
                    @(Find-Named $newDocument @($expectedPrompt) @('ControlType.Text', 'ControlType.Group')).Count -gt 0) {
                    Write-Output "https://chatgpt.com$route"
                    exit 0
                }
            } catch {
                # A new conversation document may replace the project page.
            }
            Start-Sleep -Milliseconds 200
        }
        exit 18
    }
    exit 0
} catch {
    if ($invoking) { exit 5 }
    Write-Output "AUTODEV_STAGE:$stage"
    exit 4
}
