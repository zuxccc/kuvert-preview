; Compile-time only. !system emits no Python dependency or command into the installer.
; Expanded after MAINBINARYSRCPATH is defined, immediately before the main File directive.
!macro NSIS_HOOK_PREINSTALL
  !system '"$%EM_DESKTOP_PYTHON%" "$%EM_DESKTOP_CAPTURE_SCRIPT%" --source "${MAINBINARYSRCPATH}" --compiled "$%EM_DESKTOP_COMPILED_NATIVE%" --snapshot "$%EM_DESKTOP_NSIS_NATIVE%" --allowed-root "$%EM_DESKTOP_NATIVE_ROOT%" --report "$%EM_DESKTOP_NATIVE_REPORT%"' = 0
!macroend
