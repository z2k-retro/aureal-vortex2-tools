#!/usr/bin/env python3
"""Stream DMA channels reading pages that cross a 4 KB boundary, on an idle card, from the Linux host.

Run on the X79 host with the card bound to vfio-pci and no VM running, like srcprobe.py.
Needs srcprobe.py, restprobe.py, xtprobe.py and edgeprobe.py beside it.

Reported (Zan, for the AU8830 A2 and B0): stream (ADB) DMA channels 26 and 27 wrap at a 4 KB
boundary instead of crossing it, giving clicks, repeated samples and swapped stereo. The Win98
driver never programs a page that crosses 4 KB (it splits its pages there), so no driver test can
show it; this programs the channels directly.

  sudo ./dmaprobe.py check [--log FILE]
        set up DMA only: open the card's VFIO group, map a 32 KB host buffer for the card at bus
        address 0x10000000, turn on bus mastering, and run one aligned capture on channel 25.
        If this does not play the buffer, the rest cannot work; send the log.
  sudo ./dmaprobe.py wrap [--ch 2-31 | --ch 25,26,27] [--out FILE.npz] [--log FILE]
        mono: every channel (default 2-31) plays four 512-byte pages, each starting 128 bytes
        before a 4 KB boundary; then 24-28 with the same pages aligned (no crossing). Stereo:
        25-28 with pages starting 128 and 130 bytes before the boundary (the second puts the
        boundary in the middle of a frame), read one side at a time. About 1 minute.
  sudo ./dmaprobe.py starts [--ch 25,3] [--out FILE.npz] [--log FILE]
        where exactly the wrap happens: 1 KB pages starting 2, 4, ... 256 bytes before the
        boundary (mono), and a few starts in stereo, on channels 25 and 3. For each, the address
        where the wrap took effect, against the guess from the first run: the chip fetches in
        bursts of B bytes counted from the page start, and a burst that starts past the boundary
        has its address taken within the page's own 4 KB block (B = 64 fitted run 1). The summary
        lists, for B = 16, 32, 64, 128 and 256, how many starts that rule predicts exactly.
        About 1 minute.
  sudo ./dmaprobe.py clear      stop the channels, undo the routes, turn bus mastering off

How it reads: every 16-bit word in the buffer holds its own address ((offset >> 1) + 1, and in
the stereo cases negative for right-channel words), the stream goes FIFO -> mixer 0 -> converter 0
at ratio 1 and is read as it runs (as in restprobe's mix and edgeprobe), so each output sample
names the address it was fetched from. A channel that crosses correctly runs straight on into
the next block; one that wraps jumps back 4096 bytes, to the start of the block it was in.
Each capture is 30 ms (about 1,400 samples, five or six crossings).

Channels 0 and 1 are not tested: the probes' capture chain uses FIFOs 0 and 1.
"""
import ctypes
import fcntl
import importlib.util
import mmap
import os
import struct
import sys
import time

here = os.path.dirname(os.path.abspath(__file__))


def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(here, name + '.py'))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


ep = load('edgeprobe')
sp, rp = ep.sp, ep.rp

IOVA, BUFSZ = 0x10000000, 0x8000
BASE, CFG, CTRL, START, STAT = 0x27400, 0x27800, 0x27a00, 0x27c00, 0x27e00
FIFO_PC, FIFO_DATA = 0x16100, 0x14000
S = sp.SRC_DSTADDR

# VFIO (linux/vfio.h)
VFIO_GET_API_VERSION = 0x3B64
VFIO_CHECK_EXTENSION = 0x3B65
VFIO_SET_IOMMU = 0x3B66
VFIO_GROUP_GET_STATUS = 0x3B67
VFIO_GROUP_SET_CONTAINER = 0x3B68
VFIO_IOMMU_MAP_DMA = 0x3B71
VFIO_IOMMU_UNMAP_DMA = 0x3B72
VFIO_TYPE1_IOMMU, VFIO_TYPE1v2_IOMMU = 1, 3


class Dma:
    """A host buffer the card can read at IOVA, through the card's VFIO group."""

    def __init__(self, log):
        dev = f'/sys/bus/pci/devices/{sp.DEV}'
        group = os.path.basename(os.readlink(f'{dev}/iommu_group'))
        self.container = os.open('/dev/vfio/vfio', os.O_RDWR)
        self.group = os.open(f'/dev/vfio/{group}', os.O_RDWR)
        api = fcntl.ioctl(self.container, VFIO_GET_API_VERSION)
        st = bytearray(struct.pack('II', 8, 0))
        fcntl.ioctl(self.group, VFIO_GROUP_GET_STATUS, st)
        flags = struct.unpack('II', st)[1]
        log(event='vfio', group=group, api=api, group_flags=flags,
            viable=bool(flags & 1), others_in_group=os.listdir(f'/sys/kernel/iommu_groups/{group}/devices'))
        if not flags & 1:
            raise SystemExit('the IOMMU group is not viable: every device in it must be bound to vfio-pci')
        fcntl.ioctl(self.group, VFIO_GROUP_SET_CONTAINER, bytearray(struct.pack('i', self.container)))
        t = VFIO_TYPE1v2_IOMMU if fcntl.ioctl(self.container, VFIO_CHECK_EXTENSION, VFIO_TYPE1v2_IOMMU) else VFIO_TYPE1_IOMMU
        fcntl.ioctl(self.container, VFIO_SET_IOMMU, t)
        self.mm = mmap.mmap(-1, BUFSZ, mmap.MAP_SHARED | mmap.MAP_ANONYMOUS, mmap.PROT_READ | mmap.PROT_WRITE)
        self.va = ctypes.addressof(ctypes.c_char.from_buffer(self.mm))
        m = bytearray(struct.pack('IIQQQ', 32, 3, self.va, IOVA, BUFSZ))   # read | write
        fcntl.ioctl(self.container, VFIO_IOMMU_MAP_DMA, m)
        log(event='dma_mapped', iommu_type=t, iova=hex(IOVA), size=hex(BUFSZ))

    def fill(self, stereo_base=None):
        """word at offset o: (o >> 1) + 1; with stereo_base, negative where (o - base) % 4 == 2."""
        words = []
        for o in range(0, BUFSZ, 2):
            v = (o >> 1) + 1
            if stereo_base is not None and (o - stereo_base) % 4 == 2:
                v = -v
            words.append(v & 0xffff)
        self.mm[:] = struct.pack(f'<{len(words)}H', *words)

    def close(self):
        try:
            fcntl.ioctl(self.container, VFIO_IOMMU_UNMAP_DMA, bytearray(struct.pack('IIQQ', 24, 0, IOVA, BUFSZ)))
        except OSError:
            pass
        os.close(self.group); os.close(self.container)


def bus_master(on, log):
    with open(f'/sys/bus/pci/devices/{sp.DEV}/config', 'r+b') as f:
        f.seek(4); cmd = int.from_bytes(f.read(2), 'little')
        new = (cmd | 6) if on else (cmd & ~4)
        f.seek(4); f.write(new.to_bytes(2, 'little'))
        f.seek(4); back = int.from_bytes(f.read(2), 'little')
    log(event='pci_command', before=hex(cmd), after=hex(back))


def pages_for(off, aligned=False, size=0x200):
    """four 512-byte pages, page k in blocks 2k/2k+1: starting `off` bytes before the boundary
    between them, or (aligned) at the start of block 2k+1"""
    return [(0x1000 * (2 * k + 1) if aligned else 0x1000 * (2 * k + 1) - off) for k in range(4)], size


def dma_start(bar, log, ch, offs, size, stereo):
    """The driver's own order (chantest trace, channel 8): base 0, start page 0, control,
    the configuration words and the other bases, control again, then the FIFO."""
    w = sp.w
    for i in range(64):
        bar.wr(FIFO_DATA + 0x100 * ch + 4 * i, 0)
    w(bar, log, FIFO_PC + 4 * ch, 0x42000 if stereo else 0x41000, 'fifo: set up (driver value)')
    nib = (0xd, 0xe, 0xf, 0xc)                 # carry on, next page 1, 2, 3, 0 (bit 3 as the driver)
    sz = size - 1
    w(bar, log, BASE + 0x10 * ch, IOVA + offs[0], 'base 0')
    w(bar, log, START + 4 * ch, 0, 'start page 0')
    w(bar, log, CTRL + 4 * ch, 0x22000, 'control: 16-bit, play')
    w(bar, log, CFG + 8 * ch, (nib[0] << 28) | (nib[1] << 24) | (sz << 12) | sz, 'cfg pages 0/1')
    w(bar, log, BASE + 0x10 * ch + 4, IOVA + offs[1], 'base 1')
    w(bar, log, CFG + 8 * ch + 4, (nib[2] << 28) | (nib[3] << 24) | (sz << 12) | sz, 'cfg pages 2/3')
    w(bar, log, BASE + 0x10 * ch + 8, IOVA + offs[2], 'base 2')
    w(bar, log, BASE + 0x10 * ch + 12, IOVA + offs[3], 'base 3')
    w(bar, log, CTRL + 4 * ch, 0x22000, 'control again')
    pc = bar.rd(FIFO_PC + 4 * ch)
    w(bar, log, FIFO_PC + 4 * ch, 0x42032 if stereo else (pc & 0xfffff) | 0x10, 'fifo: run (driver value)')


def dma_stop(bar, log, ch):
    sp.w(bar, log, FIFO_PC + 4 * ch, 0, 'fifo: off')
    sp.w(bar, log, CTRL + 4 * ch, 0, 'control: off')


def analyse(r, offs, size, stereo, side):
    """turn output samples into addresses and classify every jump"""
    step = 4 if stereo else 2
    vals = [v for v in r if v]
    # check run 1: the capture's first two samples are left over from before the stream
    # (0x117e twice, then the page's start); drop them
    vals = vals[2:]
    if not vals:
        return dict(samples=0)
    addrs = [(abs(v) - 1) * 2 for v in vals]
    wrong_side = sum(1 for v in vals if (v < 0) != (side == 'right')) if stereo else 0
    ends = {o + size - step + (2 if (stereo and side == 'right') else 0): k for k, o in enumerate(offs)}
    kinds = {'straight': 0, 'page': 0, 'crossed 4K': 0, 'WRAP 4K': 0, 'other': 0}
    events, deltas = [], {}
    for a, b in zip(addrs, addrs[1:]):
        if b != a + step:
            deltas[b - a] = deltas.get(b - a, 0) + 1
        if b == a + step:
            kinds['straight'] += 1
            if (a // 0x1000) != (b // 0x1000):
                kinds['crossed 4K'] += 1
            continue
        if a in ends:
            nxt = offs[(ends[a] + 1) % 4] + (2 if (stereo and side == 'right') else 0)
            if b == nxt:
                kinds['page'] += 1
                continue
        if (a + step) % 0x1000 < step and b == a + step - 0x1000:
            kinds['WRAP 4K'] += 1
        else:
            kinds['other'] += 1
        if len(events) < 12:
            events.append((hex(a), hex(b)))
    return dict(samples=len(vals), first=hex(addrs[0]), wrong_side=wrong_side, events=events,
                jumps=sorted(deltas.items(), key=lambda x: -x[1])[:8], **kinds)


def wrap_points(r, stereo):
    """addresses (offset from the 4 KB boundary) where a 4096-byte jump back took effect"""
    step = 4 if stereo else 2
    addrs = [(abs(v) - 1) * 2 for v in [v for v in r if v][2:]]
    pts = []
    for a, b in zip(addrs, addrs[1:]):
        if b == a + step - 0x1000:
            pts.append(((a + step) & 0xfff) if (a + step) & 0xfff < 0x800 else ((a + step) & 0xfff) - 0x1000)
    return sorted(set(pts))


def one(bar, log, quiet, dma, ch, off, aligned, stereo, side, rows, names, size=0x200):
    offs, size = pages_for(off, aligned, size)
    dma.fill(stereo_base=offs[0] if stereo else None)
    sp.setup(bar, quiet, 0, 13, 0x4000, pattern=[0] * 64)
    sp.w(bar, quiet, sp.FIFO_VDB_CHANNEL_PC + 4 * sp.FIFO_IN, 0, 'fifo 0 off (not used here)')
    if stereo:
        ins = {0: 0x08, 1: 0x80} if side == 'left' else {0: 0x80, 1: 0x08}
        pairs = [(ch, 0x50), (ch, 0x51), (0x30, S)]
    else:
        ins, pairs = {0: 0x08}, [(ch, 0x50), (0x30, S)]
    rp.mixer(bar, quiet, 0, ins)
    rp.routes(bar, quiet, pairs)
    dma_start(bar, quiet, ch, offs, size, stereo)
    time.sleep(0.002)
    st0 = bar.rd(STAT + 4 * ch)
    r, _, missed = ep.capture(bar, quiet, (), dur=0.03)
    st1, pc1 = bar.rd(STAT + 4 * ch), bar.rd(FIFO_PC + 4 * ch)
    dma_stop(bar, quiet, ch)
    rp.unroute(bar, pairs)
    rp.mixer_off(bar, quiet)
    sp.clear(bar, quiet)
    name = f'ch {ch}, {"stereo" if stereo else "mono"}, ' + ('aligned' if aligned else f'{off} bytes before 4K') + (f', {side}' if stereo else '')
    res = analyse(r, offs, size, stereo, side)
    res['wrap_at'] = wrap_points(r, stereo)
    log(event='wrap', case=name, ch=ch, missed=missed, stat_before=hex(st0), stat_after=hex(st1), fifo_pc=hex(pc1), **res)
    rows.append((r + [0] * 1600)[:1600]); names.append(name)
    return res


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ''
    if cmd not in ('check', 'wrap', 'starts', 'clear'):
        sys.exit(__doc__)
    if sp.vm_running():
        sys.exit('a QEMU process is running; stop the VM first (this needs the card idle)')
    sp.wake()
    bar = sp.Bar()
    if bar.rd(0x2a00c) == 0xffffffff:
        sys.exit('the card reads 0xffffffff; see srcprobe.py')
    log = sp.Log(sp.arg('--log', 'dmaprobe-log.jsonl', str))
    log(event='start', cmd=cmd, argv=sys.argv[1:], chip_ctrl=hex(bar.rd(0x2a00c)))
    if bar.rd(0x2a00c) & (1 << 21):
        sp.release(bar, log)
    quiet = sp.Log(os.devnull)
    if cmd == 'clear':
        for ch in range(2, 32):
            bar.wr(FIFO_PC + 4 * ch, 0); bar.wr(CTRL + 4 * ch, 0)
        rp.mixer_off(bar, log); sp.clear(bar, log)
        bus_master(False, log)
        return
    dma = Dma(log)
    bus_master(True, log)
    import numpy as np
    rows, names = [], []
    try:
        if cmd == 'starts':
            chans = [int(x) for x in sp.arg('--ch', '25,3', str).split(',')]
            fits = {B: 0 for B in (16, 32, 64, 128, 256)}
            table, total = [], 0
            cases = [(o, False, None) for o in range(2, 258, 2)] + \
                    [(o, True, sd) for o in (0x40, 0x42, 0x44, 0x46, 0x7c, 0x7e, 0x80, 0x82, 0xc4) for sd in ('left', 'right')]
            for ch in chans:
                for off, stereo, side in cases:
                    res = one(bar, log, quiet, dma, ch, off, False, stereo, side, rows, names, size=0x400)
                    got = res['wrap_at']
                    table.append((ch, off, 'stereo ' + side if stereo else 'mono', got))
                    total += 1
                    for B in fits:
                        pred = -(-off // B) * B - off           # first burst start at or past the boundary
                        if got == [pred + (2 if side == 'right' else 0)]:
                            fits[B] += 1
            log(event='summary_starts', cases=total, exact_fits_by_burst=fits,
                table=[f'ch {c} {kind} start {o} before: wraps at {g}' for c, o, kind, g in table])
        elif cmd == 'check':
            res = one(bar, log, log, dma, 25, 0, True, False, None, rows, names)
            ok = res.get('samples', 0) > 100 and res.get('other', 1) == 0
            log(event='check', ok=ok, note='DMA plays the host buffer' if ok else 'no clean playback: see the wrap line above')
        else:
            spec = sp.arg('--ch', '2-31', str)
            if '-' in spec:
                a, b = spec.split('-'); chans = list(range(int(a), int(b) + 1))
            else:
                chans = [int(x) for x in spec.split(',')]
            chans = [c for c in chans if 2 <= c <= 31]
            summary = {}
            for ch in chans:
                res = one(bar, log, quiet, dma, ch, 0x80, False, False, None, rows, names)
                summary[ch] = (res.get('WRAP 4K'), res.get('crossed 4K'), res.get('other'))
            log(event='summary_mono_crossing', per_channel_wrap_crossed_other=summary)
            for ch in [c for c in (24, 25, 26, 27, 28) if c in chans]:
                one(bar, log, quiet, dma, ch, 0, True, False, None, rows, names)
            for ch in [c for c in (25, 26, 27, 28) if c in chans]:
                for off in (0x80, 0x82):
                    for side in ('left', 'right'):
                        one(bar, log, quiet, dma, ch, off, False, True, side, rows, names)
    finally:
        bus_master(False, log)
        dma.close()
    path = sp.arg('--out', f'dmaprobe-{cmd}.npz', str)
    np.savez(path, rows=np.array(rows), names=np.array(names))
    log(event='saved', path=path)


if __name__ == '__main__':
    main()
