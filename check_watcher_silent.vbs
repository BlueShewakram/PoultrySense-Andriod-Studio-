' PoultrySense AI - one-shot watcher guard.
' If poultrysense_watcher.py is not running, start the hidden supervisor.
' This script exits immediately so it is safe to run from a 2-minute schedule.
Option Explicit

Dim fso, shell, base, pyw, watcher, supervisor, watcherRunning, supervisorRunning
Dim wmi, procs, proc, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
base = fso.GetParentFolderName(WScript.ScriptFullName)
pyw = base & "\poultrysense_ai\venv\Scripts\pythonw.exe"
watcher = base & "\poultrysense_watcher.py"
supervisor = base & "\start_watcher_silent.vbs"

If Not fso.FileExists(pyw) Then WScript.Quit 1
If Not fso.FileExists(watcher) Then WScript.Quit 1
If Not fso.FileExists(supervisor) Then WScript.Quit 1

watcherRunning = False
supervisorRunning = False
On Error Resume Next
Set wmi = GetObject("winmgmts:\\.\root\cimv2")
Set procs = wmi.ExecQuery("SELECT CommandLine FROM Win32_Process WHERE Name='python.exe' OR Name='pythonw.exe'")
For Each proc In procs
    cmd = LCase(CStr(proc.CommandLine))
    If InStr(cmd, "poultrysense_watcher.py") > 0 Then
        watcherRunning = True
        Exit For
    End If
Next
Set procs = wmi.ExecQuery("SELECT CommandLine FROM Win32_Process WHERE Name='wscript.exe'")
For Each proc In procs
    cmd = LCase(CStr(proc.CommandLine))
    If InStr(cmd, "start_watcher_silent.vbs") > 0 Then
        supervisorRunning = True
        Exit For
    End If
Next
On Error GoTo 0

' A live supervisor restarts a dead watcher by itself. Only start a new
' supervisor when neither the watcher nor a supervisor is running.
If (Not watcherRunning) And (Not supervisorRunning) Then
    Set shell = CreateObject("WScript.Shell")
    shell.CurrentDirectory = base
    On Error Resume Next
    shell.Run "wscript.exe """ & supervisor & """", 0, False
    On Error GoTo 0
End If
