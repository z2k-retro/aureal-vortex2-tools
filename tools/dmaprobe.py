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
  sudo ./dmaprobe.py more [--out FILE.npz] [--log FILE]
        five follow-ups in one run (about 1 minute), each also on its own as a command:
          formats   every format code (control bits 17-14, 0-15) on a byte ramp (byte at offset o
                    = o & 0xff), mono, and codes 1 and 8 in stereo: the first output samples show
                    how each code reads the bytes (8 or 16 bit, signed, a-law, mu-law, order).
          pagebit   the page nibble's bit 3 (the driver always sets it; meaning unknown) cleared
                    on every page, against set.
          end       a two-page stream whose second page has no carry-on, with and without the
                    page interrupt (control bit 12): what plays after the end, and when the
                    interrupt-source word (0x2a000) and the status word change, against the output.
          status    the status word (0x27e00 + ch * 4) read as fast as possible while a stream
                    plays, mono and stereo: every change, against the output sample.
          fiforam   no playback: DMA fills a FIFO and the FIFO's memory is read back, for stream
                    channel 25 and wavetable channels 0, 32 and 63, with pages 64, 66 and 128 bytes
                    before a 4 KB boundary and the control word's start offset putting the first
                    fetch on the boundary or across it: does the wavetable engine wrap too?
  Any command: --trigger 0x42061 first writes the FIFO trigger register (0x17000) with the
        Win98 driver's value (it is left at the card's own value otherwise; run 3: with that, every
        fetch was a 64-byte burst, where the driver's traces show 18-sample fetches). The old value
        is logged and put back at the end.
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


# ================================================================ follow-ups
import bisect

WT_BASE, WT_CFG, WT_CTRL, WT_START, WT_STAT = 0x27000, 0x27600, 0x27900, 0x27b00, 0x27d00
WT_FIFO_PC, WT_FIFO_DATA = 0x16000, 0x10000
IRQ_SOURCE = 0x2a000
NIB = (0xd, 0xe, 0xf, 0xc)


def regs_for(wt):
    if wt:
        return dict(base=WT_BASE, cfg=WT_CFG, ctrl=WT_CTRL, start=WT_START, stat=WT_STAT, pc=WT_FIFO_PC, data=WT_FIFO_DATA)
    return dict(base=BASE, cfg=CFG, ctrl=CTRL, start=START, stat=STAT, pc=FIFO_PC, data=FIFO_DATA)


def dma_start2(bar, log, ch, offs, sizes, nibs=NIB, ctrl=0x22000, stereo=False, wt=False):
    """dma_start with every page's size and nibble given, the control word given, and either engine"""
    R = regs_for(wt); w = sp.w
    for i in range(64):
        bar.wr(R['data'] + 0x100 * ch + 4 * i, 0)
    w(bar, log, R['pc'] + 4 * ch, 0x42000 if stereo else 0x41000, 'fifo: set up')
    sz = [x - 1 for x in sizes]
    w(bar, log, R['base'] + 0x10 * ch, IOVA + offs[0], 'base 0')
    w(bar, log, R['start'] + 4 * ch, 0, 'start page 0')
    w(bar, log, R['ctrl'] + 4 * ch, ctrl, 'control')
    w(bar, log, R['cfg'] + 8 * ch, (nibs[0] << 28) | (nibs[1] << 24) | (sz[0] << 12) | sz[1], 'cfg pages 0/1')
    w(bar, log, R['base'] + 0x10 * ch + 4, IOVA + offs[1], 'base 1')
    w(bar, log, R['cfg'] + 8 * ch + 4, (nibs[2] << 28) | (nibs[3] << 24) | (sz[2] << 12) | sz[3], 'cfg pages 2/3')
    w(bar, log, R['base'] + 0x10 * ch + 8, IOVA + offs[2], 'base 2')
    w(bar, log, R['base'] + 0x10 * ch + 12, IOVA + offs[3], 'base 3')
    w(bar, log, R['ctrl'] + 4 * ch, ctrl, 'control again')
    pc = bar.rd(R['pc'] + 4 * ch)
    w(bar, log, R['pc'] + 4 * ch, 0x42032 if stereo else (pc & 0xfffff) | 0x10, 'fifo: run')


def dma_stop2(bar, log, ch, wt=False):
    R = regs_for(wt)
    sp.w(bar, log, R['pc'] + 4 * ch, 0, 'fifo: off')
    sp.w(bar, log, R['ctrl'] + 4 * ch, 0, 'control: off')


def capture2(bar, watch=(), dur=0.03):
    """edgeprobe's capture, also reading the words in `watch` on every pass; returns the output,
    missed count, and for each watched word its changes as (output sample index, value)"""
    k = sp.SRC_K
    PAR6, DB0, DB1 = sp.SRC_CHANNEL_PARAMS[6] + 4 * k, sp.SRC_OUTPUT_DOUBLE_BUFFER + 8 * k, sp.SRC_OUTPUT_DOUBLE_BUFFER + 8 * k + 4
    rd, wr = bar.rd, bar.wr
    raw, wraw = [], {a: [] for a in watch}
    last = {a: None for a in watch}
    wr(sp.VDB_ACTIVE_SR, rd(sp.VDB_ACTIVE_SR) | (1 << sp.RATE))
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < dur:
        raw.append((rd(PAR6), rd(DB0), rd(DB1)))
        for a in watch:
            v = rd(a)
            if v != last[a]:
                wraw[a].append((len(raw) - 1, v)); last[a] = v
    order, seen, first_raw = [], {}, []
    for ri, (p6, v0, v1) in enumerate(raw):
        rptr = (p6 >> 8) & 0xff
        if not order or order[-1] != rptr:
            order.append(rptr); seen[len(order) - 1] = (sp.s16(v0 & 0xffff), sp.s16(v1 & 0xffff)); first_raw.append(ri)
    resp, words = [], []
    for i in range(len(order)):
        w0, w1 = seen[i]
        if i == 0:
            resp.append(w0); words.append(0); continue
        p0, p1 = seen[i - 1]
        if w0 != p0 and w1 == p1:
            resp.append(w0); words.append(0)
        elif w1 != p1 and w0 == p0:
            resp.append(w1); words.append(1)
        else:
            wi = 1 - words[-1]
            resp.append(w1 if wi else w0); words.append(wi)
    steps = [(order[i + 1] - order[i]) & 0xff for i in range(len(order) - 1)]
    changes = {hex(a): [(bisect.bisect_right(first_raw, ri) - 1, hex(v)) for ri, v in ev] for a, ev in wraw.items()}
    return resp, sum(x - 1 for x in steps if x > 1), changes


def play(bar, quiet, ch, fill, offs, sizes, nibs=NIB, ctrl=0x22000, stereo=False, side='left', watch=(), pre=None):
    fill()
    sp.setup(bar, quiet, 0, 13, 0x4000, pattern=[0] * 64)
    sp.w(bar, quiet, sp.FIFO_VDB_CHANNEL_PC + 4 * sp.FIFO_IN, 0, 'fifo 0 off')
    if stereo:
        ins = {0: 0x08, 1: 0x80} if side == 'left' else {0: 0x80, 1: 0x08}
        pairs = [(ch, 0x50), (ch, 0x51), (0x30, S)]
    else:
        ins, pairs = {0: 0x08}, [(ch, 0x50), (0x30, S)]
    rp.mixer(bar, quiet, 0, ins)
    rp.routes(bar, quiet, pairs)
    if pre:
        pre()
    dma_start2(bar, quiet, ch, offs, sizes, nibs, ctrl, stereo)
    time.sleep(0.002)
    r, missed, changes = capture2(bar, watch)
    dma_stop2(bar, quiet, ch)
    rp.unroute(bar, pairs)
    rp.mixer_off(bar, quiet)
    sp.clear(bar, quiet)
    return r, missed, changes


def runs(r, n=60):
    return ep.summarize([v for v in r][:n * 4])[:n]


def aligned4(size=0x200):
    return [0x1000 * (2 * k + 1) for k in range(4)], [size] * 4


def fill_bytes(dma):
    def f():
        dma.mm[:] = bytes((o & 0xff) for o in range(BUFSZ))
    return f


def t_formats(bar, log, quiet, dma, rows, names, ch=25):
    offs, sizes = aligned4(0x400)
    cases = [(f, False) for f in range(16)] + [(1, True), (8, True)]
    for f, stereo in cases:
        for side in (('left', 'right') if stereo else ('left',)):
            ctrl = (f << 14) | 0x2000
            r, missed, ch_ = play(bar, quiet, ch, fill_bytes(dma), offs, sizes, ctrl=ctrl, stereo=stereo, side=side,
                                  watch=(STAT + 4 * ch,))
            st = next((i for i, v in enumerate(r) if v), None)
            body = r[st:] if st is not None else []
            name = f'format {f}' + (f', stereo {side}' if stereo else ', mono')
            log(event='format', case=name, code=f, ctrl=hex(ctrl), missed=missed, samples=len([v for v in body if v]),
                first=[v for v in body[:48]], stat=ch_[hex(STAT + 4 * ch)][:6])
            rows.append((r + [0] * 1600)[:1600]); names.append(name)


def t_pagebit(bar, log, quiet, dma, rows, names, ch=25):
    offs, sizes = aligned4()
    for label, nibs in (('bit 3 set (driver)', NIB), ('bit 3 clear', tuple(n & 7 for n in NIB)),
                        ('bit 3 clear on page 1 only', (NIB[0], NIB[1] & 7, NIB[2], NIB[3]))):
        r, missed, ch_ = play(bar, quiet, ch, lambda: dma.fill(), offs, sizes, nibs=nibs, watch=(STAT + 4 * ch,))
        res = analyse(r, offs, sizes[0], False, None)
        log(event='pagebit', case=label, nibbles=[hex(n) for n in nibs], missed=missed, stat=ch_[hex(STAT + 4 * ch)][:8], **res)
        rows.append((r + [0] * 1600)[:1600]); names.append('pagebit ' + label)


def t_end(bar, log, quiet, dma, rows, names, ch=25):
    offs = [0x1000, 0x3000, 0x5000, 0x7000]
    sizes = [0x100, 0x100, 0x100, 0x100]
    nibs = (0xd, 0x8, 0x0, 0x0)          # page 0 carries on to 1; page 1 ends (no carry)
    for label, ctrl in (('no interrupt', 0x22000), ('page interrupt on (bit 12)', 0x23000)):
        src0 = bar.rd(IRQ_SOURCE)
        r, missed, ch_ = play(bar, quiet, ch, lambda: dma.fill(), offs, sizes, nibs=nibs, ctrl=ctrl,
                              watch=(IRQ_SOURCE, STAT + 4 * ch, FIFO_PC + 4 * ch))
        src1 = bar.rd(IRQ_SOURCE)
        bar.wr(IRQ_SOURCE, src1 & ~0x4000)
        src2 = bar.rd(IRQ_SOURCE)
        vals = [v for v in r if v][2:]
        addrs = [hex((abs(v) - 1) * 2) for v in vals]
        st = next((i for i, v in enumerate(r) if v), 0)
        log(event='end', case=label, ctrl=hex(ctrl), missed=missed, first_output=st,
            addr_first=addrs[:3], addr_last=addrs[-3:], samples=len(vals),
            tail=runs(r[st:])[-6:], irq_source_before=hex(src0), irq_source_after=hex(src1),
            irq_source_after_writing_it_back=hex(src2),
            irq_changes=ch_[hex(IRQ_SOURCE)][:12], stat_changes=ch_[hex(STAT + 4 * ch)][:60],
            fifo_pc_changes=ch_[hex(FIFO_PC + 4 * ch)][:20])
        rows.append((r + [0] * 1600)[:1600]); names.append('end ' + label)


def t_status(bar, log, quiet, dma, rows, names, ch=25):
    offs, sizes = aligned4()
    for stereo in (False, True):
        r, missed, ch_ = play(bar, quiet, ch, lambda: dma.fill(stereo_base=offs[0] if stereo else None),
                              offs, sizes, stereo=stereo, watch=(STAT + 4 * ch,))
        ev = ch_[hex(STAT + 4 * ch)]
        hist = {}
        for _, v in ev:
            v = int(v, 16)
            key = hex(v & 0xfff00000)
            hist[key] = hist.get(key, 0) + 1
        st = next((i for i, v in enumerate(r) if v), 0)
        log(event='status', case='stereo' if stereo else 'mono', missed=missed, first_output=st, changes=len(ev),
            upper_bits_histogram=hist, first_changes=ev[:200])
        rows.append((r + [0] * 1600)[:1600]); names.append('status ' + ('stereo' if stereo else 'mono'))


def t_fiforam(bar, log, quiet, dma):
    # run 3: with nothing playing, DMA fetched one 64-byte burst from the page start and stopped,
    # so a crossing later in the page was never reached. The control word's offset field
    # (bits 11-0) starts the stream part-way into page 0: with the offset at the page's distance
    # to the boundary, the first fetch starts on it; 32 bytes less, the first fetch straddles it.
    cases = [(0x40, 0x40), (0x80, 0x80), (0x42, 0x42), (0x40, 0x20), (0x80, 0x60), (0x40, 0)]
    for wt, ch in ((False, 25), (True, 0), (True, 32), (True, 63)):
        R = regs_for(wt)
        for off, start in cases:
            offs = [0x1000 * (2 * k + 1) - off for k in range(4)]
            dma.fill()
            dma_start2(bar, quiet, ch, offs, [0x400] * 4, wt=wt, ctrl=0x22000 | start)
            time.sleep(0.005)
            words = [bar.rd(R['data'] + 0x100 * ch + 4 * i) for i in range(64)]
            pc, stv = bar.rd(R['pc'] + 4 * ch), bar.rd(R['stat'] + 4 * ch)
            dma_stop2(bar, quiet, ch, wt)
            addrs = [((w & 0xffff) - 1) * 2 if w & 0xffff else None for w in words]
            rel = [(a - (0x1000 - off) if a is not None else None) for a in addrs]   # offset from page 0's start
            jumps = [(i, hex(addrs[i - 1]), hex(addrs[i])) for i in range(1, 64)
                     if addrs[i] is not None and addrs[i - 1] is not None and addrs[i] != addrs[i - 1] + 2]
            log(event='fiforam', engine='wavetable' if wt else 'stream', ch=ch, start_before_4k=off, offset_field=start,
                fifo_pc=hex(pc), stat=hex(stv), filled=sum(1 for a in addrs if a is not None),
                words_from_page_start=rel[:64], jumps=jumps,
                wrapped=any(int(b, 16) == int(a, 16) + 2 - 0x1000 for _, a, b in jumps))


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ''
    if cmd not in ('check', 'wrap', 'starts', 'clear', 'more', 'formats', 'pagebit', 'end', 'status', 'fiforam'):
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
        for ch in range(64):
            bar.wr(0x16000 + 4 * ch, 0); bar.wr(0x27900 + 4 * ch, 0)
        rp.mixer_off(bar, log); sp.clear(bar, log)
        bus_master(False, log)
        return
    dma = Dma(log)
    bus_master(True, log)
    TRIG = 0x17000
    trig_old = bar.rd(TRIG)
    if '--trigger' in sys.argv:
        sp.w(bar, log, TRIG, sp.arg('--trigger', 0x42061), 'FIFO trigger (Win98 driver value)')
    log(event='fifo_trigger', old=hex(trig_old), now=hex(bar.rd(TRIG)))
    import numpy as np
    rows, names = [], []
    try:
        if cmd in ('more', 'formats', 'pagebit', 'end', 'status', 'fiforam'):
            for c, fn in (('formats', t_formats), ('pagebit', t_pagebit), ('end', t_end), ('status', t_status)):
                if cmd in (c, 'more'):
                    fn(bar, log, quiet, dma, rows, names)
            if cmd in ('fiforam', 'more'):
                t_fiforam(bar, log, quiet, dma)
        elif cmd == 'starts':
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
        bar.wr(TRIG, trig_old)
        bus_master(False, log)
        dma.close()
    path = sp.arg('--out', f'dmaprobe-{cmd}.npz', str)
    np.savez(path, rows=np.array(rows), names=np.array(names))
    log(event='saved', path=path)


if __name__ == '__main__':
    main()
