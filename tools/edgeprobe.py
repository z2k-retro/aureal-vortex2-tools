#!/usr/bin/env python3
"""Three timing behaviours the 86Box model takes on trust, on an idle card, from the Linux host.

Run on the X79 host with the card bound to vfio-pci and no VM running, like srcprobe.py.
Needs srcprobe.py, restprobe.py and xtprobe.py beside it.

  sudo ./edgeprobe.py timer [--log FILE]
        the sample timer (0x2919c). Each trial writes a period and polls the interrupt-source
        word (0x2a000, timer bit 0x1000) and the sample clock (0x29198, 12.288 MHz) until the
        timer fires. Measures: the delay from the write to the firing against N x 256 clocks,
        and where the firing falls within a sample (clock mod 256), for N = 1 to 1000 written
        at random points within a sample; what a write of 0 does (first thing in the run, with
        no period written before, then after one has run); a period rewritten while pending,
        shorter and longer; whether the timer fires again without a rewrite; what reading
        0x2919c returns while it counts and after it has fired, and whether that read clears
        the interrupt-source bit; and whether bits above 15 of the period count. About 30 s.
        The model: one-shot, N samples after the write; 0 is taken as 1 (an inference from
        Half-Life traces); reading 0x2919c gives bit 31 = fired (and acknowledges it) and the
        samples left in bits 15-0.
  sudo ./edgeprobe.py gain [--out FILE.npz] [--log FILE]
        when a mixer gain change takes effect. A steady signal goes FIFO 0 -> mixer 0 input 0 ->
        converter 0 (ratio 1) and is read as it runs, as in restprobe's mix; part-way through, the
        gain's target (or its current word) is rewritten. Signals: a constant with no sign change,
        a constant that changes sign (or reaches exactly 0) at word 48, and a 3 kHz sine; gains
        unity -> mute and unity -> 0.5; input and output gains. Each case three times, plus an
        unpoked control. The model (Aureal's description, relayed, never measured): the current
        gain takes the target in one step at the next zero crossing of the signal, and a sample of
        exactly 0 counts (the last is the model's own choice). About 10 s.
  sudo ./edgeprobe.py underrun [--out FILE.npz] [--log FILE]
        what a stream plays when its FIFO runs dry, and after a late refill. FIFO 0 holds a ramp
        (each word a different value, so every output sample names the word it came from) and
        only the first N words are marked valid; the capture runs on past them. Then a refill
        after the FIFO has run dry (the DMA pointer moved on by 16, as a late DMA would). Then the
        same with the FIFO's stereo bit set and the stream routed to two mixer inputs, left words
        positive and right words negative, read one side at a time, with whole and half frames
        valid: if a dry or refilled stereo FIFO comes back with the sides swapped, it shows as the
        wrong sign. About 10 s.
  sudo ./edgeprobe.py all       the three in turn
  sudo ./edgeprobe.py clear     undo the routes, mixer and FIFOs these set

Every write that matters is logged with its readback, and every capture is saved.
"""
import importlib.util
import os
import random
import sys
import time

here = os.path.dirname(os.path.abspath(__file__))


def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(here, name + '.py'))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


sp = load('srcprobe')
rp = load('restprobe')
rp.sp = sp

SMP_TIME, SMP_TIMER, IRQ_SOURCE, IRQ_CTRL, CHIP_CTRL = 0x29198, 0x2919c, 0x2a000, 0x2a004, 0x2a00c
IRQ_TIMER = 0x1000
CLK = 12288000
F, S = sp.FIFO_IN, sp.SRC_DSTADDR
MIX_IN_T, MIX_IN_C, MIX_OUT_T, MIX_OUT_C = rp.MIX_IN_T, rp.MIX_IN_C, rp.MIX_OUT_T, rp.MIX_OUT_C
PC0 = sp.FIFO_VDB_CHANNEL_PC + 4 * F
PC_STEREO = 1 << 1


def spin(us):
    t = time.perf_counter() + us / 1e6
    while time.perf_counter() < t:
        pass


# ================================================================ timer
def timer_trial(bar, n, timeout=None, clear_first=True, watch_after=0, poll_timer=False):
    """Write n to the timer and poll until the interrupt-source bit appears.
    Returns clocks from the write to the first read that saw it (bracketed by the read before)."""
    rd, wr = bar.rd, bar.wr
    if clear_first:
        rd(SMP_TIMER)               # run 1: reading the timer acknowledges it; writing 0x2a000 does not
    src0 = rd(IRQ_SOURCE)
    a = rd(SMP_TIME); wr(SMP_TIMER, n); b = rd(SMP_TIME)
    if timeout is None:
        timeout = (n & 0xfffff) * 256 / CLK + 0.01
    t_end = time.perf_counter() + timeout
    prev = b
    fired = None
    tv = []
    while time.perf_counter() < t_end:
        if poll_timer:                  # the timer word alone (its read acknowledges)
            v = rd(SMP_TIMER); t = rd(SMP_TIME)
            tv.append(((t - a) & 0xffffffff, v))
            s = IRQ_TIMER if v & 0x80000000 else 0
        else:
            s = rd(IRQ_SOURCE)
            t = rd(SMP_TIME)
        if s & IRQ_TIMER:
            fired = ((prev - a) & 0xffffffff, (t - a) & 0xffffffff, t)
            break
        prev = t
    r = dict(n=n, src_before=hex(src0), write_clocks=(b - a) & 0xffffffff,
             write_phase=a & 0xff, fired=fired is not None)
    if fired:
        r.update(after_lo=fired[0], after_hi=fired[1], fire_phase=fired[2] & 0xff,
                 excess_lo=fired[0] - (n & 0xfffff) * 256, excess_hi=fired[1] - (n & 0xfffff) * 256)
    if poll_timer:
        r['timer_reads'] = [(x, hex(v)) for x, v in tv[::max(1, len(tv) // 40)]] + [(x, hex(v)) for x, v in tv[-3:]]
    if watch_after:
        # clear the bit and watch for a second firing without a rewrite
        rd(SMP_TIMER)
        r['src_after_clear'] = hex(rd(IRQ_SOURCE))
        t0 = rd(SMP_TIME); t_end = time.perf_counter() + watch_after
        again = None
        while time.perf_counter() < t_end:
            if rd(IRQ_SOURCE) & IRQ_TIMER:
                again = (rd(SMP_TIME) - t0) & 0xffffffff
                break
        r['fired_again_after_clocks'] = again
    return r


def run_timer(bar, log):
    rd, wr = bar.rd, bar.wr
    log(event='timer_start', irq_ctrl=hex(rd(IRQ_CTRL)), chip_ctrl=hex(rd(CHIP_CTRL)),
        src=hex(rd(IRQ_SOURCE)), timer=hex(rd(SMP_TIMER)), time=rd(SMP_TIME))
    t1 = rd(SMP_TIME); time.sleep(0.1); t2 = rd(SMP_TIME)
    log(event='clock_rate', clocks_per_s=round((t2 - t1) & 0xffffffff) * 10)
    # 1. zero, before any period has been written in this run
    log(event='timer', case='zero first', **timer_trial(bar, 0, timeout=0.05))
    # 2. the source bit: does a write to 0x2a000 clear it, does a read of 0x2919c?
    r = timer_trial(bar, 50)
    log(event='timer', case='n=50 for the ack test', **r)
    s1 = rd(IRQ_SOURCE); tv = rd(SMP_TIMER); s2 = rd(IRQ_SOURCE)
    wr(IRQ_SOURCE, IRQ_TIMER); s3 = rd(IRQ_SOURCE)
    log(event='timer_ack', src_fired=hex(s1), timer_read=hex(tv), src_after_timer_read=hex(s2),
        src_after_writing_0x1000=hex(s3), timer_read_again=hex(rd(SMP_TIMER)))
    # 3. delay and phase, N written at random points within a sample
    for n in (1, 2, 3, 5, 10, 50, 100, 1000):
        rows = []
        for _ in range(20):
            spin(random.uniform(0, 30))
            rows.append(timer_trial(bar, n))
        ok = [x for x in rows if x['fired']]
        log(event='timer_delay', n=n, fired=len(ok), of=len(rows),
            excess_lo=[x['excess_lo'] for x in ok], excess_hi=[x['excess_hi'] for x in ok],
            write_phase=[x['write_phase'] for x in ok], fire_phase=[x['fire_phase'] for x in ok])
    # 4. zero after a period has run
    for _ in range(10):
        timer_trial(bar, 20)
        log(event='timer', case='zero after a period', **timer_trial(bar, 0, timeout=0.05))
    # 5. rewritten while pending
    rd(SMP_TIMER)
    a = rd(SMP_TIME); wr(SMP_TIMER, 2000); time.sleep(0.005)
    log(event='timer', case='2000 then 100 after 5 ms (clocks from the second write)', first_write_ago=(rd(SMP_TIME) - a) & 0xffffffff,
        **timer_trial(bar, 100, clear_first=False))
    rd(SMP_TIMER)
    wr(SMP_TIMER, 100); time.sleep(0.001)
    log(event='timer', case='100 then 2000 after 1 ms (clocks from the second write)', **timer_trial(bar, 2000, clear_first=False, timeout=0.06))
    rd(SMP_TIMER)
    wr(SMP_TIMER, 500); time.sleep(0.004)
    log(event='timer', case='500 then 500 again after 4 ms (restart or keep?)', **timer_trial(bar, 500, clear_first=False))
    # 6. periodic or one-shot
    for n in (200, 1000):
        log(event='timer', case=f'n={n}, then watch 4 periods without a rewrite',
            **timer_trial(bar, n, watch_after=4 * n * 256 / CLK + 0.005))
    # 7. reading 0x2919c while it counts (does it count down? does the read cancel the firing?)
    log(event='timer', case='n=2000 polling 0x2919c as well', **timer_trial(bar, 2000, poll_timer=True))
    # 7b. the count after a firing with no rewrite: one read of the timer word every ~1 ms
    r = timer_trial(bar, 200)
    seq, t0 = [], rd(SMP_TIME)
    for _ in range(30):
        t = rd(SMP_TIME); v = rd(SMP_TIMER); seq.append(((t - t0) & 0xffffffff, hex(v))); spin(1000)
    log(event='timer', case='n=200, then the timer word read every 1 ms (reload? fired bit again?)', reads=seq, **r)
    # 8. bits above 15
    for n in (0x10000 | 100, 0x80000000 | 100, 0x100000 | 100, 0xffff):
        log(event='timer', case=f'write {n:#x}', **timer_trial(bar, n, timeout=0x110000 * 256 / CLK + 0.05))
    rd(SMP_TIMER)
    log(event='timer_end', src=hex(rd(IRQ_SOURCE)), timer=hex(rd(SMP_TIMER)))


# ================================================================ captures
def capture(bar, log, pokes=(), dur=0.003):
    """srcprobe's flush_and_read with timed pokes: pokes = [(seconds, [(addr, value or f(bar))])].
    Returns the output samples and, for each poke, the index of the first output sample that
    appeared after it was written."""
    k = sp.SRC_K
    PAR6, DB0, DB1 = sp.SRC_CHANNEL_PARAMS[6] + 4 * k, sp.SRC_OUTPUT_DOUBLE_BUFFER + 8 * k, sp.SRC_OUTPUT_DOUBLE_BUFFER + 8 * k + 4
    rd, wr = bar.rd, bar.wr
    pokes = sorted(pokes, key=lambda p: p[0])
    raw, marks, pi = [], [], 0
    wr(sp.VDB_ACTIVE_SR, rd(sp.VDB_ACTIVE_SR) | (1 << sp.RATE))
    t0 = time.perf_counter()
    while True:
        el = time.perf_counter() - t0
        if el >= dur:
            break
        raw.append((rd(PAR6), rd(DB0), rd(DB1)))
        if pi < len(pokes) and el >= pokes[pi][0]:
            for a, v in pokes[pi][1]:
                wr(a, v(bar) if callable(v) else v)
            marks.append(len(raw))
            pi += 1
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
    poke_pos = [next((i for i, r in enumerate(first_raw) if r >= m), len(first_raw)) for m in marks]
    return resp, poke_pos, sum(x - 1 for x in steps if x > 1)


def summarize(r, n=160):
    """runs of equal values: [(start, value, length)]"""
    out, i = [], 0
    r = r[:n]
    while i < len(r):
        j = i
        while j < len(r) and r[j] == r[i]:
            j += 1
        out.append((i, r[i], j - i)); i = j
    return out


def first_nz(r):
    return next((i for i, x in enumerate(r) if x), None)


# ================================================================ gain
def mix_addr(kind):
    return {'in target': MIX_IN_T, 'in current': MIX_IN_C, 'out target': MIX_OUT_T, 'out current': MIX_OUT_C}[kind]


def run_gain(bar, log, rows, names):
    quiet = sp.Log(os.devnull)
    A = 0x2000
    flip = [A] * 48 + [-A] * 16
    pats = {
        'const +': [A] * 64,
        '+ to - at 48': flip,
        '- to + at 48': [-x for x in flip],
        '+ to 0 at 48': [A] * 48 + [0] * 16,
        '3 kHz sine': [round(A * __import__('math').sin(2 * 3.141592653589793 * i / 16 + 0.3)) for i in range(64)],
    }
    cases = [
        ('const +', 'in target', 0x80), ('+ to - at 48', 'in target', 0x80), ('- to + at 48', 'in target', 0x80),
        ('+ to - at 48', 'in target', 0x00), ('+ to 0 at 48', 'in target', 0x80), ('3 kHz sine', 'in target', 0x80),
        ('+ to - at 48', 'in current', 0x80), ('+ to - at 48', 'out target', 0x80), ('+ to - at 48', 'out current', 0x80),
        ('const +', 'out target', 0x80), ('+ to - at 48', None, None),
    ]
    for pname, kind, g in cases:
        for take in range(3):
            sp.setup(bar, quiet, 0, 13, 0x4000, pattern=pats[pname], dmaptr=63)
            rp.mixer(bar, quiet, 0, {0: 0x08})
            rp.routes(bar, quiet, [(F, 0x50), (0x30, S)])
            pokes = [] if kind is None else [(0.0003 + 0.00005 * take, [(mix_addr(kind), g)])]
            r, pp, missed = capture(bar, quiet, pokes)
            cur_in, cur_out = bar.rd(MIX_IN_C), bar.rd(MIX_OUT_C)
            tgt_in, tgt_out = bar.rd(MIX_IN_T), bar.rd(MIX_OUT_T)
            rp.unroute(bar, [(F, 0x50), (0x30, S)])
            rp.mixer_off(bar, quiet)
            sp.clear(bar, quiet)
            st = first_nz(r)
            name = f'{pname}, {kind or "no poke"}' + (f' -> {g:#04x}' if kind else '') + f', take {take}'
            log(event='gain', case=name, start=st, poke_at=(pp[0] - st if pp and st is not None else None),
                missed=missed, runs=summarize(r[st or 0:]), cur_in=hex(cur_in), cur_out=hex(cur_out),
                tgt_in=hex(tgt_in), tgt_out=hex(tgt_out))
            rows.append((r + [0] * 160)[:160]); names.append(name)


# ================================================================ underrun
def run_underrun(bar, log, rows, names):
    quiet = sp.Log(os.devnull)
    ramp = [0x100 * (i + 1) for i in range(64)]                     # word i plays as 256 * (i + 1)
    # stereo: frame j = words 2j (left, +) and 2j + 1 (right, -)
    st_pat = []
    for j in range(32):
        st_pat += [0x400 + 0x40 * j, -(0x400 + 0x40 * j)]

    def pc_ptr(newptr, extra=0):
        def f(bar):
            pc = bar.rd(PC0)
            return (pc & 0x3fffff & ~(0x3f << 12)) | ((newptr & 0x3f) << 12) | extra
        return f

    def one(name, pat, dmaptr, pokes, ins, pairs, stereo=False):
        sp.setup(bar, quiet, 0, 13, 0x4000, pattern=pat, dmaptr=dmaptr)
        if stereo:
            sp.w(bar, quiet, PC0, bar.rd(PC0) & 0x3fffff | PC_STEREO, 'fifo 0: stereo')
        pc_before = bar.rd(PC0)
        rp.mixer(bar, quiet, 0, ins)
        rp.routes(bar, quiet, pairs)
        r, pp, missed = capture(bar, quiet, pokes)
        pc_after = bar.rd(PC0)
        rp.unroute(bar, pairs)
        rp.mixer_off(bar, quiet)
        sp.clear(bar, quiet)
        st = first_nz(r)
        log(event='underrun', case=name, start=st, poke_at=[p - st for p in pp] if st is not None else pp, missed=missed,
            pc_before=hex(pc_before), pc_after=hex(pc_after), runs=summarize(r[st or 0:]))
        rows.append((r + [0] * 160)[:160]); names.append(name)

    mono = [(F, 0x50), (0x30, S)]
    for dp in (8, 24, 40, 63):
        for take in range(2):
            one(f'mono, {dp} words valid, take {take}', ramp, dp, [], {0: 0x08}, mono)
    for take in range(2):
        one(f'mono, 24 valid, refilled to 40 after 1.5 ms, take {take}', ramp, 24,
            [(0.0015, [(PC0, pc_ptr(40))])], {0: 0x08}, mono)
    two = [(F, 0x50), (F, 0x51), (0x30, S)]
    for stereo in (True, False):
        tag = 'stereo bit' if stereo else 'stereo bit off'
        for dp in (24, 23):
            for side, ins in (('left', {0: 0x08, 1: 0x80}), ('right', {0: 0x80, 1: 0x08})):
                one(f'{tag}, {dp} words valid, {side} input read', st_pat, dp, [], ins, two, stereo)
                one(f'{tag}, {dp} words valid, refilled +16 after 1.5 ms, {side} input read', st_pat, dp,
                    [(0.0015, [(PC0, pc_ptr(dp + 16, PC_STEREO if stereo else 0))])], ins, two, stereo)


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ''
    if cmd not in ('timer', 'gain', 'underrun', 'all', 'clear'):
        sys.exit(__doc__)
    if sp.vm_running():
        sys.exit('a QEMU process is running; stop the VM first (this needs the card idle)')
    sp.wake()
    bar = sp.Bar()
    if bar.rd(CHIP_CTRL) == 0xffffffff:
        sys.exit('the card reads 0xffffffff; see srcprobe.py')
    log = sp.Log(sp.arg('--log', 'edgeprobe-log.jsonl', str))
    log(event='start', cmd=cmd, argv=sys.argv[1:], chip_ctrl=hex(bar.rd(CHIP_CTRL)))
    if bar.rd(CHIP_CTRL) & (1 << 21):
        sp.release(bar, log)
    import numpy as np
    if cmd in ('timer', 'all'):
        run_timer(bar, log)
    for c, fn in (('gain', run_gain), ('underrun', run_underrun)):
        if cmd in (c, 'all'):
            rows, names = [], []
            fn(bar, log, rows, names)
            path = sp.arg('--out', f'edgeprobe-{c}.npz', str) if cmd == c else f'edgeprobe-{c}.npz'
            np.savez(path, rows=np.array(rows), names=np.array(names))
            log(event='saved', path=path)
    if cmd == 'clear':
        rp.mixer_off(bar, log)
        rp.fifo2_off(bar, log)
        sp.clear(bar, log)


if __name__ == '__main__':
    main()
