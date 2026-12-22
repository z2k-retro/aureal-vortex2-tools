#!/usr/bin/env python3
"""chantest_analyze.py - results of a chantest.exe session on the real card (Z2k Retro).

  ./chantest_analyze.py SESSION CHANTEST.LOG [--no-trace]

SESSION is the folder vortex-session.sh wrote, or its zip (audio.wav, qemu-trace.log).
CHANTEST.LOG is the log chantest.exe wrote on the results disk.

Audio: each solo in the log is found in the recording by its tone (only one buffer plays a
tone at a time, on the left channel, at a frequency of its own), in order. For each one:
  L, R      tone level per channel over the solo (dBFS). R should be far below L, except in
            pass C (mono buffers play on both sides).
  flip%     share of 20 ms blocks where the tone is louder on the right (stereo passes)
  resid     median residual after fitting the tone in 5 ms blocks, dB below the tone
  bad       5 ms blocks whose residual is within 30 dB of the tone (clicks, repeats, jumps)
A clean channel shows R near the noise floor, flip% 0, bad 0.

Trace: for every stream (ADB) and wavetable DMA channel the driver touched: when first
programmed, how many page programs, and how many page programs crossed a 4 KB boundary
(page base's low 12 bits + page size > 4096, checked when the base is written: the driver
writes the size first), with an example. The Win98 driver splits its pages at 4 KB boundaries,
so it should show none. Each solo stops and restarts
one buffer twice, 1.5 s apart, which shows as two starts on one channel; those pairs are
listed in order next to the log's solos, so each buffer can be matched to its channel.
"""
import io, os, re, sys, wave, zipfile
from collections import defaultdict
from datetime import datetime
import numpy as np

LINE = re.compile(
    r'^(?P<ts>\S+)\s+vfio_region_write\s+'
    r'\(\S+:region(?P<bar>\d)\+0x(?P<off>[0-9a-f]+),\s*0x(?P<val>[0-9a-f]+),\s*\d\)')

ADB_BASE, ADB_CFG, ADB_START = 0x27400, 0x27800, 0x27c00
WT_BASE, WT_CFG, WT_START = 0x27000, 0x27600, 0x27b00


def ts(s):
    s = s.rstrip('Z')
    return datetime.strptime(s, '%Y-%m-%dT%H:%M:%S.%f' if '.' in s else '%Y-%m-%dT%H:%M:%S')


def open_member(sess, name):
    if os.path.isdir(sess):
        p = os.path.join(sess, name)
        return open(p, 'rb') if os.path.exists(p) else None
    z = zipfile.ZipFile(sess)
    for n in z.namelist():
        if n.endswith('/' + name) or n == name:
            return z.open(n)
    return None


def read_log(path):
    solos, opens, other = [], [], []
    for raw in open(path, errors='replace'):
        raw = raw.strip()
        m = re.match(r't=(\d+) (\S+) (.*)', raw)
        if not m:
            continue
        t, kind, rest = int(m[1]) / 1000.0, m[2], m[3]
        kv = dict(re.findall(r'(\w+)=(\S+)', rest))
        if kind == 'SOLO':
            solos.append(dict(t=t, pas=kv['pass'], buf=int(kv['buf']), hz=int(kv['mhz']) / 1000.0, bytes=int(kv['bytes'])))
        elif kind == 'OPEN':
            opens.append((t, rest))
        elif kind in ('PASS', 'caps', 'ERROR'):
            other.append((t, kind + ' ' + rest))
    return solos, opens, other


# ------------------------------------------------------------------ audio
def spectrum_peaks(x, rate, hop, win):
    w = np.hanning(win)
    n = (len(x) - win) // hop
    peaks = np.zeros(n); levels = np.full(n, -200.0)
    for i in range(n):
        seg = x[i * hop:i * hop + win]
        s = np.abs(np.fft.rfft(seg[:, 0] * w)) + np.abs(np.fft.rfft(seg[:, 1] * w))
        k = int(np.argmax(s[2:])) + 2
        if k < len(s) - 1:
            a, b, c = s[k - 1], s[k], s[k + 1]
            d = 0.5 * (a - c) / (a - 2 * b + c) if (a - 2 * b + c) != 0 else 0
        else:
            d = 0
        peaks[i] = (k + d) * rate / win
        levels[i] = 20 * np.log10(max(s[k], 1e-9) * 2 / w.sum() / 32768)
    return peaks, levels


def fine_freq(m, rate, f0):
    n = len(m); pad = 1 << int(np.ceil(np.log2(n * 8)))
    s = np.abs(np.fft.rfft(m * np.hanning(n), pad))
    lo, hi = int((f0 - 15) * pad / rate), int((f0 + 15) * pad / rate)
    k = lo + int(np.argmax(s[lo:hi]))
    a, b, c = s[k - 1], s[k], s[k + 1]
    d = 0.5 * (a - c) / (a - 2 * b + c) if (a - 2 * b + c) != 0 else 0
    return (k + d) * rate / pad


def block_fit(x, rate, f, blk):
    """least-squares tone fit per block; returns tone amplitude and residual rms per block"""
    n = len(x) // blk
    x = x[:n * blk].reshape(n, blk)
    t = np.arange(n * blk).reshape(n, blk) / rate
    s, c = np.sin(2 * np.pi * f * t), np.cos(2 * np.pi * f * t)
    amp, res = np.zeros(n), np.zeros(n)
    for i in range(n):
        A = np.stack([s[i], c[i], np.ones(blk)], 1)
        coef, *_ = np.linalg.lstsq(A, x[i], rcond=None)
        r = x[i] - A @ coef
        amp[i] = np.hypot(coef[0], coef[1]) / np.sqrt(2)
        res[i] = np.sqrt(np.mean(r * r))
    return amp, res


def db(v):
    return 20 * np.log10(np.maximum(v, 1e-9) / 32768)


def analyze_audio(sess, solos):
    f = open_member(sess, 'audio.wav')
    if f is None:
        print('no audio.wav'); return
    w = wave.open(io.BytesIO(f.read()))
    rate, nch = w.getframerate(), w.getnchannels()
    x = np.frombuffer(w.readframes(w.getnframes()), dtype='<i2').astype(np.float64).reshape(-1, nch)
    hop, win = rate // 20, 4096
    peaks, levels = spectrum_peaks(x, rate, hop, win)
    print(f'\nAUDIO  {len(x) / rate:.1f} s at {rate} Hz\n')
    print(f"{'pass':4} {'buf':>3} {'tone Hz':>8} {'bytes':>6} {'at s':>7} {'L dB':>6} {'R dB':>6} {'R-L':>6} {'flip%':>6} {'resid':>6} {'bad':>5}")
    # In order. The guest's clock runs at its own pace, so once two solos are found the
    # log's times are mapped onto the recording by a straight-line fit and each solo is
    # looked for near where that puts it; before that, within 15 s after the last one.
    # A solo with no tone (a buffer the driver accepted but never played) is skipped
    # without losing the place.
    need, pos, fits = int(0.8 * 20), 0, []
    for so in solos:
        ok = (np.abs(peaks - so['hz']) < 8) & (levels > -45)
        if len(fits) >= 2:
            (t1, a1), (t2, a2) = fits[0], fits[-1]
            k = (a2 - a1) / (t2 - t1) if t2 != t1 else 1.0
            c = (a2 + (so['t'] - t2) * k) * 20
            lo, hi = max(pos, int(c - 4 * 20)), min(len(ok), int(c + 10 * 20))
        else:
            lo, hi = pos, (len(ok) if pos == 0 else min(len(ok), pos + 15 * 20))
        i, found = lo, None
        while i < hi:
            if ok[i]:
                j = i
                while j < len(ok) and ok[j]:
                    j += 1
                if j - i >= need:
                    found = (i, j); break
                i = j
            else:
                i += 1
        if not found:
            print(f"{so['pas']:4} {so['buf']:>3} {so['hz']:8.2f} {so['bytes']:>6}  no steady tone where expected"); continue
        pos = found[1]
        fits.append((so['t'], found[0] / 20))
        i, j = found
        a = i * hop + win // 2 + int(0.15 * rate)
        b = (j - 1) * hop + win // 2 - int(0.15 * rate)
        seg = x[a:b]
        mono = seg[:, 0] + seg[:, 1]
        fr = fine_freq(mono, rate, so['hz'])
        aL, _ = block_fit(seg[:, 0], rate, fr, rate // 50)
        aR, _ = block_fit(seg[:, 1], rate, fr, rate // 50)
        am, rm = block_fit(mono, rate, fr, rate // 200)
        L, R = db(np.median(aL)), db(np.median(aR))
        flip = 100.0 * np.mean(aR > aL) if so['pas'] != 'C' else float('nan')
        rel = 20 * np.log10(np.maximum(rm, 1e-9) / np.maximum(np.median(am), 1e-9))
        bad = int(np.sum(rel > -30))
        print(f"{so['pas']:4} {so['buf']:>3} {fr:8.2f} {so['bytes']:>6} {a / rate:7.1f} {L:6.1f} {R:6.1f} {R - L:6.1f} "
              f"{flip:6.1f} {np.median(rel):6.1f} {bad:>5}")


# ------------------------------------------------------------------ trace
def analyze_trace(sess, solos):
    f = open_member(sess, 'qemu-trace.log')
    if f is None:
        print('\nno qemu-trace.log'); return
    f = io.TextIOWrapper(f, errors='replace')
    idx, t0 = None, None
    base = defaultdict(lambda: [0] * 4); cfg = defaultdict(lambda: [0, 0])
    first, progs, cross, example, starts = {}, defaultdict(int), defaultdict(int), {}, defaultdict(list)
    last = {}

    def size(key, p):
        wd = cfg[key][1 if p & 2 else 0]
        return ((wd >> (0 if p & 1 else 12)) & 0xfff) + 1

    def check(key, p, t):
        b, s = base[key][p], size(key, p)
        if b == 0:
            return
        if last.get((key, p)) == (b, s):
            return
        last[(key, p)] = (b, s)
        progs[key] += 1
        if (b & 0xfff) + s > 0x1000:
            cross[key] += 1
            example.setdefault(key, (t, p, b, s))

    for raw in f:
        if t0 is None and 'vfio_region' in raw:
            t0 = ts(raw.split(None, 1)[0])       # time 0 = first access, as in timeline.txt
        if 'write' not in raw:
            continue
        m = LINE.match(raw)
        if not m:
            continue
        bar, off, val = m['bar'], int(m['off'], 16), int(m['val'], 16)
        if bar == '1':
            if off == 0:
                idx = val; continue
            if off != 4:
                continue
            reg = idx
        elif bar == '0':
            reg = off
        else:
            continue
        if reg is None or not (0x27000 <= reg < 0x27d00):
            continue
        t = (ts(m['ts']) - t0).total_seconds()
        if ADB_BASE <= reg < ADB_BASE + 32 * 16:
            key = ('ADB', (reg - ADB_BASE) // 16); p = (reg >> 2) & 3
            base[key][p] = val; first.setdefault(key, t); check(key, p, t)
        elif WT_BASE <= reg < WT_BASE + 64 * 16:
            key = ('WT', (reg - WT_BASE) // 16); p = (reg >> 2) & 3
            base[key][p] = val; first.setdefault(key, t); check(key, p, t)
        elif ADB_CFG <= reg < ADB_CFG + 32 * 8 or WT_CFG <= reg < WT_CFG + 64 * 8:
            adb = reg >= ADB_CFG
            o = reg - (ADB_CFG if adb else WT_CFG)
            key = ('ADB' if adb else 'WT', o // 8); hi = (o >> 2) & 1
            cfg[key][hi] = val      # the driver writes a page's size before its base, so a page
                                    # is checked when its base is written (checking here paired
                                    # the new size with the old base: false crossings)
        elif ADB_START <= reg < ADB_START + 32 * 4:
            starts[('ADB', (reg - ADB_START) // 4)].append(t)
        elif WT_START <= reg < WT_START + 64 * 4:
            starts[('WT', (reg - WT_START) // 4)].append(t)

    print('\nTRACE  channels programmed (time from the first access, s)\n')
    print(f"{'chan':8} {'first':>8} {'pages':>7} {'cross4K':>8} {'starts':>7}  example crossing page")
    for key in sorted(first, key=lambda k: (k[0] != 'ADB', k[1])):
        ex = example.get(key)
        exs = f't={ex[0]:.2f} page {ex[1]} base {ex[2]:08x} size {ex[3]}' if ex else ''
        print(f"{key[0]:>3} {key[1]:>3}  {first[key]:8.2f} {progs[key]:>7} {cross[key]:>8} {len(starts[key]):>7}  {exs}")

    pairs = []
    for key, ts_ in starts.items():
        for a, b in zip(ts_, ts_[1:]):
            if 1.3 < b - a < 2.2:
                pairs.append((a, key))
    pairs.sort()
    print(f'\nSOLOS  {len(solos)} in the log, {len(pairs)} start pairs 1.3-2.2 s apart in the trace (matched in order)\n')
    off = pairs[0][0] - solos[0]['t'] if pairs and solos else 0
    for k in range(max(len(solos), len(pairs))):
        s = solos[k] if k < len(solos) else None
        p = pairs[k] if k < len(pairs) else None
        ls = f"{s['pas']} buf {s['buf']:>2} at {s['t'] + off:8.2f}" if s else ' ' * 22
        ps = f"{p[1][0]} {p[1][1]:>2} at {p[0]:8.2f}  cross4K {cross[p[1]]}" if p else ''
        print(f'  {ls}   {ps}')


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    sess, log = sys.argv[1], sys.argv[2]
    solos, opens, other = read_log(log)
    for t, s in other:
        print(f'{t:8.2f} {s}')
    analyze_audio(sess, solos)
    if '--no-trace' not in sys.argv:
        analyze_trace(sess, solos)


if __name__ == '__main__':
    main()
