#!/usr/bin/env bash
# Build a Debian 13 (trixie) arm64 desktop VM for VMware Fusion from the
# official cloud image + a cloud-init NoCloud seed ISO. No installer, no ISO
# remastering, no boot-prompt typing.
#
# Usage: ./mkvm.sh [-n name] [-u user] [-d gnome|xfce|kde|cinnamon|mate|lxqt|none]
#                  [-c cpus] [-m mem_mb] [-s disk_gb] [-k pubkey_file] [-S host_dir]
set -euo pipefail

NAME=debian13
VMUSER=$(id -un)
DESKTOP=gnome
CPUS=4
MEM=8192
DISK_GB=64
PUBKEY=""
SHARE=""

while getopts "n:u:d:c:m:s:k:S:h" o; do
  case $o in
    n) NAME=$OPTARG ;; u) VMUSER=$OPTARG ;; d) DESKTOP=$OPTARG ;;
    c) CPUS=$OPTARG ;; m) MEM=$OPTARG ;; s) DISK_GB=$OPTARG ;;
    k) PUBKEY=$OPTARG ;; S) SHARE=$OPTARG ;;
    *) sed -n '2,8p' "$0"; exit 1 ;;
  esac
done

FUSION="/Applications/VMware Fusion.app/Contents/Library"
VDISK="$FUSION/vmware-vdiskmanager"
VMRUN="$FUSION/vmrun"
IMG_BASE=https://cloud.debian.org/images/cloud/trixie/latest
IMG=debian-13-generic-arm64.tar.xz
CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/debian-cloud"
VMDIR="$HOME/Virtual Machines.localized/$NAME.vmwarevm"

case $DESKTOP in
  none) DESKTOP_PKG="" ;;
  gnome|xfce|kde|cinnamon|mate|lxqt|lxde) DESKTOP_PKG="task-$DESKTOP-desktop" ;;
  *) echo "unknown desktop: $DESKTOP" >&2; exit 1 ;;
esac

[[ -e $VMDIR ]] && { echo "already exists: $VMDIR" >&2; exit 1; }

# --- 1. fetch + verify cloud image (cached) ---------------------------------
mkdir -p "$CACHE"
curl -fsSL "$IMG_BASE/SHA512SUMS" -o "$CACHE/SHA512SUMS"
want=$(awk -v f="$IMG" '$2==f {print $1}' "$CACHE/SHA512SUMS")
have=$([[ -f $CACHE/$IMG ]] && shasum -a 512 "$CACHE/$IMG" | cut -d' ' -f1 || true)
if [[ $want != "$have" ]]; then
  echo ">> downloading $IMG"
  curl -fL --progress-bar "$IMG_BASE/$IMG" -o "$CACHE/$IMG.part"
  [[ $(shasum -a 512 "$CACHE/$IMG.part" | cut -d' ' -f1) == "$want" ]] \
    || { echo "checksum mismatch" >&2; exit 1; }
  mv "$CACHE/$IMG.part" "$CACHE/$IMG"
  rm -rf "$CACHE/raw"
fi
if [[ ! -f $CACHE/raw/disk.raw ]]; then
  echo ">> extracting"
  mkdir -p "$CACHE/raw" && tar -xJf "$CACHE/$IMG" -C "$CACHE/raw"
fi

# --- 2. password + ssh key ---------------------------------------------------
if [[ -z ${VM_PASSWORD:-} ]]; then
  read -rsp "Password for $VMUSER in the VM: " VM_PASSWORD; echo
  read -rsp "Again: " p2; echo
  [[ $VM_PASSWORD == "$p2" ]] || { echo "passwords differ" >&2; exit 1; }
fi
HASH=$(openssl passwd -6 -stdin <<<"$VM_PASSWORD")
if [[ -z $PUBKEY ]]; then
  for f in ~/.ssh/id_ed25519.pub ~/.ssh/id_ecdsa.pub ~/.ssh/id_rsa.pub; do
    [[ -f $f ]] && { PUBKEY=$f; break; }
  done
fi
TZ_HOST=$(readlink /etc/localtime | sed 's|.*/zoneinfo/||')

# --- 3. disk: raw -> growable vmdk, then expand ------------------------------
mkdir -p "$VMDIR"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
sectors=$(( $(/usr/bin/stat -f%z "$CACHE/raw/disk.raw") / 512 ))
ln -s "$CACHE/raw/disk.raw" "$WORK/disk.raw"
cat > "$WORK/flat.vmdk" <<EOF
# Disk DescriptorFile
version=1
CID=fffffffe
parentCID=ffffffff
createType="monolithicFlat"

RW $sectors FLAT "disk.raw" 0

ddb.adapterType = "lsilogic"
ddb.virtualHWVersion = "22"
EOF
echo ">> converting disk"
"$VDISK" -r "$WORK/flat.vmdk" -t 0 "$VMDIR/disk.vmdk" >/dev/null
"$VDISK" -x "${DISK_GB}GB" "$VMDIR/disk.vmdk" >/dev/null

# --- 4. cloud-init seed ISO --------------------------------------------------
mkdir -p "$WORK/seed"
cat > "$WORK/seed/meta-data" <<EOF
instance-id: $NAME-$(date +%s)
local-hostname: $NAME
EOF
{
  cat <<EOF
#cloud-config
hostname: $NAME
timezone: $TZ_HOST
locale: en_US.UTF-8
keyboard:
  layout: us
users:
  - name: $VMUSER
    gecos: $VMUSER
    groups: [sudo, adm]
    shell: /bin/bash
    lock_passwd: false
    passwd: '$HASH'
EOF
  if [[ -n $PUBKEY ]]; then
    echo "    ssh_authorized_keys:"
    echo "      - $(cat "$PUBKEY")"
  fi
  cat <<EOF
package_update: true
package_upgrade: true
packages:
  - open-vm-tools-desktop
  - locales
EOF
  [[ -n $DESKTOP_PKG ]] && echo "  - $DESKTOP_PKG"
  cat <<EOF
runcmd:
  # Hand networking to NetworkManager so the desktop applet works.
  - |
    if command -v nmcli >/dev/null && command -v netplan >/dev/null; then
      rm -f /etc/netplan/50-cloud-init.yaml
      printf 'network:\n  version: 2\n  renderer: NetworkManager\n' > /etc/netplan/01-nm.yaml
      chmod 600 /etc/netplan/01-nm.yaml
      printf 'network: {config: disabled}\n' > /etc/cloud/cloud.cfg.d/99-disable-network.cfg
      netplan generate
    fi
EOF
  if [[ -n $SHARE ]]; then
    cat <<EOF
  - mkdir -p /mnt/hgfs
  - echo '.host:/ /mnt/hgfs fuse.vmhgfs-fuse defaults,allow_other,nofail 0 0' >> /etc/fstab
EOF
  fi
  [[ -n $DESKTOP_PKG ]] && echo "  - systemctl set-default graphical.target"
  cat <<EOF
power_state:
  mode: reboot
  message: cloud-init finished, rebooting into desktop
  condition: true
EOF
} > "$WORK/seed/user-data"
hdiutil makehybrid -quiet -iso -joliet -default-volume-name cidata \
  -o "$VMDIR/seed.iso" "$WORK/seed"

# --- 5. vmx ------------------------------------------------------------------
cat > "$VMDIR/$NAME.vmx" <<EOF
.encoding = "UTF-8"
config.version = "8"
virtualHW.version = "22"
displayName = "$NAME"
guestOS = "arm-debian13-64"
firmware = "efi"
numvcpus = "$CPUS"
cpuid.coresPerSocket = "1"
memsize = "$MEM"
nvram = "$NAME.nvram"
pciBridge0.present = "TRUE"
pciBridge4.present = "TRUE"
pciBridge4.virtualDev = "pcieRootPort"
pciBridge4.functions = "8"
pciBridge5.present = "TRUE"
pciBridge5.virtualDev = "pcieRootPort"
pciBridge5.functions = "8"
pciBridge6.present = "TRUE"
pciBridge6.virtualDev = "pcieRootPort"
pciBridge6.functions = "8"
pciBridge7.present = "TRUE"
pciBridge7.virtualDev = "pcieRootPort"
pciBridge7.functions = "8"
vmci0.present = "TRUE"
hpet0.present = "TRUE"
nvme0.present = "TRUE"
nvme0:0.present = "TRUE"
nvme0:0.fileName = "disk.vmdk"
sata0.present = "TRUE"
sata0:1.present = "TRUE"
sata0:1.deviceType = "cdrom-image"
sata0:1.fileName = "seed.iso"
ethernet0.present = "TRUE"
ethernet0.connectionType = "nat"
ethernet0.addressType = "generated"
ethernet0.virtualDev = "e1000e"
ethernet0.linkStatePropagation.enable = "TRUE"
usb.present = "TRUE"
ehci.present = "TRUE"
usb_xhci.present = "TRUE"
sound.present = "TRUE"
sound.virtualDev = "hdaudio"
sound.autoDetect = "TRUE"
sound.fileName = "-1"
svga.vramSize = "268435456"
mks.enable3d = "TRUE"
tools.syncTime = "TRUE"
powerType.powerOff = "soft"
powerType.reset = "soft"
floppy0.present = "FALSE"
EOF
if [[ -n $SHARE ]]; then
  cat >> "$VMDIR/$NAME.vmx" <<EOF
isolation.tools.hgfs.disable = "FALSE"
sharedFolder.maxNum = "1"
sharedFolder0.present = "TRUE"
sharedFolder0.enabled = "TRUE"
sharedFolder0.readAccess = "TRUE"
sharedFolder0.writeAccess = "TRUE"
sharedFolder0.hostPath = "$SHARE"
sharedFolder0.guestName = "$(basename "$SHARE")"
sharedFolder0.expiration = "never"
EOF
fi

echo ">> starting $VMDIR"
"$VMRUN" -T fusion start "$VMDIR/$NAME.vmx" "${VMRUN_MODE:-gui}"
cat <<EOF

First boot installs packages (desktop is ~1-2 GB), then reboots into the
login screen. Watch progress from a text console with:
  sudo tail -f /var/log/cloud-init-output.log
EOF
