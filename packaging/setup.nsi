Unicode true
!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "x64.nsh"
!include "FileFunc.nsh"
!include "Win\COM.nsh"
; Keep legacy paths and ownership identifiers for upgrades and uninstall.
!define ARP "Software\Microsoft\Windows\CurrentVersion\Uninstall\GeminiDockEnhanced"
!define MENU "$SMPROGRAMS\GeminiDock Enhanced"
Name "GeminiDock-Windows"
VIProductVersion "0.8.1.0"
VIAddVersionKey "ProductName" "GeminiDock-Windows"
VIAddVersionKey "ProductVersion" "0.8.1-preview"
VIAddVersionKey "FileVersion" "0.8.1-preview"
VIAddVersionKey "FileDescription" "GeminiDock-Windows Setup (x64)"
VIAddVersionKey "LegalCopyright" "Copyright 2026 GeminiDock contributors"
OutFile "${OUTPUT}"
InstallDir "$LOCALAPPDATA\Programs\GeminiDock-Enhanced"
RequestExecutionLevel user
SetCompressor /SOLID lzma
ShowInstDetails show
ShowUninstDetails show
!define MUI_ABORTWARNING
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "${PAYLOAD}\LICENSE"
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_COMPONENTS
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"
!insertmacro MUI_LANGUAGE "English"
Var HadPrevious
Var OptionalFailed
Var PrevApp
Var PrevUninstaller
Var FailedApp
Var KeepRoot
Var Owned
Var Mutex
Var SawRegistration
Var VerifyPath
Var VerifyExpected
Var VerifyResult

; Reject existing NTFS reparse points (not an OS isolation/TOCTOU proof).
!macro GuardExisting Path Failure
  System::Call 'kernel32::GetFileAttributesW(w "${Path}") i .r3 ?e'
  Pop $4
  StrCmp $3 -1 0 +4
  StrCmp $4 2 +5
  StrCmp $4 3 +4
  Goto ${Failure}
  IntOp $3 $3 & 0x400
  StrCmp $3 0 +1 ${Failure}
!macroend
!macro RequireAbsent Path Failure
  System::Call 'kernel32::GetFileAttributesW(w "${Path}") i .r3 ?e'
  Pop $4
  StrCmp $3 -1 0 ${Failure}
  StrCmp $4 2 +2
  StrCmp $4 3 +1 ${Failure}
!macroend

!macro LockLifecycle Failed
  System::Call 'kernel32::CreateMutexW(p0,i0,w "Local\GeminiDockEnhanced-Lifecycle-v1") p .s ?e'
  Pop $4
  Pop $Mutex
  StrCmp $Mutex 0 ${Failed}
  StrCmp $4 183 ${Failed}
!macroend

; Look up links WITHOUT resolving, launching or saving them. Preserve a foreign
; link even if its filename happens to match. No shell/PowerShell dependency.
!macro CheckLink Path Target Failure
  !insertmacro GuardExisting "${Path}" ${Failure}
  StrCpy $5 0
  StrCpy $6 0
  StrCpy $9 1
  !insertmacro ComHlpr_CreateInProcInstance ${CLSID_ShellLink} ${IID_IShellLink} r5 ".r7"
  ${If} $7 == 0
  ${AndIf} $5 P<> 0
    ${IUnknown::QueryInterface} $5 '("${IID_IPersistFile}",.r6).r7'
    ${If} $7 == 0
    ${AndIf} $6 P<> 0
      ${IPersistFile::Load} $6 '("${Path}",0).r7'
      ${If} $7 == 0
        ${IShellLink::GetPath} $5 '(.r8,${NSIS_MAX_STRLEN},0,4).r7'
        ${If} $7 == 0
        ${AndIf} $8 == "${Target}"
          ${IShellLink::GetArguments} $5 '(.r8,${NSIS_MAX_STRLEN}).r7'
          ${If} $7 == 0
          ${AndIf} $8 == ""
            StrCpy $9 0
          ${EndIf}
        ${EndIf}
      ${EndIf}
    ${EndIf}
  ${EndIf}
  !insertmacro ComHlpr_SafeRelease $6
  !insertmacro ComHlpr_SafeRelease $5
  StrCmp $9 0 +1 ${Failure}
!macroend

!macro LinkGuard Path Target Failure
  !insertmacro GuardExisting "${Path}" ${Failure}
  ${If} ${FileExists} "${Path}"
    !insertmacro CheckLink "${Path}" "${Target}" ${Failure}
  ${EndIf}
!macroend

!macro EnsureLink Path Target
  !insertmacro LinkGuard "${Path}" "${Target}" regfailed
  ${IfNot} ${FileExists} "${Path}"
    ClearErrors
    CreateShortcut "${Path}" "${Target}"
    IfErrors regfailed
  ${EndIf}
  !insertmacro CheckLink "${Path}" "${Target}" regfailed
!macroend

!macro RegStrChecked Name Value
  ClearErrors
  WriteRegStr HKCU "${ARP}" "${Name}" '${Value}'
  IfErrors regfailed
  ClearErrors
  ReadRegStr $1 HKCU "${ARP}" "${Name}"
  IfErrors regfailed
  StrCmp $1 '${Value}' +1 regfailed
!macroend

!macro CheckStatus Failure
  ; Do not truncate/delete a user-modified status file. This is ASCII output
  ; from either the legacy installer or this revision, not arbitrary text.
  !insertmacro GuardExisting "$INSTDIR\install-status.txt" ${Failure}
  ${If} ${FileExists} "$INSTDIR\install-status.txt"
    ClearErrors
    FileOpen $0 "$INSTDIR\install-status.txt" r
    IfErrors ${Failure}
    StrCpy $8 0
    FileRead $0 $1
    ${If} $1 != "GeminiDock-Windows 0.8.1-preview$\r$\n"
    ${AndIf} $1 != "GeminiDock-Windows 0.7.5-alpha$\r$\n"
    ${AndIf} $1 != "GeminiDock Enhanced 0.7.4$\r$\n"
    ${AndIf} $1 != "GeminiDock Enhanced 0.7.3$\r$\n"
    ${AndIf} $1 != "GeminiDock Enhanced 0.7.2$\r$\n"
    ${AndIf} $1 != "GeminiDock Enhanced 0.7.1$\r$\n"
      StrCpy $8 1
    ${EndIf}
    FileRead $0 $1
    ${If} $1 != "Core copied, CLI version check succeeded.$\r$\n"
      StrCpy $8 1
    ${EndIf}
    FileRead $0 $1
    ${If} $1 != "Optional/diagnostic failure flag: 0$\r$\n"
    ${AndIf} $1 != "Optional/diagnostic failure flag: 1$\r$\n"
      StrCpy $8 1
    ${EndIf}
    FileRead $0 $1
    ${If} $1 != "No live Gemini test performed.$\r$\n"
      StrCpy $8 1
    ${EndIf}
    ClearErrors
    FileReadByte $0 $1
    ${IfNot} ${Errors}
      StrCpy $8 1
    ${EndIf}
    FileClose $0
    ClearErrors ; EOF above is expected and must not poison the next file check
    StrCmp $8 0 +1 ${Failure}
  ${EndIf}
!macroend

; Allocate a free pair of snapshot names. Existing objects are never opened
; or removed; only "not found"/"path not found" means an available name.
!macro SelectSlot Stem Out Companion Failure
  StrCpy $0 0
  ${Do}
    IntOp $0 $0 + 1
    IntCmp $0 4096 0 0 ${Failure}
    StrCpy ${Out} "$INSTDIR\app.${Stem}.$0"
    System::Call 'kernel32::GetFileAttributesW(w "${Out}") i .r3 ?e'
    Pop $4
    ${If} $3 == -1
      StrCmp $4 2 +2
      StrCmp $4 3 +1 ${Failure}
      StrCpy ${Companion} "$INSTDIR\Uninstall.${Stem}.$0.exe"
      System::Call 'kernel32::GetFileAttributesW(w "${Companion}") i .r3 ?e'
      Pop $4
      ${If} $3 == -1
        StrCmp $4 2 +2
        StrCmp $4 3 +1 ${Failure}
        ${ExitDo}
      ${EndIf}
    ${EndIf}
  ${Loop}
!macroend

; Optional numeric diagnostics for unattended setup. No paths or account data.
Var SetupPhase
!macro FailSetup Default
  SetErrorLevel ${Default}
  ReadEnvStr $R9 "GDE_SETUP_DIAGNOSTICS"
  StrCmp $R9 "1" 0 +2
  SetErrorLevel $SetupPhase
!macroend

Function .onInit
  SetShellVarContext current
  SetRegView 64
  ${IfNot} ${RunningX64}
    MessageBox MB_ICONSTOP "本安装包仅包含 Windows x64 Python 运行时。"
    Abort
  ${EndIf}
  StrCpy $SetupPhase 20
  !insertmacro LockLifecycle busy
  StrCpy $SawRegistration 0
  StrCpy $Owned 0
  StrCpy $HadPrevious 0
  StrCpy $OptionalFailed 0
  Return
  busy:
  !insertmacro FailSetup 2
  Abort
FunctionEnd

; Reject arbitrary non-empty directories rather than overwriting user files.
Function VerifyRoot
  StrCpy $SetupPhase 21
  ; A pre-existing ARP key without our exact location is a conflict.
  System::Call 'advapi32::RegOpenKeyExW(p 0x80000001,w "${ARP}",i 0,i 0x20119,*p.r8)i.r9'
  StrCmp $9 2 rootcheck
  StrCmp $9 0 +1 refuse
  StrCpy $SawRegistration 1
  System::Call 'advapi32::RegCloseKey(p r8)'
  ClearErrors
  ReadRegStr $2 HKCU "${ARP}" "InstallLocation"
  IfErrors refuse
  StrCmp $2 $INSTDIR rootcheck refuse
  rootcheck:
  StrCpy $SetupPhase 22
  ; NSIS GetFullPathName can return an empty string for a new destination.
  ; Win32 canonicalizes the absolute spelling without requiring the leaf to exist.
  ; Keep the ancestor and reparse checks below independent of this comparison.
  System::Call 'kernel32::GetFullPathNameW(w "$INSTDIR",i ${NSIS_MAX_STRLEN},w .r1,p0)i.r2'
  StrCmp $2 0 refuse
  IntCmp $2 ${NSIS_MAX_STRLEN} refuse +1 refuse
  StrCmp $INSTDIR $1 +1 refuse
  StrCpy $SetupPhase 23
  ${GetParent} $INSTDIR $1
  StrCmp $1 "" refuse
  StrCpy $0 $INSTDIR 2
  StrCmp $0 "\\" refuse
  StrCpy $0 $INSTDIR
  rootwalk:
    StrCpy $SetupPhase 24
    !insertmacro GuardExisting "$0" refuse
    ${GetParent} $0 $1
    StrCmp $1 "" rootwalkdone
    StrCmp $0 $1 rootwalkdone
    StrCpy $0 $1
    Goto rootwalk
  rootwalkdone:
  StrCpy $SetupPhase 25
  !insertmacro GuardExisting "$INSTDIR\.gde-owned-v1" refuse
  !insertmacro GuardExisting "$INSTDIR\app" refuse
  !insertmacro GuardExisting "$INSTDIR\bin" refuse
  !insertmacro GuardExisting "$INSTDIR\Uninstall.exe" refuse
  StrCpy $SetupPhase 26
  !insertmacro CheckStatus refuse
  !insertmacro GuardExisting "$INSTDIR\app\.gde-payload-v1" refuse
  IfFileExists "$INSTDIR\.gde-owned-v1" owned checkempty
  owned:
    StrCpy $SetupPhase 27
    FileOpen $0 "$INSTDIR\.gde-owned-v1" r
    IfErrors refuse
    FileRead $0 $1
    FileClose $0
    StrCmp $1 "GEMINIDOCK-ENHANCED-OWNED-v1" +1 refuse
    StrCpy $Owned 1
    Goto ok
  checkempty:
    StrCpy $SetupPhase 28
    StrCmp $SawRegistration 1 refuse
    StrCpy $SetupPhase 29
    ; Absence of the folder is OK; inability to enumerate an existing folder isn't.
    System::Call 'kernel32::GetFileAttributesW(w "$INSTDIR") i .r3 ?e'
    Pop $4
    ${If} $3 == -1
      StrCmp $4 2 ok
      StrCmp $4 3 ok refuse
    ${EndIf}
    ClearErrors
    StrCpy $SetupPhase 30
    FindFirst $0 $1 "$INSTDIR\*.*"
    IfErrors refuse
  next:
    StrCmp $1 "" closeok
    StrCmp $1 "." advance
    StrCmp $1 ".." advance
    FindClose $0
    Goto refuse
  advance:
    ClearErrors
    FindNext $0 $1
    IfErrors closeok
    Goto next
  closeok:
    FindClose $0
  ok:
    Return
  refuse:
    !insertmacro FailSetup 2
    MessageBox MB_ICONSTOP "安装位置或现有登记无法确认。请选择独立目录或先修复旧安装。" /SD IDOK
    Abort
FunctionEnd

Section "核心程序（内置 x64 Python，必选）" Core
  SectionIn RO
  Call VerifyRoot
  StrCpy $SetupPhase 31
  !insertmacro SelectSlot previous $PrevApp $PrevUninstaller refusebackup
  StrCpy $SetupPhase 32
  !insertmacro SelectSlot failed $FailedApp $R1 refusebackup
  StrCpy $SetupPhase 33
  InitPluginsDir
  ClearErrors
  SetOutPath "$INSTDIR"
  IfErrors refusebackup
  ${If} $Owned == 0
    StrCpy $SetupPhase 34
    ; Claim only the empty root validated above. Keep this marker through
    ; every error, including a first-install rollback with diagnostic remnants.
    !insertmacro RequireAbsent "$INSTDIR\.gde-owned-v1" refusebackup
    ClearErrors
    StrCpy $SetupPhase 35
    FileOpen $0 "$INSTDIR\.gde-owned-v1" w
    IfErrors refusebackup
    FileWrite $0 "GEMINIDOCK-ENHANCED-OWNED-v1"
    FileClose $0
    IfErrors refusebackup
    ClearErrors
    FileOpen $0 "$INSTDIR\.gde-owned-v1" r
    IfErrors refusebackup
    FileRead $0 $1
    FileClose $0
    StrCmp $1 "GEMINIDOCK-ENHANCED-OWNED-v1" 0 refusebackup
  ${EndIf}
    StrCpy $SetupPhase 36
  SetOutPath "$PLUGINSDIR"
  System::Call 'kernel32::GetFileAttributesW(w "$INSTDIR\app") i .r3'
  StrCmp $3 -1 extract
    StrCmp $Owned 1 0 refusebackup
    StrCpy $SetupPhase 37
    FileOpen $0 "$INSTDIR\app\.gde-payload-v1" r
    IfErrors refusebackup
    FileRead $0 $1
    FileClose $0
    StrCmp $1 "GEMINIDOCK-ENHANCED-PAYLOAD-v1" 0 refusebackup
    StrCpy $SetupPhase 38
    ; Silent upgrades require separate, explicit /ALLOWUPGRADE.
    IfSilent 0 upgradeprompt
    ${GetParameters} $7
    ClearErrors
    ${GetOptions} $7 "/ALLOWUPGRADE" $8
    IfErrors refusebackup
    Goto archiveold
    upgradeprompt:
    MessageBox MB_YESNO|MB_DEFBUTTON2 "升级将保留完整旧 app 至 $PrevApp。关闭相关程序后是否继续？" /SD IDNO IDNO refusebackup
    archiveold:
    !insertmacro RequireAbsent "$PrevApp" refusebackup
    ClearErrors
    StrCpy $SetupPhase 39
    Rename "$INSTDIR\app" "$PrevApp"
    IfErrors refusebackup
    StrCpy $HadPrevious 1
  extract:
    !insertmacro RequireAbsent "$INSTDIR\app" rollbackunknown
    ClearErrors
    SetOutPath "$INSTDIR\app"
    IfErrors rollback
    File /r "${PAYLOAD}\*"
    IfErrors rollback
    SetOutPath "$PLUGINSDIR"
    IfFileExists "$INSTDIR\app\runtime\python.exe" 0 rollback
    ClearErrors
    ExecWait '"$INSTDIR\app\runtime\python.exe" -B -X utf8 "$INSTDIR\app\geminidock.py" version' $0
    IfErrors rollback
    StrCmp $0 "0" 0 rollback
    ; Registration is a repairable checkpoint, not an atomic Windows transaction.
    ; Do not overwrite a pre-existing uninstaller; preserve it alongside snapshots.
    IfFileExists "$INSTDIR\Uninstall.exe" 0 writeun
      StrCmp $Owned 1 0 regfailed
      !insertmacro RequireAbsent "$PrevUninstaller" regfailed
      ClearErrors
      Rename "$INSTDIR\Uninstall.exe" "$PrevUninstaller"
      IfErrors regfailed
    writeun:
    ClearErrors
    StrCpy $SetupPhase 40
    WriteUninstaller "$INSTDIR\Uninstall.exe"
    IfErrors regfailed
    IfFileExists "$INSTDIR\Uninstall.exe" +1 regfailed
    ClearErrors
    FileOpen $0 "$INSTDIR\Uninstall.exe" r
    IfErrors regfailed
    FileReadByte $0 $1
    FileReadByte $0 $2
    FileClose $0
    IfErrors regfailed
    StrCmp $1 77 +1 regfailed
    StrCmp $2 90 +1 regfailed
    StrCpy $SetupPhase 41
    !insertmacro RegStrChecked "InstallLocation" "$INSTDIR"
    !insertmacro RegStrChecked "DisplayName" "GeminiDock-Windows"
    !insertmacro RegStrChecked "DisplayVersion" "0.8.1-preview"
    !insertmacro RegStrChecked "UninstallString" '$\"$INSTDIR\Uninstall.exe$\"'
    ClearErrors
    WriteRegDWORD HKCU "${ARP}" "NoModify" 1
    IfErrors regfailed
    ReadRegDWORD $1 HKCU "${ARP}" "NoModify"
    IfErrors regfailed
    StrCmp $1 1 +1 regfailed
    StrCpy $SetupPhase 42
    !insertmacro GuardExisting "$SMPROGRAMS" regfailed
    !insertmacro GuardExisting "${MENU}" regfailed
    ClearErrors
    CreateDirectory "${MENU}"
    IfErrors regfailed
    StrCpy $SetupPhase 43
    !insertmacro EnsureLink "${MENU}\卸载.lnk" "$INSTDIR\Uninstall.exe"
    StrCpy $SetupPhase 44
    !insertmacro EnsureLink "${MENU}\安装目录.lnk" "$INSTDIR\app"
    StrCpy $SetupPhase 45
    !insertmacro EnsureLink "${MENU}\GeminiDock-Windows.lnk" "$INSTDIR\app\Start.cmd"
    Goto success
  regfailed:
    !insertmacro FailSetup 3
    DetailPrint "注册未完成；未运行可选集成。保留归属标记、新 app 及已存在的备份。请关闭程序、解决写入或快捷方式冲突，再在相同位置重装。"
    MessageBox MB_ICONSTOP "安装登记未完成。保留现有文件；请检查卸载程序、当前用户注册表和开始菜单写权限或同名快捷方式，再运行本安装包修复。切勿直接执行备份的卸载程序。" /SD IDOK
    Abort
  refusebackup:
    !insertmacro FailSetup 2
    MessageBox MB_ICONSTOP "无法安全升级：归属、备份空位、升级授权或文件占用检查未通过。现有备份不覆盖。" /SD IDOK
    Abort
  rollback:
    SetOutPath "$PLUGINSDIR"
    !insertmacro RequireAbsent "$FailedApp" rollbackunknown
    ${If} ${FileExists} "$INSTDIR\app\."
      ClearErrors
      Rename "$INSTDIR\app" "$FailedApp"
      IfErrors rollbackunknown
    ${EndIf}
    StrCmp $HadPrevious "1" 0 rollbackdone
      !insertmacro RequireAbsent "$INSTDIR\app" rollbackunknown
      ClearErrors
      Rename "$PrevApp" "$INSTDIR\app"
      IfErrors rollbackunknown
  rollbackdone:
    SetErrorLevel 4
    MessageBox MB_ICONSTOP "安装自检失败；旧 app（如有）已恢复，部分新文件（如有）在 $FailedApp。未进行安装登记或宿主配置。" /SD IDOK
    Abort
  rollbackunknown:
    SetErrorLevel 4
    MessageBox MB_ICONSTOP "无法确认回滚。请保留安装目录及 $PrevApp、$FailedApp，关闭程序后人工恢复。未开始本次安装登记。" /SD IDOK
    Abort
  success:
SectionEnd

; Explicit optional choices only. The Python tooling verifies ownership, backups,
; TOML/JSON, transaction rollback. No provider is started and no runtime download.
!macro OPTIONAL_AGENT KEY
  StrCpy $0 -1
  ClearErrors
  ExecWait '"$INSTDIR\app\runtime\python.exe" -B -X utf8 "$INSTDIR\app\install.py" --prefix "$INSTDIR\bin" --agent ${KEY}' $0
  ${If} ${Errors}
  ${OrIf} $0 != 0
    DetailPrint "${KEY} 注册失败或存在冲突。主程序仍可用；请关闭宿主后使用 repair/config。"
    StrCpy $OptionalFailed 1
  ${EndIf}
!macroend
Section /o "配置当前用户 PATH" PathChoice
  StrCpy $0 -1
  ClearErrors
  ExecWait '"$INSTDIR\app\runtime\python.exe" -B -X utf8 "$INSTDIR\app\install.py" --prefix "$INSTDIR\bin" --add-path' $0
  ${If} ${Errors}
  ${OrIf} $0 != 0
    DetailPrint "PATH 配置未成功；可直接使用 app\geminidock.cmd。"
    StrCpy $OptionalFailed 1
  ${EndIf}
SectionEnd
Section /o "注册 Codex MCP（关闭 Codex 后选择）" Codex
  !insertmacro OPTIONAL_AGENT codex
SectionEnd
Section /o "注册 Claude Code MCP（关闭 Claude 后选择）" Claude
  !insertmacro OPTIONAL_AGENT claude
SectionEnd
Section /o "注册 Cursor MCP（关闭 Cursor 后选择）" Cursor
  !insertmacro OPTIONAL_AGENT cursor
SectionEnd
Section /o "注册 Antigravity MCP（关闭 Antigravity 后选择）" Anti
  !insertmacro OPTIONAL_AGENT antigravity
SectionEnd
Section -PostCheck
  StrCpy $0 -1
  ClearErrors
  ExecWait '"$INSTDIR\app\runtime\python.exe" -B -X utf8 "$INSTDIR\app\geminidock.py" doctor --skip-check' $0
  ${If} ${Errors}
  ${OrIf} $0 != 0
    DetailPrint "基础诊断未通过；运行 geminidock doctor 检查。未启动 Gemini。"
    StrCpy $OptionalFailed 1
  ${EndIf}
  !insertmacro CheckStatus statusfailed
  ClearErrors
  FileOpen $1 "$PLUGINSDIR\install-status.txt" w
  IfErrors statusfailed
  FileWrite $1 "GeminiDock-Windows 0.8.1-preview$\r$\nCore copied, CLI version check succeeded.$\r$\nOptional/diagnostic failure flag: $OptionalFailed$\r$\nNo live Gemini test performed.$\r$\n"
  FileClose $1
  IfErrors statusfailed
  ; Replace the directory entry rather than truncate a possible hardlink.
  System::Call 'kernel32::MoveFileExW(w "$PLUGINSDIR\install-status.txt",w "$INSTDIR\install-status.txt",i3)i.r0'
  StrCmp $0 0 statusfailed statusdone
  statusfailed:
  StrCpy $OptionalFailed 1
  DetailPrint "安装状态文件未写入；请检查安装详情。"
  statusdone:
  ${If} $OptionalFailed == 1
    MessageBox MB_ICONEXCLAMATION "主程序已复制，但至少一项可选集成或诊断未完成。请查看安装详情。" /SD IDOK
  ${EndIf}
SectionEnd

 ; SHA-256 uses Windows' standard CryptoAPI; no certificate, signatures,
; Authenticode, anti-tamper or same-principal isolation are claimed here.
Function un.VerifyHash
  StrCpy $VerifyResult "error"
  StrCpy $1 0 ; provider
  StrCpy $2 0 ; hash
  StrCpy $3 0 ; scratch buffer
  StrCpy $SetupPhase 70
  System::Call 'kernel32::CreateFileW(w "$VerifyPath",i 0x80000000,i1,p0,i3,i 0x08000000,p0)p.r0'
  StrCmp $0 -1 hashdone
  StrCpy $SetupPhase 71
  System::Call 'advapi32::CryptAcquireContextW(*p.r1,p0,p0,i24,i 0xF0000000)i.r4'
  StrCmp $4 0 hashcleanup
  StrCpy $SetupPhase 72
  System::Call 'advapi32::CryptCreateHash(p r1,i 0x800c,p0,i0,*p.r2)i.r4'
  StrCmp $4 0 hashcleanup
  StrCpy $SetupPhase 73
  System::Alloc 65536
  Pop $3
  StrCmp $3 0 hashcleanup
  hashread:
    StrCpy $SetupPhase 74
    System::Call 'kernel32::ReadFile(p r0,p r3,i65536,*i.r5,p0)i.r4'
    StrCmp $4 0 hashcleanup
    StrCmp $5 0 hashfinish
    StrCpy $SetupPhase 75
    System::Call 'advapi32::CryptHashData(p r2,p r3,i r5,i0)i.r4'
    StrCmp $4 0 hashcleanup hashread
  hashfinish:
    StrCpy $SetupPhase 76
    ; The read buffer is idle after EOF. Reserve its first 32 bytes for
    ; SHA-256 and the next DWORD for the in/out length required by Win32.
    IntOp $6 $3 + 32
    System::Call '*$6(i 32)'
    System::Call 'advapi32::CryptGetHashParam(p r2,i2,p r3,p r6,i0)i.r4'
    StrCmp $4 0 hashcleanup
    StrCpy $SetupPhase 80
    System::Call '*$6(i.r5)'
    StrCmp $5 32 +1 hashcleanup
    StrCpy $SetupPhase 77
    StrCpy $6 0
    StrCpy $7 ""
    hashhex:
      IntOp $8 $3 + $6
      System::Call '*$8(&i1.r9)'
      IntOp $9 $9 & 255
      IntFmt $9 "%02x" $9
      StrCpy $7 "$7$9"
      IntOp $6 $6 + 1
      IntCmp $6 32 hashcompare hashhex hashcleanup
    hashcompare:
      StrCpy $SetupPhase 78
      StrCmp $7 $VerifyExpected +1 hashcleanup
      StrCpy $SetupPhase 79
      StrCpy $VerifyResult "ok"
  hashcleanup:
    ${If} $3 != 0
      System::Free $3
    ${EndIf}
    ${If} $2 != 0
      System::Call 'advapi32::CryptDestroyHash(p r2)'
    ${EndIf}
    ${If} $1 != 0
      System::Call 'advapi32::CryptReleaseContext(p r1,i0)'
    ${EndIf}
    System::Call 'kernel32::CloseHandle(p r0)'
  hashdone:
FunctionEnd

Section "Uninstall"
  SetShellVarContext current
  SetRegView 64
  StrCpy $SetupPhase 50
  !insertmacro LockLifecycle unrefuse
  StrCpy $0 $INSTDIR 2
  StrCmp $0 "\\" unrefuse
  StrCpy $0 $INSTDIR
  unrootwalk:
    !insertmacro GuardExisting "$0" unrefuse
    ${un.GetParent} $0 $1
    StrCmp $1 "" unrootwalkdone
    StrCmp $0 $1 unrootwalkdone
    StrCpy $0 $1
    Goto unrootwalk
  unrootwalkdone:
  !insertmacro GuardExisting "$INSTDIR\.gde-owned-v1" unrefuse
  !insertmacro GuardExisting "$INSTDIR\app" unrefuse
  !insertmacro GuardExisting "$INSTDIR\bin" unrefuse
  !insertmacro GuardExisting "$INSTDIR\bin\geminidock.cmd" unrefuse
  !insertmacro GuardExisting "$INSTDIR\bin\gemini-app-run.cmd" unrefuse
  !insertmacro GuardExisting "$INSTDIR\bin\gd-launch.ps1" unrefuse
  StrCpy $SetupPhase 51
  !insertmacro CheckStatus unrefuse
  StrCpy $SetupPhase 52
  !include "${UNINSTALL_GUARDS}"
  StrCpy $SetupPhase 53
  FileOpen $0 "$INSTDIR\.gde-owned-v1" r
  IfErrors unrefuse
  FileRead $0 $1
  FileClose $0
  StrCmp $1 "GEMINIDOCK-ENHANCED-OWNED-v1" 0 unrefuse
  StrCpy $SetupPhase 54
  ReadRegStr $2 HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\GeminiDockEnhanced" "InstallLocation"
  StrCmp $2 $INSTDIR 0 unrefuse
  IfFileExists "$INSTDIR\app\runtime\python.exe" 0 unrefuse
  ; Preflight application hash/member inventory and shortcut ownership BEFORE
  ; removing configs, registry or files. No traversal of arbitrary user folders.
  StrCpy $SetupPhase 55
  !insertmacro GuardExisting "$SMPROGRAMS" unrefuse
  !insertmacro GuardExisting "${MENU}" unrefuse
  !insertmacro LinkGuard "${MENU}\卸载.lnk" "$INSTDIR\Uninstall.exe" unrefuse
  !insertmacro LinkGuard "${MENU}\安装目录.lnk" "$INSTDIR\app" unrefuse
  !insertmacro LinkGuard "${MENU}\GeminiDock-Windows.lnk" "$INSTDIR\app\Start.cmd" unrefuse
  ; Refuse an extended ARP key rather than orphaning/erasing third-party data.
  ClearErrors
  StrCpy $SetupPhase 56
  EnumRegKey $0 HKCU "${ARP}" 0
  StrCmp $0 "" +1 unrefuse
  StrCpy $1 0
  unregscan:
    ClearErrors
  StrCpy $SetupPhase 57
    EnumRegValue $0 HKCU "${ARP}" $1
    IfErrors unregscandone
    StrCmp $0 "InstallLocation" unregnext
    StrCmp $0 "DisplayName" unregnext
    StrCmp $0 "DisplayVersion" unregnext
    StrCmp $0 "UninstallString" unregnext
    StrCmp $0 "NoModify" unregnext unrefuse
  unregnext:
    IntOp $1 $1 + 1
    Goto unregscan
  unregscandone:
  StrCpy $SetupPhase 58
  !include "${PAYLOAD_CHECK}"
  StrCpy $SetupPhase 59
  InitPluginsDir
  SetOutPath "$PLUGINSDIR"
  ClearErrors
  ExecWait '"$INSTDIR\app\runtime\python.exe" -B -X utf8 "$INSTDIR\app\uninstall.py" --prefix "$INSTDIR\bin" --all' $0
  IfErrors unrefuse
  StrCmp $0 "0" 0 unrefuse
  StrCpy $SetupPhase 60
  !include "${UNINSTALL_LIST}"
  ; Known inventory deleted; retain root ownership until all critical milestones pass.
  ClearErrors
  StrCpy $SetupPhase 61
  Delete "$INSTDIR\app\.gde-payload-v1"
  IfErrors unrefuse
  ClearErrors
  RMDir "$INSTDIR\app"
  IfErrors unrestoremarker
  StrCpy $SetupPhase 62
  RMDir "$INSTDIR\bin" ; a nonempty bin is retained along with the root marker
  ${If} ${FileExists} "${MENU}\卸载.lnk"
    ClearErrors
    Delete "${MENU}\卸载.lnk"
    IfErrors unrefuse
  ${EndIf}
  ${If} ${FileExists} "${MENU}\GeminiDock-Windows.lnk"
    ClearErrors
    Delete "${MENU}\GeminiDock-Windows.lnk"
    IfErrors unrefuse
  ${EndIf}
  ${If} ${FileExists} "${MENU}\安装目录.lnk"
    ClearErrors
    Delete "${MENU}\安装目录.lnk"
    IfErrors unrefuse
  ${EndIf}
  RMDir "${MENU}" ; keep foreign links
  ${If} ${FileExists} "$INSTDIR\install-status.txt"
    ClearErrors
    Delete "$INSTDIR\install-status.txt"
    IfErrors unrefuse
  ${EndIf}
  ClearErrors
  StrCpy $SetupPhase 63
  DeleteRegValue HKCU "${ARP}" "DisplayName"
  DeleteRegValue HKCU "${ARP}" "DisplayVersion"
  DeleteRegValue HKCU "${ARP}" "UninstallString"
  DeleteRegValue HKCU "${ARP}" "NoModify"
  IfErrors unrefuse
  ClearErrors
  DeleteRegValue HKCU "${ARP}" "InstallLocation"
  IfErrors unrefuse
  DeleteRegKey /ifempty HKCU "${ARP}"
  ClearErrors
  StrCpy $SetupPhase 64
  Delete "$INSTDIR\Uninstall.exe"
  IfErrors unrefuse
  ; Archives, unknown files and directories survive. Keep the root marker
  ; with ANY residuals, so a future install can safely reuse the same root.
  StrCpy $KeepRoot 0
  ClearErrors
  FindFirst $0 $1 "$INSTDIR\*.*"
  IfErrors unrefuse
  ${Do}
    ${If} $1 != "."
    ${AndIf} $1 != ".."
    ${AndIf} $1 != ".gde-owned-v1"
      StrCpy $KeepRoot 1
      ${ExitDo}
    ${EndIf}
    ClearErrors
    FindNext $0 $1
    ${If} ${Errors}
      ${ExitDo}
    ${EndIf}
  ${Loop}
  FindClose $0
  ${If} $KeepRoot == 0
    ClearErrors
    Delete "$INSTDIR\.gde-owned-v1"
    IfErrors unrefuse
    RMDir "$INSTDIR"
    IfErrors unrestorebase
  ${Else}
    DetailPrint "已移除当前版本。保留备份或其他文件、目录及根归属标记；可在原位置重装。"
  ${EndIf}
  Goto undid
  unrestorebase:
    ; If an object arrived between the final scan and RMDir, do not orphan
    ; an otherwise owned residual. Never follow or overwrite a new marker.
    !insertmacro GuardExisting "$INSTDIR" unrefuse
    !insertmacro RequireAbsent "$INSTDIR\.gde-owned-v1" unrefuse
    ClearErrors
    FileOpen $0 "$INSTDIR\.gde-owned-v1" w
    IfErrors unrefuse
    FileWrite $0 "GEMINIDOCK-ENHANCED-OWNED-v1"
    FileClose $0
    Goto unrefuse
  unrestoremarker:
    ; A late file/handle prevented final RMDir. Re-mark the known app only if
    ; a new marker was not introduced. Keep ARP and control binary.
    !insertmacro GuardExisting "$INSTDIR\app" unrefuse
    !insertmacro RequireAbsent "$INSTDIR\app\.gde-payload-v1" unrefuse
    ClearErrors
    FileOpen $0 "$INSTDIR\app\.gde-payload-v1" w
    IfErrors unrefuse
    FileWrite $0 "GEMINIDOCK-ENHANCED-PAYLOAD-v1"
    FileClose $0
  unrefuse:
    !insertmacro FailSetup 5
    MessageBox MB_ICONSTOP "未完成卸载。未递归删除文件。请保留安装目录；先关闭相关程序，移走新增文件或通过原位置重装将旧 app 整体归档，再重试。" /SD IDOK
    Abort
  undid:
SectionEnd
