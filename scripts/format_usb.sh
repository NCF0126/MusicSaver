#!/usr/bin/env bash
# Root helper: fully reset a USB flash drive to the 2011 Acura TSX spec.
#
#   format_usb.sh <device> <cluster_bytes> <label> <erase>
#
#   device         e.g. /dev/sdb   (whole disk, never a partition)
#   cluster_bytes  4096 default     (512..32768, multiple of 512)
#   label          ACURA_TSX        (<= 11 chars)
#   erase          reset | full     (reset = zero first 16 MiB; full = zero all)
#
# Target: MBR (msdos), one primary FAT32 partition (type 0x0C / LBA),
# small cluster size. This is a full re-initialisation, not a Windows quick format.
#
# Progress protocol (parsed by the web UI):
#   HELPER_VERSION 2
#   STEP <n> <total> <label>
#   TOTAL <bytes>
#   <dd status=progress lines: "N bytes (…)" while a full erase runs>
#   DONE
set -euo pipefail

DEV="${1:?usage: format_usb.sh <device> <cluster_bytes> <label> <erase>}"
CLUSTER="${2:-4096}"
LABEL="${3:-ACURA_TSX}"
ERASE="${4:-reset}"

[[ "$DEV" == /dev/* ]] || { echo "device must be under /dev/" >&2; exit 2; }
[[ -b "$DEV" ]] || { echo "$DEV is not a block device" >&2; exit 2; }

# --- safety: only USB / removable disks -----------------------------------
TRAN="$(lsblk -dnro TRAN "$DEV" 2>/dev/null | tr -d ' ' || true)"
RM="$(lsblk -dnro RM "$DEV" 2>/dev/null | tr -d ' ' || true)"
HOTPLUG="$(lsblk -dnro HOTPLUG "$DEV" 2>/dev/null | tr -d ' ' || true)"
if [[ "$TRAN" != "usb" && "$RM" != "1" && "$HOTPLUG" != "1" ]]; then
  echo "Refusing: $DEV is not a USB/removable disk (tran='$TRAN' rm='$RM' hotplug='$HOTPLUG')" >&2
  exit 3
fi

ROOT_SRC="$(findmnt -no SOURCE / 2>/dev/null | sed 's/\[.*//' || true)"
ROOT_REAL="$(readlink -f "$ROOT_SRC" 2>/dev/null || echo "$ROOT_SRC")"
if [[ -n "$ROOT_REAL" && "$(readlink -f "$DEV")" == "$ROOT_REAL" ]]; then
  echo "Refusing: $DEV hosts the root filesystem" >&2
  exit 3
fi

if (( CLUSTER % 512 != 0 || CLUSTER < 512 || CLUSTER > 32768 )); then
  echo "cluster_bytes must be 512..32768 and a multiple of 512" >&2
  exit 2
fi
SPC=$(( CLUSTER / 512 ))

case "$DEV" in
  *[0-9]) PART="${DEV}p1" ;;
  *)      PART="${DEV}1"  ;;
esac

echo "HELPER_VERSION 2"
echo "Formatting $DEV -> FAT32, ${CLUSTER}B clusters, label=$LABEL, erase=$ERASE"

# --- unmount everything on the device -------------------------------------
echo "STEP 1 6 Unmounting any mounted partitions"
while read -r p; do
  [[ -n "$p" ]] || continue
  umount "$p" 2>/dev/null || umount -l "$p" 2>/dev/null || true
done < <(lsblk -lnpo NAME "$DEV" 2>/dev/null || true)

# --- wipe old signatures ---------------------------------------------------
echo "STEP 2 6 Wiping old partition signatures"
wipefs -a "$DEV" >/dev/null 2>&1 || true

echo "STEP 3 6 Zeroing the drive"
TOTAL_BYTES="$(lsblk -dnb -o SIZE "$DEV" 2>/dev/null || echo 0)"
echo "TOTAL ${TOTAL_BYTES:-0}"
if [[ "$ERASE" == "full" ]]; then
  echo "Zeroing the entire device (slow)..."
  dd if=/dev/zero of="$DEV" bs=1M conv=fsync,notrunc status=progress
else
  # Reset the first 16 MiB so stale MBR/FAT/superblock data cannot survive.
  dd if=/dev/zero of="$DEV" bs=1M count=16 conv=fsync,notrunc status=none
fi

# --- MBR + single primary FAT32 (LBA) partition ---------------------------
echo "STEP 4 6 Creating the MBR partition table"
parted -s "$DEV" mklabel msdos
parted -s "$DEV" mkpart primary fat32 1MiB 100%
parted -s "$DEV" set 1 lba on
partprobe "$DEV" 2>/dev/null || true
sleep 1

# --- fresh FAT32 filesystem with the chosen cluster size -------------------
echo "STEP 5 6 Formatting FAT32 (${CLUSTER}B clusters)"
mkfs.vfat -F 32 -s "$SPC" -n "$LABEL" "$PART"
sync

echo "STEP 6 6 Verifying the result"
echo "--- verification ---"
lsblk -o NAME,SIZE,TYPE,FSTYPE,LABEL,PTTYPE "$DEV" || true
fsck.fat -vn "$PART" 2>&1 | head -20 || true
echo "DONE"
