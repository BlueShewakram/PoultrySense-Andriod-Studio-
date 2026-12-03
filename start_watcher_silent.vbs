' PoultrySense AI - hidden watcher supervisor.
' Starts poultrysense_watcher.py and restarts it automatically if it ever exits.
' Safe to run multiple times: the watcher uses a single-instance mutex.
Option Explicit

Dim fso, shell, base, pyw, watcher, running, wmi, procs, proc, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
base = fso.GetParentFolderName(WScript.ScriptFullName)
pyw = base & "\poultrysense_ai\venv\Scripts\pythonw.exe"
watcher = base & "\poultrysense_watcher.py"

If Not fso.FileExists(pyw) Then WScript.Quit 1
If Not fso.FileExists(watcher) Then WScript.Quit 1

Set shell = CreateObject("WScript.Shell")
shell.CurrentDirectory = base

Do
    running = False
    On Error Resume Next
    Set wmi = GetObject("winmgmts:\\.\root\cimv2")
    Set procs = wmi.ExecQuery("SELECT CommandLine FROM Win32_Process WHERE Name='python.exe' OR Name='pythonw.exe'")
    For Each proc In procs
        cmd = LCase(CStr(proc.CommandLine))
        If InStr(cmd, "poultrysense_watcher.py") > 0 Then
            running = True
            Exit For
        End If
    Next
    On Error GoTo 0

    If Not running Then
        On Error Resume Next
        shell.Run """" & pyw & """ """ & watcher & """", 0, False
        On Error GoTo 0
    End If

    WScript.Sleep 5000
Loop
