{ pkgs
, lib ? pkgs.lib
, qemu
, libguestfs
, ovmf
, swtpm
, msvc
, dotnet
, fixeds
}:

let
  writeLines = name: lines: pkgs.writeText name (lib.concatMapStrings (line: ''
    ${line}
  '') lines);

  pythonWinrm = pkgs.python3.withPackages (ps: [
    ps.pywinrm
    ps.requests-unixsocket2
  ]);

in rec {
  runPackerStep =
    { name
    , memory ? 4096
    , disk ? null # set to the previous step, null for initial step
    , diskSize ? "256G"
    , provisioners
    , extraMount ? null # path to mount (actually copy) into VM as drive D:
    , extraMountIn ? true # whether to copy data into VM
    , extraMountOut ? true # whether to copy data out of VM
    , extraMountSize ? "32G"
    , cdromIsos ? []
    , floppyDirectory ? null
    , beforeScript ? ""
    , afterScript ? ''
        mkdir $out
        mv build/packer-qemu $out/image.qcow2
        mv VARS.fd tpm $out/
      ''
    , outputHash ? null
    , outputHashAlgo ? "sha256"
    , headless ? true # set to false to run VM with UI for debugging
    , meta ? null
    , impure ? false
    }: let
    guestfishCmd = ''
      guestfish \
        disk-create extraMount.qcow2 qcow2 ${extraMountSize} : \
        add extraMount.qcow2 format:qcow2 label:extraMount : \
        run : \
        part-disk /dev/disk/guestfs/extraMount mbr : \
        part-set-mbr-id /dev/disk/guestfs/extraMount 1 07 : \
        mkfs ntfs /dev/disk/guestfs/extraMount1'';
    extraMountArg = lib.escapeShellArg extraMount;
  in pkgs.runCommand name (
    {
      nativeBuildInputs = [
        qemu
        libguestfs
        pythonWinrm
        swtpm
      ];
      requiredSystemFeatures = ["kvm"];
    }
    // lib.optionalAttrs (outputHash != null) {
      inherit outputHash outputHashAlgo;
    }
    // lib.optionalAttrs (meta != null) {
      inherit meta;
    }
    // lib.optionalAttrs impure {
      __impure = true;
    }
  ) ''
    export HOME="$(mktemp -d)" # fix guestfish warning
    echo 'Executing beforeScript...'
    ${beforeScript}
    ${if extraMount != null && extraMountIn then ''
      echo 'Copying extra mount data in...'
      tar -C ${extraMountArg} -c --dereference . | ${guestfishCmd} : \
        mount /dev/disk/guestfs/extraMount1 / : \
        mkdir /${extraMountArg} : \
        tar-in - /${extraMountArg}
      rm -r ${extraMountArg}
    '' else ''
      echo 'Creating extra mount...'
      ${guestfishCmd}
    ''}
    echo 'Starting swtpm...'
    if [ ! -d tpm ]
    then
      ${if disk != null
        then "cp -r --no-preserve=mode ${disk}/tpm tpm"
        else "mkdir tpm"
      }
    fi
    swtpm socket --tpm2 --tpmstate dir=tpm --ctrl type=unixio,path=tpm.sock --daemon --terminate
    echo 'Starting VM...'
    if [ ! -f VARS.fd ]
    then
      cp --no-preserve=mode ${if disk != null then "${disk}/VARS.fd" else "${ovmf}/FV/OVMF_VARS.ms.fd"} ./VARS.fd
    fi
    mkdir -p build
    if [ ! -f build/packer-qemu ]
    then
      ${if disk != null
        then "qemu-img create -f qcow2 -b ${disk}/image.qcow2 -F qcow2 build/packer-qemu"
        else "qemu-img create -f qcow2 build/packer-qemu ${lib.escapeShellArg diskSize}"
      }
    fi
    rm -f winrm.sock vnc.socket
    qemuArgs=(
      -name ${lib.escapeShellArg name}
      -m ${toString memory}
      -smp "cores=''${NIX_BUILD_CORES:-1},sockets=1,threads=1"
      -netdev "user,id=net0,hostfwd=unix:$PWD/winrm.sock-:5985"
      -device virtio-net-pci,netdev=net0
      ${lib.optionalString headless ''
      -vnc unix:vnc.socket
      ''}
      # https://www.qemu.org/docs/master/system/i386/hyperv.html
      -cpu host,hv_relaxed,hv_vapic,hv_spinlocks=0x1fff,hv_vpindex,hv_runtime,hv_time,hv_synic,hv_stimer,hv_tlbflush,hv_ipi,hv_frequencies
      -machine type=q35,accel=kvm
      # virtio-scsi for hdds
      -device virtio-scsi-pci,id=scsi0
      # AHCI for cdroms
      -device ahci,id=ahci1
      # main ssd
      -drive file=build/packer-qemu,if=none,cache=unsafe,discard=unmap,detect-zeroes=unmap,format=qcow2,id=drive-hd0
      -device scsi-hd,bus=scsi0.0,lun=0,drive=drive-hd0,id=hd0,bootindex=0,rotation_rate=1
      # extra ssd
      -drive file=extraMount.qcow2,if=none,cache=unsafe,discard=unmap,detect-zeroes=unmap,format=qcow2,id=drive-hd1
      -device scsi-hd,bus=scsi0.0,lun=1,drive=drive-hd1,id=hd1,bootindex=1,rotation_rate=1
      # UEFI
      -drive if=pflash,format=raw,readonly=on,file=${ovmf}/FV/OVMF_CODE.ms.fd
      -drive if=pflash,format=raw,file=VARS.fd
      # TPM
      -chardev socket,id=chrtpm,path=tpm.sock
      -tpmdev emulator,id=tpm0,chardev=chrtpm
      -device tpm-tis,tpmdev=tpm0
      # better controls for debugging
      -usb -device usb-tablet
      ${lib.concatStrings (lib.imap0 (index: iso: ''
      -drive file=${lib.escapeShellArg iso},if=none,format=${if lib.hasSuffix ".qcow2" iso then "qcow2" else "raw"},media=cdrom,id=drive-cd${toString index}
      -device ide-cd,bus=ahci1.${toString index},drive=drive-cd${toString index},id=cd${toString index},bootindex=${toString (index + 2)}
      '') cdromIsos)}
      ${lib.optionalString (floppyDirectory != null) ''
      -drive file=fat:floppy:${lib.escapeShellArg floppyDirectory},format=raw,readonly=on,if=none,id=floppy0
      -device isa-fdc,id=fdc0
      -device floppy,bus=fdc0.0,drive=floppy0
      ''}
    )
    qemu-system-x86_64 "''${qemuArgs[@]}" &
    QEMU_PID=$!
    cleanup_qemu() {
      [ -n "''${WATCHDOG_PID:-}" ] && kill "$WATCHDOG_PID" 2>/dev/null || true
      if kill -0 "$QEMU_PID" 2>/dev/null; then
        kill "$QEMU_PID" 2>/dev/null || true
        wait "$QEMU_PID" 2>/dev/null || true
      fi
      rm -f winrm.sock vnc.socket
    }
    trap cleanup_qemu EXIT

    # username and password are fixed in autounattend.xml
    python ${./run-vm-step.py} \
      --username vagrant \
      --password vagrant \
      --timeout 120m \
      --shutdown-command 'shutdown /s /t 5 /f /d p:4:1 /c "VM Step Shutdown"' \
      --qemu-pid "$QEMU_PID" \
      "$PWD/winrm.sock" \
      ${pkgs.writeText "${name}.provisioners.json" (builtins.toJSON provisioners)}

    echo 'Waiting for VM to shut down...'
    (
      trap 'kill $SLEEP_PID 2>/dev/null || true; exit 0' TERM
      sleep 900 &
      SLEEP_PID=$!
      wait "$SLEEP_PID"
      echo 'Timed out waiting for VM to shut down!' >&2
      kill "$QEMU_PID" 2>/dev/null || true
    ) &
    WATCHDOG_PID=$!
    QEMU_RC=0
    wait "$QEMU_PID" || QEMU_RC=$?
    kill "$WATCHDOG_PID" 2>/dev/null || true
    wait "$WATCHDOG_PID" 2>/dev/null || true
    trap - EXIT
    rm -f winrm.sock vnc.socket
    if [ "$QEMU_RC" -ne 0 ]; then
      echo "QEMU exited with code $QEMU_RC" >&2
      exit "$QEMU_RC"
    fi
    ${lib.optionalString (extraMount != null && extraMountOut) ''
      echo 'Copying extra mount data out...'
      mkdir ${extraMountArg}
      guestfish \
        add extraMount.qcow2 format:qcow2 label:extraMount readonly:true : \
        run : \
        mount-ro /dev/disk/guestfs/extraMount1 / : \
        tar-out /${extraMountArg} - | tar -C ${extraMountArg} -vxf -
    ''}
    echo 'Clearing extra mount...'
    rm extraMount.qcow2
    echo 'Executing afterScript...'
    ${afterScript}
  '';

  mkWindows = { version ? "2025" }: rec {
    initialDisk = runPackerStep {
      name = "windows-${version}";
      extraMount = "autounattend";
      extraMountOut = false;
      cdromIsos = [
        installIsoNoPrompt
        virtio_win_iso
      ];
      floppyDirectory = autounattendFloppy;
      beforeScript = ''
        ln -s ${autounattendMount} autounattend
      '';
      provisioners = [
        {
          type = "windows-restart";
        }
      ];
      meta = {
        license = lib.licenses.unfree;
      };
    };

    installIso = pkgs.fetchurl {
      inherit (fixeds.fetchurl."${{
        # https://www.microsoft.com/en-us/evalcenter/download-windows-server-2019
        "2019" = "https://go.microsoft.com/fwlink/p/?LinkID=2195167&clcid=0x409&culture=en-us&country=US";
        # https://www.microsoft.com/en-us/evalcenter/download-windows-server-2022
        "2022" = "https://go.microsoft.com/fwlink/p/?LinkID=2195280&clcid=0x409&culture=en-us&country=US";
        # https://www.microsoft.com/en-us/evalcenter/download-windows-server-2025
        "2025" = "https://go.microsoft.com/fwlink/?linkid=2345730&clcid=0x409&culture=en-us&country=us";
      }."${version}"}") url sha256 name;
      meta = {
        license = lib.licenses.unfree;
      };
    };

    # Windows installation disk patched to use efisys_noprompt.bin
    # to boot without pressing keys
    installIsoNoPrompt = pkgs.runCommand "windows-${version}-noprompt.qcow2" {
      nativeBuildInputs = [
        pkgs.python3
        qemu
      ];
    } ''
      python ${./patch-win-iso.py} ${installIso} $out
    '';

    autounattendFloppy = pkgs.runCommand "windows-${version}-autounattend-floppy" {} ''
      mkdir $out
      cp ${autounattendXml} $out/Autounattend.xml
    '';

    autounattendMount = pkgs.runCommand "windows-${version}-autounattend-mount" {} ''
      mkdir $out

      ln -s ${writeRegistryFile {
        name = "windows-${version}-specialize.reg";
        keys = {
          # enable long paths
          "HKEY_LOCAL_MACHINE\\SYSTEM\\CurrentControlSet\\Control\\FileSystem".LongPathsEnabled = true;
          # disable uac
          # https://docs.microsoft.com/en-us/windows/security/identity-protection/user-account-control/user-account-control-group-policy-and-registry-key-settings
          "HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Policies\\System" = {
            EnableLUA = false;
            PromptOnSecureDesktop = false;
            ConsentPromptBehaviorAdmin = 0;
            EnableVirtualization = false;
            EnableInstallerDetection = false;
          };
          # disable system restore
          "HKEY_LOCAL_MACHINE\\SOFTWARE\\Policies\\Microsoft\\Windows NT\\SystemRestore".DisableSR = true;
          # disable windows update
          # https://docs.microsoft.com/en-us/windows/deployment/update/waas-wu-settings
          "HKEY_LOCAL_MACHINE\\SOFTWARE\\Policies\\Microsoft\\Windows\\WindowsUpdate\\AU" = {
            NoAutoUpdate = true;
            AUOptions = 1;
          };
          # disable windows defender
          "HKEY_LOCAL_MACHINE\\SOFTWARE\\Policies\\Microsoft\\Windows Defender".DisableAntiSpyware = true;
          "HKEY_LOCAL_MACHINE\\SOFTWARE\\Policies\\Microsoft\\Windows Defender\\Real-Time Protection".DisableRealtimeMonitoring = true;
          # disable hibernation and fast startup
          "HKEY_LOCAL_MACHINE\\SYSTEM\\CurrentControlSet\\Control\\Session Manager\\Power" = {
            HibernateEnabled = false;
            HiberbootEnabled = false;
          };
          # disable screensaver
          "HKEY_USERS\\DefaultUser\\Control Panel\\Desktop" = {
            ScreenSaveActive = false;
          };
          # set explorer options
          "HKEY_USERS\\DefaultUser\\Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\Advanced" = {
            # show file extensions
            HideFileExt = false;
            # show hidden files
            Hidden = 1;
          };
        };
      }} $out/specialize.reg

      ln -s ${writeLines "windows-${version}-specialize.ps1" [
        # disable filesystem access time
        ''fsutil behavior set disablelastaccess 1''
        # move pagefile to D:
        ''(Get-WmiObject -Query "select * from Win32_PageFileSetting").delete()''
        ''Set-WMIInstance -Class Win32_PageFileSetting -Arguments @{Name="D:\pagefile.sys"; MaximumSize=0}''
        # uninstall defender
        ''Uninstall-WindowsFeature -Name Windows-Defender -Remove''
        # disable Windows Search
        ''sc config WSearch start= disabled''
        # power options
        ''powercfg /setactive 8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c''
        ''powercfg /hibernate off''
        ''powercfg /change -monitor-timeout-ac 0''
        ''powercfg /change -monitor-timeout-dc 0''
        # confirm Secure Boot
        ''Confirm-SecureBootUEFI''
        # apply registry tweaks
        ''reg load "HKU\DefaultUser" "C:\Users\Default\NTUSER.DAT"''
        ''reg import "D:\autounattend\specialize.reg"''
        ''reg unload "HKU\DefaultUser"''
        # install recent Microsoft root code signing certificate required for some software
        # see https://developercommunity.microsoft.com/t/VS-2022-Unable-to-Install-Offline/10927089
        ''Import-Certificate -FilePath "D:\autounattend\microsoft.crt" -CertStoreLocation "Cert:\LocalMachine\Root"''
      ]} $out/specialize.ps1

      ln -s ${pkgs.fetchurl {
        inherit (fixeds.fetchurl."https://www.microsoft.com/pkiops/certs/Microsoft%20Windows%20Code%20Signing%20PCA%202024.crt") url sha256 name;
      }} $out/microsoft.crt
    '';

    autounattendXml = mkAutounattendXml {
      virtioSubpath = {
        "2019" = "2k19";
        "2022" = "2k22";
        "2025" = "2k25";
      }."${version}";
      virtioDriversDuringSetup = [
        "Balloon"
        "NetKVM"
        "pvpanic"
        "qemupciserial"
        "qxldod"
        "vioinput"
        "viorng"
        "vioscsi"
        "vioserial"
        "viostor"
      ];
      virtioDrivers = [
        "Balloon"
        "fwcfg"
        "NetKVM"
        "pvpanic"
        "qemufwcfg"
        "qemupciserial"
        "qxl"
        "qxldod"
        "smbus"
        "sriov"
        "viofs"
        "viogpudo"
        "vioinput"
        "viomem"
        "viorng"
        "vioscsi"
        "vioserial"
        "viostor"
      ];
    };
    mkAutounattendXml = { virtioSubpath, virtioDriversDuringSetup, virtioDrivers }: let
      # driver paths for Microsoft-Windows-PnpCustomizations{,Non}WinPE components
      mkPnpCustomizations = drivers: {
        DriverPaths.PathAndCredentials = lib.pipe drivers [
          (map (driver: lib.nameValuePair driver {
            Path = ''E:\${driver}\${virtioSubpath}\amd64'';
          }))
          lib.listToAttrs
          keyedSet
        ];
      };
      keyedSet = lib.mapAttrsToList (key: value: value // {
        "@wcm:action" = "add";
        "@wcm:keyValue" = key;
      });
      orderedList = lib.imap0 (i: value: value // {
        "@wcm:action" = "add";
        Order = i + 1;
      });
    in mkAutounattendXmlInternal {
      windowsPE = {
        # drivers necessary during setup
        Microsoft-Windows-PnpCustomizationsWinPE = mkPnpCustomizations virtioDriversDuringSetup;
        # locales
        Microsoft-Windows-International-Core-WinPE = {
          SetupUILanguage.UILanguage = "en-US";
          InputLocale = "en-US";
          SystemLocale = "en-US";
          UILanguage = "en-US";
          UILanguageFallback = "en-US";
          UserLocale = "en-US";
        };
        # disk partitions
        Microsoft-Windows-Setup = {
          DiskConfiguration.Disk = {
            "@wcm:action" = "add";
            CreatePartitions.CreatePartition = orderedList [
              {
                Type = "EFI";
                Size = 256;
              }
              {
                Type = "MSR";
                Size = 128;
              }
              {
                Type = "Primary";
                Extend = true;
              }
            ];
            ModifyPartitions.ModifyPartition = orderedList [
              {
                Format = "FAT32";
                Label = "EFI";
                PartitionID = 1;
              }
              {
                Format = "NTFS";
                Label = "Windows";
                Letter = "C";
                PartitionID = 3;
              }
            ];
            DiskID = 0;
            WillWipeDisk = true;
          };
          ImageInstall.OSImage = {
            Compact = true;
            InstallFrom.MetaData = {
              "@wcm:action" = "add";
              Key = "/IMAGE/NAME";
              Value = "Windows Server ${version} SERVERSTANDARD";
            };
            InstallTo = {
              DiskID = 0;
              PartitionID = 3;
            };
          };
          UserData = {
            AcceptEula = true;
            FullName = "Vagrant";
            Organization = "Bento by Progress Chef";
          };
          DynamicUpdate.Enable = false;
        };
      };
      offlineServicing = {
        # automount all storage
        Microsoft-Windows-PartitionManager.SanPolicy = 1;
        # drivers to install
        Microsoft-Windows-PnpCustomizationsNonWinPE = mkPnpCustomizations virtioDrivers;
        # disable UAC
        Microsoft-Windows-LUA-Settings.EnableLUA = false;
        # disable BitLocker encryption
        Microsoft-Windows-SecureStartup-FilterDriver.PreventDeviceEncryption = true;
      };
      specialize = {
        Microsoft-Windows-Deployment.RunSynchronous.RunSynchronousCommand = orderedList (map (command: {
          Path = command;
        }) [
          ''powershell -File D:\autounattend\specialize.ps1''
        ]);
        Microsoft-Windows-ServerManager-SvrMgrNc.DoNotOpenServerManagerAtLogon = true;
        # disable IE hardened configuration
        Microsoft-Windows-IE-ESC = {
          IEHardenAdmin = false;
          IEHardenUser = false;
        };
        # disable System Restore
        Microsoft-Windows-SystemRestore-Main.DisableSR = true;
        Microsoft-Windows-SystemSettingsThreshold.DisplayNetworkSelection = false;
        # firewall settings
        Networking-MPSSVC-Svc.FirewallGroups.FirewallGroup = keyedSet {
          WindowsRemoteManagement = {
            Active = true;
            Group = "Windows Remote Management";
            Profile = "all";
          };
          RemoteAdministration = {
            Active = true;
            Group = "Remote Administration";
            Profile = "all";
          };
        };
        # do not participate in customer experience improvement program
        Microsoft-Windows-SQMApi.CEIPEnabled = 0;
        # disable auto activation
        Microsoft-Windows-Security-SPP-UX.SkipAutoActivation = true;
      };
      oobeSystem = {
        # locales
        Microsoft-Windows-International-Core = {
          InputLocale = "en-US";
          SystemLocale = "en-US";
          UILanguage = "en-US";
          UserLocale = "en-US";
        };
        Microsoft-Windows-Shell-Setup = {
          # disable OOBE crap
          OOBE = {
            HideEULAPage = true;
            HideLocalAccountScreen = true;
            HideOEMRegistrationScreen = true;
            HideOnlineAccountScreens = true;
            HideWirelessSetupInOOBE = true;
            NetworkLocation = "Work";
            ProtectYourPC = 3;
            SkipMachineOOBE = true;
            SkipUserOOBE = true;
            VMModeOptimizations = {
              SkipAdministratorProfileRemoval = true;
              SkipNotifyUILanguageChange = true;
              SkipWinREInitialization = true;
            };
          };
          TimeZone = "UTC";
          # user accounts
          UserAccounts = {
            AdministratorPassword = {
              Value = "vagrant";
              PlainText = true;
            };
            LocalAccounts.LocalAccount = {
              "@wcm:action" = "add";
              Password = {
                Value = "vagrant";
                PlainText = true;
              };
              Description = "Vagrant User";
              DisplayName = "vagrant";
              Group = "administrators";
              Name = "vagrant";
            };
          };
          AutoLogon = {
            Password = {
              Value = "vagrant";
              PlainText = true;
            };
            Username = "vagrant";
            Enabled = true;
          };
          FirstLogonCommands.SynchronousCommand = orderedList (map (command: {
            CommandLine = command;
          }) [
            # Set Execution Policy 64 Bit
            ''%windir%\System32\WindowsPowerShell\v1.0\powershell.exe -Command "Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Force"''
            # Set Execution Policy 32 Bit
            ''%windir%\SysWOW64\cmd.exe /c powershell -Command "Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Force"''
            # Sets detected network connections to private to allow start of winrm
            ''%windir%\System32\WindowsPowerShell\v1.0\powershell.exe -Command Get-NetConnectionProfile | Set-NetConnectionProfile -NetworkCategory "Private"''
            # Allows winrm over public profile interfaces
            ''%windir%\System32\WindowsPowerShell\v1.0\powershell.exe -Command Set-NetFirewallRule -Name "WINRM-HTTP-In-TCP" -RemoteAddress Any''
            # winrm quickconfig -q
            ''%windir%\System32\cmd.exe /c winrm quickconfig -q''
            # winrm quickconfig -transport:http
            ''%windir%\System32\cmd.exe /c winrm quickconfig -transport:http''
            # Win RM MaxTimoutms
            ''%windir%\System32\cmd.exe /c winrm set winrm/config @{MaxTimeoutms="1800000"}''
            # Win RM MaxMemoryPerShellMB
            ''%windir%\System32\cmd.exe /c winrm set winrm/config/winrs @{MaxMemoryPerShellMB="2048"}''
            # Win RM AllowUnencrypted
            ''%windir%\System32\cmd.exe /c winrm set winrm/config/service @{AllowUnencrypted="true"}''
            # Win RM auth Basic
            ''%windir%\System32\cmd.exe /c winrm set winrm/config/service/auth @{Basic="true"}''
            # Win RM client auth Basic
            ''%windir%\System32\cmd.exe /c winrm set winrm/config/client/auth @{Basic="true"}''
            # Win RM listener Address/Port
            ''%windir%\System32\cmd.exe /c winrm set winrm/config/listener?Address=*+Transport=HTTP @{Port="5985"}''
            # Win RM port open
            ''%windir%\System32\cmd.exe /c netsh firewall add portopening TCP 5985 "Port 5985"''
            # Stop Win RM Service
            ''%windir%\System32\cmd.exe /c net stop winrm''
            # Win RM Autostart
            ''%windir%\System32\cmd.exe /c sc config winrm start= auto''
            # Start Win RM Service
            ''%windir%\System32\cmd.exe /c net start winrm''
          ]);
        };
        # remove Windows Recovery Environment
        Microsoft-Windows-WinRE-RecoveryAgent.UninstallWindowsRE = true;
      };
    };
    # make autounattend.xml from a two-level map (pass => component => ...)
    mkAutounattendXmlInternal = passesComponents: pkgs.runCommand "autounattend-${version}.xml" {
      nativeBuildInputs = [
        pkgs.yq
      ];
    } ''
      echo '<?xml version="1.0" encoding="utf-8"?>' > $out
      yq -Sx . < ${pkgs.writeText "autounattend-${version}.json" (builtins.toJSON {
        unattend = {
          "@xmlns" = "urn:schemas-microsoft-com:unattend";
          "@xmlns:wcm" = "http://schemas.microsoft.com/WMIConfig/2002/State";
          "@xmlns:xsi" = "http://www.w3.org/2001/XMLSchema-instance";
          settings = lib.mapAttrsToList (pass: passDesc: {
            "@pass" = pass;
            component = lib.mapAttrsToList (component: componentDesc: componentDesc // {
              "@name" = component;
              "@processorArchitecture" = "amd64";
              "@publicKeyToken" = "31bf3856ad364e35";
              "@language" = "neutral";
              "@versionScope" = "nonSxS";
            }) passDesc;
          }) passesComponents;
        };
      })} >> $out
    '';

    initialDiskPlus = runPackerStep {
      name = "windows-plus-${version}";
      disk = initialDisk;
      extraMount = "install";
      extraMountOut = false;
      beforeScript = ''
        mkdir install
        ln -s \
          ${msvc.redist_x64.installer}/vc_redist.x64.exe \
          ${msvc.redist_x86.installer}/vc_redist.x86.exe \
          install/
        ln -s ${dotnet} install/dotnet
      '';
      provisioners = [
        {
          type = "windows-shell";
          inline = [''
            D:\install\vc_redist.x64.exe /install /quiet /norestart
            D:\install\vc_redist.x86.exe /install /quiet /norestart
            xcopy D:\install\dotnet "C:\Program Files\dotnet" /s /i /y /q
          ''];
        }
      ];
    };
  };

  # generate .reg file given a list of actions
  writeRegistryFile =
    { name ? "registry.reg"
    , keys
    }: let
    keyAction = keyName: keyValues: if keyValues == null then ''

      [-${keyName}]
    '' else ''

      [${keyName}]
      ${lib.concatStrings (lib.mapAttrsToList valueAction keyValues)}'';
    valueAction = valueName: valueValue: ''
      ${if valueName == "" then "@" else builtins.toJSON(valueName)}=${{
        int = "dword:${toString(valueValue)}";
        bool = "dword:${if valueValue then "1" else "0"}";
        string = builtins.toJSON(valueValue);
        null = "-";
      }.${builtins.typeOf valueValue}}
    '';
  in pkgs.writeText name ''
    Windows Registry Editor Version 5.00
    ${lib.concatStrings (lib.mapAttrsToList keyAction keys)}
  '';

  virtio_win_iso = pkgs.fetchurl {
    inherit (fixeds.fetchurl."https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/stable-virtio/virtio-win.iso") url sha256 name;
    meta = {
      license = lib.licenses.bsd3;
    };
  };
}
