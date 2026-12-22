#!/usr/bin/env python3
"""patch2559: two fixes for Aureal's last Windows 2000 driver (2559), which also runs on
Windows XP (Z2k Retro, Aureal Vortex 2 project).

1. Stereo buffers it has no room to play.
The Vortex 2 has 16 sample-rate converters and a stereo stream takes two. The 2559 driver
claims them only when a stream starts, so it accepts any number of stereo buffers and
then fails at Play, when a game can no longer fall back to software mixing. The driver
built into Windows XP checks first. This adds a check of our own when a stream is made:

  refuse if  free converters - 2 x (stereo playback streams that hold none yet) < 2

Mono streams, recording and compressed audio are left alone (mono streams move to
wavetable voices when the converters run out, which XP's built-in driver does not do).

2. The 17th 3D sound. The chip places 16 sounds in 3D. The driver has code to play further
ones as panned 2D sounds (CVort3dWave::Render2d), but its set-up routine gives up when the
16 slots are taken, before that code can be reached, so a 17th 3D sound is silent. The
patch sends the set-up on to the ordinary path: a free converter, else a wavetable voice.

The input is your own copy of the driver: Admaud30.sys from the 2559 package, or
au8830.sys from the "2568" package, which is the same file. It is not changed; the
patched copy goes to a new file. This script contains no Aureal code.

  python3 patch2559.py Admaud30.sys patched/Admaud30.sys
"""
import hashlib, os, struct, sys

MD5 = "19c2658f202c1c4297b9e0ddbbae5f0f"
HOOK = 0x10eeb                    # in CAdmRm::AcquireAdmObject, before the stream is allocated
HOOK_OLD = bytes.fromhex("685354524d")
HOOK_NEW = bytes.fromhex("e920ee0100")
SLOTS = 0x323a9                   # in CAdbTopology::SetupTopology, where no 3D slot was free
SLOTS_OLD = bytes.fromhex("5f5e5db80a")
SLOTS_NEW = bytes.fromhex("e991020000")
CAVE = 0x2fd10                    # CDmaCore::PurgeScheduledBuffers, which nothing calls
CAVE_CODE = bytes.fromhex(
    "837c2444000f85e10000008b54242885d20f84d500000066837a40010f85ca00000066837a42"
    "020f82bf0000008b461c85c00f84b40000008b404085c00f84a90000008b400485c00f849e00"
    "00008b80b400000085c00f84900000008b80c800000085c00f848200000031ff6a1059837808"
    "0075014783c0104975f355568b742428e8000000005d8b4e28ff956905fdff88c38d56188b02"
    "39d074338b48fc8b0085c974f383790c0074ed83b99c0000000075e48b491885c974dd668379"
    "400175d60fb7494283f90272cd29cfebc98b4e2888daff958105fdff5e5d8b5424280fb75242"
    "39d70f8ce310feff685354524de9ea10feff")


def pe_checksum(b, field):
    s = 0
    for i in range(0, len(b) + len(b) % 2, 2):
        if field <= i < field + 4:
            continue
        s += int.from_bytes(b[i:i + 2], "little")
        s = (s & 0xffff) + (s >> 16)
    return ((s & 0xffff) + (s >> 16)) + len(b)


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    src, dst = sys.argv[1:]
    b = bytearray(open(src, "rb").read())
    if hashlib.md5(b).hexdigest() != MD5:
        sys.exit("%s is not the unmodified 2559 driver (md5 %s expected)" % (src, MD5))
    if os.path.exists(dst) and os.path.samefile(src, dst):
        sys.exit("write the patched driver to a different file")
    assert b[HOOK:HOOK + 5] == HOOK_OLD
    b[HOOK:HOOK + 5] = HOOK_NEW
    assert b[SLOTS:SLOTS + 5] == SLOTS_OLD
    b[SLOTS:SLOTS + 5] = SLOTS_NEW
    b[CAVE:CAVE + len(CAVE_CODE)] = CAVE_CODE
    field = struct.unpack_from("<I", b, 0x3c)[0] + 24 + 64
    struct.pack_into("<I", b, field, pe_checksum(b, field))   # Windows checks it for drivers
    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    open(dst, "wb").write(b)
    print("wrote %s  md5 %s" % (dst, hashlib.md5(b).hexdigest()))


if __name__ == "__main__":
    main()
