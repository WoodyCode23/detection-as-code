#!/bin/sh
# Read-only inventory of installed packages and the OS release, as JSON.
#
# Reads /etc/os-release and asks dpkg-query (Debian, Ubuntu, Proxmox) or rpm
# (RHEL family) for installed packages. Changes nothing, makes no network calls.
# Output schema: intel-inventory/1, consumed by `python -m intel map`.
#
# Usage: sh linux_inventory.sh > ../stack/inventory/lab-web01.json
# Keep the result under intel/stack/inventory/ (git-ignored).
set -eu

# Escape a value for a JSON string: backslash, quote, and control characters.
esc() {
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/	/ /g' | tr -d '\000-\010\013\014\016-\037'
}

osr=/etc/os-release
[ -r "$osr" ] || osr=/usr/lib/os-release
os_id=""; os_name=""; os_ver=""
if [ -r "$osr" ]; then
  # Parsed with sed, never sourced: the file is data, not code.
  os_id=$(sed -n 's/^ID=//p' "$osr" | head -n1 | tr -d '"')
  os_name=$(sed -n 's/^PRETTY_NAME=//p' "$osr" | head -n1 | tr -d '"')
  os_ver=$(sed -n 's/^VERSION_ID=//p' "$osr" | head -n1 | tr -d '"')
fi
host=$(hostname 2>/dev/null | tr 'A-Z' 'a-z')
now=$(date -u +%Y-%m-%dT%H:%M:%SZ)

printf '{\n'
printf '  "schema": "intel-inventory/1",\n'
printf '  "collector": "linux_inventory.sh",\n'
printf '  "collected": "%s",\n' "$now"
printf '  "host": "%s",\n' "$(esc "$host")"
printf '  "os": {"family": "linux", "id": "%s", "name": "%s", "version_id": "%s"},\n' "$(esc "$os_id")" "$(esc "$os_name")" "$(esc "$os_ver")"
printf '  "software": [\n'

first=1

if command -v dpkg-query >/dev/null 2>&1; then
  dpkg-query -W -f='${Package}\t${Version}\t${db:Status-Abbrev}\n' 2>/dev/null | while IFS='	' read -r name ver status; do
    case "$status" in ii*) ;; *) continue ;; esac
    if [ "$first" -eq 1 ]; then first=0; else printf ',\n'; fi
    printf '    {"name": "%s", "version": "%s", "source": "dpkg"}' "$(esc "$name")" "$(esc "$ver")"
  done
elif command -v rpm >/dev/null 2>&1; then
  rpm -qa --qf '%{NAME}\t%{VERSION}-%{RELEASE}\n' 2>/dev/null | while IFS='	' read -r name ver; do
    if [ "$first" -eq 1 ]; then first=0; else printf ',\n'; fi
    printf '    {"name": "%s", "version": "%s", "source": "rpm"}' "$(esc "$name")" "$(esc "$ver")"
  done
fi

printf '\n  ]\n}\n'
