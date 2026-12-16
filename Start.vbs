Option Explicit
Dim shell, fso, folder, python, command
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
python = shell.ExpandEnvironmentStrings("%USERPROFILE%") & "\.dsh\automation\qq\.venv\Scripts\pythonw.exe"
If Not fso.FileExists(python) Then
  MsgBox "Local Python runtime not found. See README.md.", 48, "Chat Workbench"
  WScript.Quit 1
End If
shell.CurrentDirectory = folder
command = Chr(34) & python & Chr(34) & " -B -X utf8 " & Chr(34) & folder & "\app.py" & Chr(34) & " --open"
shell.Run command, 0, False
