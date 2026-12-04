Unicode true
!include "Sections.nsh"
Name "AutoDev Supervisor"
!ifndef RELEASE
!define RELEASE "development"
!endif
!ifndef OUTPUT
!define OUTPUT "AutoDev-Setup.exe"
!endif
OutFile "${OUTPUT}"
InstallDir "$LOCALAPPDATA\AutoDevSupervisor"
RequestExecutionLevel user
SetCompressor /SOLID lzma

Page directory
Page components
Page instfiles
UninstPage uninstConfirm
UninstPage instfiles

Section "AutoDev Supervisor"
  SectionIn RO
  SetShellVarContext current
  SetOutPath "$INSTDIR\versions\${RELEASE}\autodev"
  SetOverwrite off
  File /r /x __pycache__ /x "*.pyc" "..\autodev\*.*"
  !ifdef RUNTIME_DIRECTORY
    SetOutPath "$INSTDIR\versions\${RELEASE}\runtime"
    File /r "${RUNTIME_DIRECTORY}/*"
  !endif
  SetOutPath "$INSTDIR\versions\${RELEASE}"
  File "..\README.md"
  !ifdef RELEASE_METADATA
    File "${RELEASE_METADATA}"
  !endif
  !ifdef FIRST_RUN_SANDBOX
    File "${FIRST_RUN_SANDBOX}"
  !endif
  SetOutPath "$INSTDIR\versions\${RELEASE}\docs"
  File /r "..\docs\*.*"
  SetOutPath "$INSTDIR"
  SetOverwrite on
  File "AutoDev-Start.cmd"
  File "AutoDev-Start.ps1"
  File "Rollback-AutoDev.cmd"
  File "Rollback-AutoDev.ps1"
  IfErrors 0 +2
  Abort "AutoDev files could not be installed. The current version was kept."
  IfFileExists "$INSTDIR\current.txt" 0 stage
  FileOpen $0 "$INSTDIR\current.txt" r
  FileRead $0 $1
  FileClose $0
  StrCmp $1 "${RELEASE}" shortcuts
stage:
  ClearErrors
  FileOpen $0 "$INSTDIR\current.new" w
  FileWrite $0 "${RELEASE}"
  FileClose $0
  IfErrors activation_failed
  IfFileExists "$INSTDIR\current.txt" 0 activate
  Delete "$INSTDIR\current.old"
  ClearErrors
  Rename "$INSTDIR\current.txt" "$INSTDIR\current.old"
  IfErrors activation_failed
activate:
  ClearErrors
  Rename "$INSTDIR\current.new" "$INSTDIR\current.txt"
  IfErrors restore_pointer
  IfFileExists "$INSTDIR\current.old" 0 shortcuts
  Delete "$INSTDIR\previous.txt"
  Rename "$INSTDIR\current.old" "$INSTDIR\previous.txt"
  Goto shortcuts
restore_pointer:
  Rename "$INSTDIR\current.old" "$INSTDIR\current.txt"
activation_failed:
  Abort "AutoDev could not activate the new version."
shortcuts:
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  CreateDirectory "$SMPROGRAMS\AutoDev Supervisor"
  CreateShortcut "$DESKTOP\AutoDev Supervisor.lnk" "$INSTDIR\AutoDev-Start.cmd"
  CreateShortcut "$SMPROGRAMS\AutoDev Supervisor\AutoDev Supervisor.lnk" "$INSTDIR\AutoDev-Start.cmd"
  CreateShortcut "$SMPROGRAMS\AutoDev Supervisor\Roll back version.lnk" "$INSTDIR\Rollback-AutoDev.cmd"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\AutoDevSupervisor" "DisplayName" "AutoDev Supervisor"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\AutoDevSupervisor" "DisplayVersion" "${RELEASE}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\AutoDevSupervisor" "UninstallString" '"$INSTDIR\Uninstall.exe"'
SectionEnd

Section "Start AutoDev when I sign in" SEC_AUTOSTART
  SetShellVarContext current
  CreateShortcut "$SMSTARTUP\AutoDev Supervisor.lnk" "$INSTDIR\AutoDev-Start.cmd" "--sign-in"
SectionEnd

Function .onInit
  SetShellVarContext current
  IfFileExists "$INSTDIR\current.txt" 0 done
  IfFileExists "$SMSTARTUP\AutoDev Supervisor.lnk" done
  SectionSetFlags ${SEC_AUTOSTART} 0
done:
FunctionEnd

Function .onInstSuccess
  SectionGetFlags ${SEC_AUTOSTART} $0
  IntOp $0 $0 & ${SF_SELECTED}
  IntCmp $0 0 remove done done
remove:
  Delete "$SMSTARTUP\AutoDev Supervisor.lnk"
done:
FunctionEnd

Section "Uninstall"
  SetShellVarContext current
  Delete "$DESKTOP\AutoDev Supervisor.lnk"
  Delete "$SMSTARTUP\AutoDev Supervisor.lnk"
  Delete "$SMPROGRAMS\AutoDev Supervisor\*.lnk"
  RMDir "$SMPROGRAMS\AutoDev Supervisor"
  RMDir /r "$INSTDIR\versions"
  Delete "$INSTDIR\AutoDev-Start.cmd"
  Delete "$INSTDIR\AutoDev-Start.ps1"
  Delete "$INSTDIR\startup-verified.txt"
  Delete "$INSTDIR\startup-fallback.txt"
  Delete "$INSTDIR\failed-startup.txt"
  Delete "$INSTDIR\startup.lock"
  Delete "$INSTDIR\Rollback-AutoDev.cmd"
  Delete "$INSTDIR\Rollback-AutoDev.ps1"
  Delete "$INSTDIR\current.txt"
  Delete "$INSTDIR\previous.txt"
  Delete "$INSTDIR\current.old"
  Delete "$INSTDIR\current.new"
  Delete "$INSTDIR\Uninstall.exe"
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\AutoDevSupervisor"
SectionEnd
