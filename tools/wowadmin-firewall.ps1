<#
.SYNOPSIS
  wowadmin's Windows firewall helper: open a realm's ports to the local network.

.DESCRIPTION
  The Windows counterpart of wowadmin-firewall (UFW). It only ever adds or
  removes inbound firewall rules named "wowadmin realm", one per port list,
  allowing TCP from the local subnet (Windows' "LocalSubnet") to the given
  ports. Nothing else on the firewall is touched.

    open     add the rule            (needs administrator rights)
    close    remove the rule         (needs administrator rights)
    status   exit 0 when open, 3 when closed (no rights needed)

  Run without administrator rights, open and close ask once through the UAC
  prompt and wait for it. wowadmin's [network] section then uses:

    firewall_open   = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                       "-File", "C:/path/to/wowadmin/tools/wowadmin-firewall.ps1",
                       "open", "3724,8085"]
    firewall_close  = [... same ..., "close", "3724,8085"]
    firewall_status = [... same ..., "status", "3724,8085"]

  Note: the first time realmd or mangosd listens, Windows may ask whether to
  allow it. Answering "Cancel" there creates a *block* rule for that program,
  and block rules win over this allow rule. If LAN clients cannot connect
  while status says open, look for such a rule in "Windows Defender Firewall
  with Advanced Security" > Inbound Rules and delete it.
#>
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet("open", "close", "status")]
    [string]$Action,

    [Parameter(Mandatory = $true, Position = 1)]
    [ValidatePattern('^\d{1,5}(,\d{1,5})*$')]
    [string]$Ports
)

$ErrorActionPreference = "Stop"
$RuleName = "wowadmin realm"
$PortList = $Ports -split "," | ForEach-Object { [int]$_ }
foreach ($p in $PortList) {
    if ($p -lt 1 -or $p -gt 65535) { Write-Error "not a port: $p"; exit 2 }
}

function Get-RealmRule {
    Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue |
        Where-Object { $_.Enabled -eq "True" -and $_.Direction -eq "Inbound" -and $_.Action -eq "Allow" }
}

if ($Action -eq "status") {
    if (Get-RealmRule) { "open: rule '$RuleName' allows TCP $Ports from LocalSubnet"; exit 0 }
    "closed"; exit 3
}

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
         ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) {
    # Ask once through UAC, run this same script elevated, and pass its exit
    # code back to wowadmin.
    $argList = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$PSCommandPath`"", $Action, $Ports)
    try {
        $p = Start-Process -FilePath "powershell.exe" -ArgumentList $argList -Verb RunAs -WindowStyle Hidden -Wait -PassThru
    } catch {
        "administrator rights were refused"; exit 1
    }
    exit $p.ExitCode
}

if ($Action -eq "open") {
    Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule -DisplayName $RuleName -Description "Added by wowadmin: realm ports, local network only" `
        -Direction Inbound -Action Allow -Protocol TCP -LocalPort $PortList `
        -RemoteAddress LocalSubnet -Profile Any | Out-Null
    "opened TCP $Ports to the local subnet"; exit 0
}

# close
Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule
"closed"; exit 0
