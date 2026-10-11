#!/bin/sh
# Install (or remove) the root-owned firewall helper behind the panel's
# Network toggle, plus a sudo rule letting one user run exactly its open and
# close actions without a password. Linux with UFW only.
#
#   sudo tools/install-firewall-helper.sh --ports 3724,8085 [--user NAME]
#   sudo tools/install-firewall-helper.sh --remove
#
# What it allows: that user (or anything running as that user) can open the
# listed TCP ports to the LAN the machine is on, and close them again. Nothing
# else — the helper takes no other input.
set -eu
PATH=/usr/sbin:/usr/bin:/sbin:/bin

HELPER=/usr/local/sbin/wowadmin-firewall
SUDOERS=/etc/sudoers.d/wowadmin-firewall
HERE=$(cd "$(dirname "$0")" && pwd)

ports="" user="${SUDO_USER:-}" remove=0
while [ $# -gt 0 ]; do
    case "$1" in
        --ports) ports="${2:-}"; shift 2 ;;
        --user) user="${2:-}"; shift 2 ;;
        --remove) remove=1; shift ;;
        *) echo "unknown option $1" >&2; exit 2 ;;
    esac
done

[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 2; }

if [ "$remove" -eq 1 ]; then
    [ -x "$HELPER" ] && "$HELPER" close || true
    rm -f "$HELPER" "$SUDOERS"
    echo "removed $HELPER and $SUDOERS"
    exit 0
fi

command -v ufw >/dev/null || { echo "ufw is not installed" >&2; exit 1; }
echo "$ports" | grep -Eq '^[0-9]{1,5}(,[0-9]{1,5}){0,14}$' ||
    { echo "--ports must look like 3724,8085" >&2; exit 2; }
echo "$user" | grep -Eq '^[a-z_][a-z0-9_-]{0,31}$' && id "$user" >/dev/null 2>&1 ||
    { echo "--user: no such user '$user'" >&2; exit 2; }

# Build both files in root-owned temporaries, check, then move into place:
# root never runs or trusts the copy in this (user-writable) checkout.
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
sed "s/@PORTS@/$ports/" "$HERE/wowadmin-firewall.in" > "$tmp/helper"
sh -n "$tmp/helper"
printf '%s ALL=(root) NOPASSWD: %s open, %s close\n' "$user" "$HELPER" "$HELPER" > "$tmp/sudoers"
visudo -cqf "$tmp/sudoers"

install -o root -g root -m 0755 "$tmp/helper" "$HELPER"
install -o root -g root -m 0440 "$tmp/sudoers" "$SUDOERS"
echo "installed $HELPER (ports $ports) and $SUDOERS (user $user)"
