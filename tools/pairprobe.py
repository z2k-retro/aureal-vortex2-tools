#!/usr/bin/env python3
"""Can wavetable voices play stereo buffers, and how many voices play at once? (Z2k Retro)

Run on the X79 host with the card bound to vfio-pci and no VM running, like dmaprobe.py.
Needs srcprobe.py, restprobe.py, xtprobe.py, edgeprobe.py, dmaprobe.py and wtprobe.py beside it.

Why: a stream channel needs a sample-rate converter per side, and the chip has 16, so ordinary
stereo buffers stop at 8. The 64 wavetable voices convert rates themselves. The drivers traced so
far only play mono buffers on them. If a voice, or a pair, can play a stereo buffer, a driver
could offer many more than 8.

  sudo ./pairprobe.py stereo [--out FILE.npz] [--log FILE]
        an interleaved stereo buffer in host memory (left words positive and rising, right words
        their negatives), played by DMA on wavetable voice 40, alone or with its partner 41, with
        every mix of: the FIFO's stereo bit off or on, the pair's sync word (0x8090) 0 or 1, and
        48 kHz, 44.1 kHz and double-speed rates. Each case is read at four outputs: each voice's
        own, and the left and right of the pair the driver mixes from. The verdict per output:
          LEFT / RIGHT   only that side's samples, in order: the buffer was split
          MIXED          both sides in one output: not split
          silent
  sudo ./pairprobe.py sync [--log FILE]
        two voices, each with its own mono FIFO holding one impulse, started 0 and 0.3 ms apart,
        with the sync word 0 and 1: the distance between the impulses shows whether the word makes
        the two start together. If the buffer cannot be split in hardware, a driver could still
        copy left and right apart and play them on two voices, which needs this.
  sudo ./pairprobe.py voices [--out FILE.npz] [--log FILE]
        all 64 voices started, each with a constant level of its own, and every voice's output
        read in turn; then all 64 playing a ramp from host memory by DMA, each checked for skipped
        or repeated samples; then the mixed output with 1 to 32 voices of a half playing.
  sudo ./pairprobe.py all       the three in turn (about a minute)
  sudo ./pairprobe.py clear     stop every voice, undo the routes, bus mastering off
"""
import importlib.util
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


dm = load('dmaprobe')
sp, rp = dm.sp, dm.rp
wt = load('wtprobe')
wt.sp = sp                                    # one srcprobe instance for everything
S = sp.SRC_DSTADDR
IOVA = dm.IOVA
A, B = 40, 41                                 # an even/odd pair in the second half
OWN = 13104 / 16384                           # a voice's own output against its input (wtprobe own)
PC_STEREO = 2
WT_PC, WT_DATA = dm.WT_FIFO_PC, dm.WT_FIFO_DATA
NW = 1024                                     # words in the ring: 4 pages of 256
L_BASE, L_STEP = 800, 24                      # frame f: left 800 + 24 f, right its negative


def bank(v):
    return (v // 32) * 0x8000


def own(v):
    return (0x80 if v >= 32 else 0x40) + v % 32


def sync_addr(v):
    return bank(v) + 0x80 + ((v % 32) // 2) * 4


def quiet_all(bar):
    """every voice off and hard-muted (a cold card powers up with random words here)"""
    for v in range(64):
        bar.wr(WT_PC + 4 * v, 0)
        bar.wr(dm.WT_CTRL + 4 * v, 0)
        bar.wr(bank(v) + 0x200 + (v % 32) * 0x10 + 12, 0)
    for v in range(0, 64, 2):
        bar.wr(sync_addr(v), 0)
    for b in (0, 0x8000):
        bar.wr(b, 0x1aa3); bar.wr(b + 4, 0x00830000); bar.wr(b + 8, 0)
    time.sleep(0.002)                                  # a stopped channel plays out its FIFO first


def voice(bar, v, rate=0xa000, pan=0x3f):
    """voice v open at unity on the direct-stream pair, the driver's values, not yet started"""
    a = bank(v) + 0x200 + (v % 32) * 0x10
    bar.wr(bank(v) + 8, bar.rd(bank(v) + 8) | (1 << (v % 32)))
    bar.wr(a, 0xcfcf0000 | (rate & 0xfffe))
    bar.wr(a + 4, 0xcfcf0000 | (rate & 0xfffe) | 1)
    bar.wr(a + 8, 0)
    bar.wr(a + 12, (0xcf << 24) | (7 << 21) | (pan << 14))
    bar.wr(bank(v) + 0x180 + (v % 32) * 4, 0)


def hand_fill(bar, v, words):
    bar.wr(WT_PC + 4 * v, 0)
    bar.wr(dm.WT_CTRL + 4 * v, 0x22000)
    for i in range(64):
        x = words[i] & 0xffff
        bar.wr(WT_DATA + 0x100 * v + 4 * i, (x << 16) | x)


def dma_prep(bar, v, first=0, stereo=False):
    """voice v's DMA on the 1024-word ring, everything but the FIFO's run bit. `first` = byte
    offset into page 0 (2: starts on a right-hand word)."""
    for i in range(64):
        bar.wr(WT_DATA + 0x100 * v + 4 * i, 0)
    base, cfg, ctrl = dm.WT_BASE + 0x10 * v, dm.WT_CFG + 8 * v, 0x22000 | first
    bar.wr(WT_PC + 4 * v, 0x42000 if stereo else 0x41000)
    bar.wr(base, IOVA)
    bar.wr(dm.WT_START + 4 * v, 0)
    bar.wr(dm.WT_CTRL + 4 * v, ctrl)
    n = dm.NIB
    bar.wr(cfg, (n[0] << 28) | (n[1] << 24) | (0x1ff << 12) | 0x1ff)
    bar.wr(base + 4, IOVA + 0x200)
    bar.wr(cfg + 4, (n[2] << 28) | (n[3] << 24) | (0x1ff << 12) | 0x1ff)
    bar.wr(base + 8, IOVA + 0x400)
    bar.wr(base + 12, IOVA + 0x600)
    bar.wr(dm.WT_CTRL + 4 * v, ctrl)


def dma_run(bar, v, stereo=False):
    bar.wr(WT_PC + 4 * v, 0x42000 | 0x10 | PC_STEREO if stereo else 0x41010)


def listen(bar, quiet, feed, dur, start=None):
    """read one VDB source through converter 0; start() is called once the chain is ready"""
    sp.SRC_FEED = feed
    sp.setup(bar, quiet, 0, 13, 0x4000, pattern=[0] * 64)
    if start:
        start()
        time.sleep(0.003)
    r, missed, _ = dm.capture2(bar, dur=dur)
    sp.clear(bar, quiet)
    sp.SRC_FEED = None
    return r[2:], missed


# ================================================================ stereo
def split_verdict(r, scale):
    """LEFT, RIGHT, MIXED or silent, for the interleaved buffer"""
    floor = L_BASE * scale / 4
    loud = [x for x in r if abs(x) > floor]
    if len(loud) < max(20, len(r) // 10):
        return dict(verdict='silent', loud=len(loud))
    pos = sum(1 for x in loud if x > 0) / len(loud)
    d = sorted(b - a for a, b in zip(r, r[1:]))
    med = d[len(d) // 2] / scale / L_STEP                 # in frames per output sample
    # a clean side never leaves its half and moves smoothly but for the ring's end
    smooth = sum(1 for x in d if abs(x) < 4 * L_STEP * scale) / len(d)
    v = 'LEFT' if pos > 0.99 and smooth > 0.98 else 'RIGHT' if pos < 0.01 and smooth > 0.98 else 'MIXED'
    return dict(verdict=v, positive=round(pos, 3), smooth=round(smooth, 3), frames_per_sample=round(med, 3))


def run_stereo(bar, log, quiet, dma, rows, names):
    words = []
    for f in range(NW // 2):
        words += [L_BASE + L_STEP * f, -(L_BASE + L_STEP * f)]
    data = struct.pack(f'<{NW}h', *words)
    dma.mm[:] = data * (dm.BUFSZ // len(data))
    outs = (('own A', own(A), OWN), ('own B', own(B), OWN), ('mix left', 0xa0, OWN), ('mix right', 0xa1, OWN))
    found = []
    # who plays: A alone; A with B running but given no DMA; both on the buffer; both, B from the
    # first right-hand word (at double speed each voice then steps over the other side)
    for rate, rname in ((0xa000, '48k'), (0x9acc, '44.1k'), (0xc000, 'double speed')):
        for stereo in (False, True):
            for sync in (0, 1):
                for who in ('A', 'A+B idle', 'A+B', 'A+B offset'):
                    name = f'{rname}, stereo bit {int(stereo)}, sync {sync}, {who}'
                    res = {}
                    for oname, feed, scale in outs:
                        quiet_all(bar)
                        voice(bar, A, rate)
                        dma_prep(bar, A, 0, stereo)
                        if who != 'A':
                            voice(bar, B, rate)
                            if who == 'A+B idle':
                                hand_fill(bar, B, [0] * 64)
                                bar.wr(dm.WT_CTRL + 4 * B, 0)
                            else:
                                dma_prep(bar, B, 2 if who == 'A+B offset' else 0, stereo)
                        bar.wr(sync_addr(A), sync)
                        back = bar.rd(sync_addr(A))

                        def start():
                            dma_run(bar, A, stereo)
                            if who == 'A+B idle':
                                bar.wr(WT_PC + 4 * B, 0x10 | (PC_STEREO if stereo else 0))
                            elif who != 'A':
                                dma_run(bar, B, stereo)
                        r, missed = listen(bar, quiet, feed, 0.012, start)
                        res[oname] = dict(split_verdict(r, scale), missed=missed, first=r[:16])
                        rows.append((r + [0] * 700)[:700]); names.append(f'{name}: {oname}')
                    log(event='stereo', case=name, sync_readback=hex(back),
                        fifo_pc=[hex(bar.rd(WT_PC + 4 * A)), hex(bar.rd(WT_PC + 4 * B))],
                        **{k.replace(' ', '_'): v for k, v in res.items()})
                    v = {k: x['verdict'] for k, x in res.items()}
                    if 'LEFT' in v.values() or 'RIGHT' in v.values():
                        found.append((name, v))
    quiet_all(bar)
    log(event='summary_stereo', cases_with_a_split_side=len(found),
        both_sides=[n for n, v in found if 'LEFT' in v.values() and 'RIGHT' in v.values()],
        detail=[f'{n}: ' + ', '.join(f'{k} {x}' for k, x in v.items()) for n, v in found])


# ================================================================ sync
def run_sync(bar, log, quiet):
    pa = [0x3000 if i == 8 else 0 for i in range(64)]
    pb = [0x1800 if i == 24 else 0 for i in range(64)]     # 16 after A's when started together
    pairs = [(own(A), 0x50), (own(B), 0x51), (0x30, S)]
    table = []
    for sync in (0, 1):
        for gap_us in (0, 300):
            for take in range(4):
                quiet_all(bar)
                for v, p in ((A, pa), (B, pb)):
                    voice(bar, v); hand_fill(bar, v, p)
                bar.wr(sync_addr(A), sync)
                sp.setup(bar, quiet, 0, 13, 0x4000, pattern=[0] * 64)
                rp.mixer(bar, quiet, 0, {0: 0x08, 1: 0x08})
                rp.routes(bar, quiet, pairs)
                go = (63 << 12) | sp.PC_VALID
                bar.wr(WT_PC + 4 * A, go)
                if gap_us:
                    dm.ep.spin(gap_us)
                bar.wr(WT_PC + 4 * B, go)
                r, missed, _ = dm.capture2(bar, dur=0.006)
                rp.unroute(bar, pairs); rp.mixer_off(bar, quiet); sp.clear(bar, quiet)
                a = [i for i, x in enumerate(r) if x > 0x1c00]
                b = [i for i, x in enumerate(r) if 0xb00 < x <= 0x1c00]
                nxt = [next((j - i for j in b if j > i), None) for i in a]
                nxt = [x for x in nxt if x is not None and x <= 64]
                g = nxt[len(nxt) // 2] if nxt else None
                table.append((sync, gap_us, g))
                log(event='sync', sync=sync, start_gap_us=gap_us, take=take, impulses_a=a[:5], impulses_b=b[:5],
                    distance=g, late_by=(g - 16) % 64 if g is not None else None, missed=missed)
    quiet_all(bar)
    log(event='summary_sync', note='late_by: samples B starts after A (0 = together)',
        table=[f'sync {s}, B started {u} us later: late by {(g - 16) % 64 if g is not None else None}' for s, u, g in table])


# ================================================================ voices
def ramp_check(r, scale, missed, step=24):
    """how far the voice moved through the ring against how many samples went by. The host misses
    a few samples of its own (`missed`), which show as forward jumps; `drift` is what they do not
    explain: words the card skipped (+) or repeated (-)."""
    st = step * scale
    moved, straight, jumps = 0, 0, {}
    for a, b in zip(r, r[1:]):
        adv = round((b - a) / st) % NW
        if adv > NW // 2:
            adv -= NW
        moved += adv
        if adv == 1:
            straight += 1
        else:
            jumps[adv] = jumps.get(adv, 0) + 1
    drift = moved - (len(r) - 1) - missed
    ok = straight > 0.8 * len(r) > 400 and -4 <= drift <= 4 and sum(jumps.values()) <= missed + 2
    return ok, dict(samples=len(r), straight=straight, jumps=sorted(jumps.items(), key=lambda x: -x[1])[:8], drift=drift)


def run_voices(bar, log, quiet, dma, rows, names):
    # 1. constants, a level per voice, all 64 running
    quiet_all(bar)
    lev = [0x400 + 0x100 * v for v in range(64)]
    for v in range(64):
        voice(bar, v); hand_fill(bar, v, [lev[v]] * 64)
    for v in range(64):
        bar.wr(WT_PC + 4 * v, (63 << 12) | sp.PC_VALID)
    bad = []
    for v in range(64):
        r, missed = listen(bar, quiet, own(v), 0.003)
        seg = sorted(r[8:]) or [0]
        got, want = seg[len(seg) // 2], lev[v] * OWN
        ok = abs(got - want) < 0.02 * want and abs(seg[-1] - seg[0]) < 0.02 * want
        if not ok:
            bad.append((v, got, round(want)))
        log(event='voice_const', voice=v, got=got, want=round(want), spread=seg[-1] - seg[0], ok=ok)
    log(event='summary_const', playing=64 - len(bad), of=64, bad=bad)
    # 2. all 64 by DMA from one ramp; and one alone, as the reference
    dma.mm[:] = struct.pack(f'<{NW}h', *[200 + 24 * i for i in range(NW)]) * (dm.BUFSZ // (2 * NW))
    for count in (1, 64):
        quiet_all(bar)
        vs = [A] if count == 1 else list(range(64))
        for v in vs:
            voice(bar, v); dma_prep(bar, v)
        for v in vs:
            dma_run(bar, v)
        time.sleep(0.01)
        bad = []
        for v in vs:
            for tries in range(1, 5):                 # a long stall on the host spoils a reading
                r, missed = listen(bar, quiet, own(v), 0.03)
                ok, c = ramp_check(r, OWN, missed)
                if ok:
                    break
            if not ok:
                bad.append(v)
            log(event='voice_dma', running=count, voice=v, missed=missed, ok=ok, tries=tries, stat=hex(bar.rd(dm.WT_STAT + 4 * v)), **c)
            rows.append((r + [0] * 1600)[:1600]); names.append(f'{count} running, voice {v}')
        log(event='summary_dma', running=count, clean=len(vs) - len(bad), of=len(vs), bad=bad)
    # 3. the mixed output of each half against the number of voices
    table = []
    for half, left in ((0, 0x60), (32, 0xa0)):
        for n in (1, 2, 4, 8, 16, 26, 32):
            quiet_all(bar)
            for v in range(half, half + n):
                voice(bar, v); hand_fill(bar, v, [0x100] * 64)
            for v in range(half, half + n):
                bar.wr(WT_PC + 4 * v, (63 << 12) | sp.PC_VALID)
            r, _ = listen(bar, quiet, left, 0.003)
            seg = sorted(r[8:]) or [0]
            table.append((half, n, seg[len(seg) // 2]))
    quiet_all(bar)
    log(event='summary_sum', note='mixed left output; should grow in step with the voice count',
        table=[f'voices {h}-{h + n - 1}: {x} ({x / n:.1f} each)' for h, n, x in table])


def main():
    import numpy as np
    cmd = sys.argv[1] if len(sys.argv) > 1 else ''
    if cmd not in ('stereo', 'sync', 'voices', 'all', 'clear'):
        sys.exit(__doc__)
    if sp.vm_running():
        sys.exit('a QEMU process is running; stop the VM first (this needs the card idle)')
    sp.wake()
    bar = sp.Bar()
    if bar.rd(0x2a00c) == 0xffffffff:
        sys.exit('the card reads 0xffffffff; see srcprobe.py')
    log = sp.Log(sp.arg('--log', 'pairprobe-log.jsonl', str))
    log(event='start', cmd=cmd, argv=sys.argv[1:], chip_ctrl=hex(bar.rd(0x2a00c)))
    if bar.rd(0x2a00c) & (1 << 21):
        sp.release(bar, log)
    quiet = sp.Log(os.devnull)
    quiet_all(bar)
    if cmd == 'clear':
        rp.mixer_off(bar, log); sp.clear(bar, log); dm.bus_master(False, log)
        return
    dma = dm.Dma(log)
    # the probe's own stream channels must not fetch or write while bus mastering is on
    dm.bus_master(True, log)
    try:
        if cmd in ('sync', 'all'):
            run_sync(bar, log, quiet)
        for c, fn in (('stereo', run_stereo), ('voices', run_voices)):
            if cmd in (c, 'all'):
                rows, names = [], []
                fn(bar, log, quiet, dma, rows, names)
                path = f'pairprobe-{c}.npz' if cmd == 'all' else sp.arg('--out', f'pairprobe-{c}.npz', str)
                np.savez(path, rows=np.array(rows), names=np.array(names))
                log(event='saved', path=path)
    finally:
        quiet_all(bar)
        dm.bus_master(False, log)
        dma.close()


if __name__ == '__main__':
    main()
