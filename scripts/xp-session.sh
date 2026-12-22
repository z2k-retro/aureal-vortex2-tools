#!/usr/bin/env bash
# xp-session.sh - the Windows XP (x86) VM for Aureal Vortex 2 work: vortex-session.sh with
#   XP's settings, plus the steps to make the VM. Same card, recording and trace folders
#   as the Win98 sessions; the Win98 image is not touched.
#
# Run as your normal user (NOT with sudo), from the folder holding vortex-session.sh
# (or set SESSION=path/to/vortex-session.sh).
#
#   ./xp-session.sh iso [DEVICE]          copy the XP disc in the drive to $XP_ISO [/dev/sr0]
#   ./xp-session.sh create [SIZE]         make the empty XP disk $XP_DISK [20G]
#   ./xp-session.sh install               boot the XP disc to install (keeps changes, untraced)
#   ./xp-session.sh overlay NAME          a disk on top of the clean install, for one driver
#                                         ($XP_DIR/xp-NAME.qcow2); use it with DISK=
#   ./xp-session.sh make-cd DIR [ISO]     an ISO of a folder (drivers, tools) [$XP_DIR/cd.iso]
#   ./xp-session.sh run LABEL             a session, as vortex-session.sh run (traced unless TRACE=0)
#   ./xp-session.sh mark "TEXT"           marker, from a second terminal
#   ./xp-session.sh list-inputs | test-rec
#
# Settings (besides vortex-session.sh's own, which all apply):
#   XP_DIR    [~/xp-qemu]   XP_DISK [$XP_DIR/xp.qcow2]   XP_ISO [$XP_DIR/xpsp3.iso]
#   QEMU_IMG  [qemu-img next to $QEMU, else on the PATH]
# For XP the VM gets QEMU's standard VGA (VGA=std; XP freezes on the Cirrus default),
# 1 GB (MEM), a USB tablet for the mouse (TABLET=1) and, with KD=PORT,
# COM1 on a TCP port for WinDbg. DISK defaults to the clean install; use an overlay for
# each driver so the install itself stays clean.

set -u
here=$(cd "$(dirname "$0")" && pwd)
SESSION=${SESSION:-$here/vortex-session.sh}
XP_DIR=${XP_DIR:-$HOME/xp-qemu}
XP_DISK=${XP_DISK:-$XP_DIR/xp.qcow2}
XP_ISO=${XP_ISO:-$XP_DIR/xpsp3.iso}
QEMU=${QEMU:-$HOME/qemu/build/qemu-system-i386}
if [ -z "${QEMU_IMG:-}" ]; then
    QEMU_IMG=$(dirname "$QEMU")/qemu-img
    [ -x "$QEMU_IMG" ] || QEMU_IMG=$(command -v qemu-img || echo qemu-img)
fi

die()  { echo "ERROR: $*" >&2; exit 1; }
note() { echo ">> $*"; }
[ -x "$SESSION" ] || [ -f "$SESSION" ] || die "vortex-session.sh not found at $SESSION (set SESSION=)"

export DISK=${DISK:-$XP_DISK}
export MEM=${MEM:-1024}
export TABLET=${TABLET:-1}
export VGA=${VGA:-std}          # XP froze twice on the default Cirrus adapter
export QEMU

case "${1:-}" in
    iso)
        dev=${2:-/dev/sr0}
        mkdir -p "$XP_DIR"
        [ -e "$dev" ] || die "no drive at $dev"
        note "copying $dev to $XP_ISO (sudo, for the drive)"
        sudo dd if="$dev" of="$XP_ISO" bs=2048 status=progress conv=noerror || die "copy failed"
        sudo chown "$(id -u):$(id -g)" "$XP_ISO"
        ls -l "$XP_ISO" ;;
    create)
        mkdir -p "$XP_DIR"
        [ -e "$XP_DISK" ] && die "$XP_DISK already exists"
        "$QEMU_IMG" create -f qcow2 "$XP_DISK" "${2:-20G}" ;;
    install)
        [ -f "$XP_ISO" ] || die "no XP disc image at $XP_ISO (./xp-session.sh iso)"
        [ -f "$XP_DISK" ] || die "no disk at $XP_DISK (./xp-session.sh create)"
        note "Installing to $XP_DISK. Setup reboots several times; when it does, let it boot"
        note "from the hard disk (do not press a key at 'Press any key to boot from CD')."
        DISK=$XP_DISK PERSIST=1 TRACE=0 BOOT_CD=1 EXTRA_CD=$XP_ISO "$SESSION" run xp-install ;;
    overlay)
        [ -n "${2:-}" ] || die "usage: $0 overlay NAME"
        o="$XP_DIR/xp-${2//[^A-Za-z0-9._-]/_}.qcow2"
        [ -e "$o" ] && die "$o already exists"
        "$QEMU_IMG" create -f qcow2 -b "$XP_DISK" -F qcow2 "$o" && note "made $o; use DISK=$o"
        note "don't boot $XP_DISK itself with PERSIST=1 from now on, or the overlays stop matching it" ;;
    make-cd)
        [ -d "${2:-}" ] || die "usage: $0 make-cd DIR [ISO]"
        out=${3:-$XP_DIR/cd.iso}
        command -v genisoimage >/dev/null || die "genisoimage missing (sudo apt install genisoimage)"
        genisoimage -quiet -J -r -V "$(basename "$2" | tr -cd 'A-Za-z0-9_' | cut -c1-16)" -o "$out" "$2" && ls -l "$out" ;;
    run|mark|list-inputs|test-rec)
        exec "$SESSION" "$@" ;;
    *) sed -n '2,26p' "$0" ;;
esac
