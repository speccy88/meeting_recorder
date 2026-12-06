#ifndef HostArch
  #define HostArch "x64"
#endif
[Setup]
AppId={{DE3F2E48-7EEE-4CBA-8CF6-21A24AFB5AEC}
AppName=Meeting Recorder
AppVersion=0.1.1
DefaultDirName={localappdata}\Meeting Recorder
PrivilegesRequired=lowest
ArchitecturesAllowed={#HostArch}
ArchitecturesInstallIn64BitMode={#HostArch}
DefaultGroupName=Meeting Recorder
OutputDir=..\dist
OutputBaseFilename=Meeting-Recorder-0.1.1-windows-{#HostArch}
Compression=lzma2
SolidCompression=yes
UninstallDisplayIcon={app}\meeting-recorder.exe

[Files]
Source: "..\dist\meeting-recorder\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{userprograms}\Meeting Recorder"; Filename: "{app}\meeting-recorder.exe"
