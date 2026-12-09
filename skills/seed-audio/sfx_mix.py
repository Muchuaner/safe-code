#!/usr/bin/env python3
"""sfx_mix.py — place individual SFX assets on a timeline at exact times (pure stdlib).

  sfx_mix.py mix CUES.json --out sfx.wav [--voice vo.wav --mix-out mix.wav]
  sfx_mix.py qc A.wav [B.wav ...]          # onset / tail / band balance per file
  sfx_mix.py check CUES.json sfx.wav       # does the mix have an onset at every cue time?

CUES.json: {"duration": 14.85, "sr": 48000, "dir": "assets", "fade_end": 0.3, "duck_db": 4,
  "cues": [{"at": 7.50, "asset": "main_blast", "gain": -2, "anchor": "onset"|"peak"|<sec into asset>,
            "start": 0.0, "len": null, "fade_out": 0.08, "fade_in": 0.003, "pitch": 0, "pan": 0.0, "note": ""}]}
`at` is the picture time the anchor point lands on. anchor "onset" = first moment within 20 dB of the
asset's peak (after `start`), so a hit lands on its frame no matter how much lead-in the take has.
"""
import sys, json, math, wave, array, argparse, os

def load(path, sr_out=None):
    w = wave.open(path); n = w.getnframes(); ch = w.getnchannels(); sr = w.getframerate(); sw = w.getsampwidth()
    a = array.array({2: 'h', 4: 'i'}[sw]); a.frombytes(w.readframes(n)); sc = float(2 ** (8 * sw - 1))
    L = [a[i * ch] / sc for i in range(n)]
    R = [a[i * ch + 1] / sc for i in range(n)] if ch > 1 else L[:]
    if sr_out and sr_out != sr:
        L, R = resample(L, sr / sr_out), resample(R, sr / sr_out); sr = sr_out
    return L, R, sr

def resample(x, ratio):
    n = int((len(x) - 1) / ratio); out = [0.0] * max(n, 0)
    for i in range(n):
        p = i * ratio; k = int(p); f = p - k
        out[i] = x[k] * (1 - f) + x[k + 1] * f
    return out

def save(path, L, R, sr):
    w = wave.open(path, 'wb'); w.setnchannels(2); w.setsampwidth(2); w.setframerate(sr)
    a = array.array('h', [0]) * (2 * len(L))
    for i in range(len(L)):
        a[2 * i] = int(max(-1, min(1, L[i])) * 32767); a[2 * i + 1] = int(max(-1, min(1, R[i])) * 32767)
    w.writeframes(a.tobytes()); w.close()

def env_db(L, R, sr, hop):
    h = max(1, int(sr * hop)); out = []
    for i in range(0, len(L) - h + 1, h):
        s = 0.0
        for j in range(i, i + h): s += L[j] * L[j] + R[j] * R[j]
        out.append(10 * math.log10(s / (2 * h) + 1e-12))
    return out

def find_anchor(L, R, sr, kind):
    e = env_db(L, R, sr, 0.002)
    if not e: return 0.0
    pk = max(e)
    if kind == "peak": return e.index(pk) * 0.002
    return next(i for i, v in enumerate(e) if v > pk - 20) * 0.002

def bands(m, sr):
    def lp(x, fc):
        a = 1 - math.exp(-2 * math.pi * fc / sr); y = 0.0; out = []
        for v in x: y += a * (v - y); out.append(y)
        return out
    l = lp(m, 200); l3 = lp(m, 3000)
    el = sum(v * v for v in l); em = sum((b - a) ** 2 for a, b in zip(l, l3)); eh = sum((a - b) ** 2 for a, b in zip(m, l3))
    t = el + em + eh + 1e-20
    return el / t, em / t, eh / t

BAR = " .:-=+*#%@"
def bar(e, step): return "".join(BAR[max(0, min(9, int((max(e[i:i + step]) + 60) / 6)))] for i in range(0, len(e), step))

def cmd_qc(a):
    for f in a.files:
        L, R, sr = load(f); e = env_db(L, R, sr, 0.01); pk = max(e)
        on = next(i for i, v in enumerate(e) if v > pk - 20) * 0.01
        end = max(i for i, v in enumerate(e) if v > -50) * 0.01
        l, m, h = bands([(x + y) / 2 for x, y in zip(L, R)], sr)
        flag = " CUT-OFF?" if max(e[-3:]) > -45 else ""
        print("%-18s %4.2fs peak%4d onset%.2f loudest%.2f end%.2f tail%4d low%2d mid%2d high%2d%s |%s|" % (
            os.path.basename(f)[:-4], len(L) / sr, pk, on, e.index(pk) * 0.01, end, max(e[-3:]), l * 100, m * 100, h * 100, flag, bar(e, 5)))

def cmd_mix(a):
    c = json.load(open(a.cues, encoding="utf-8")); sr = c.get("sr", 48000); N = int(c["duration"] * sr)
    d = os.path.join(os.path.dirname(os.path.abspath(a.cues)), c.get("dir", "."))
    ML = [0.0] * N; MR = [0.0] * N; cache = {}
    for q in sorted(c["cues"], key=lambda q: q["at"]):
        if q["asset"] not in cache: cache[q["asset"]] = load(os.path.join(d, q["asset"] + ".wav"), sr)
        L, R, _ = cache[q["asset"]]
        s = int(q.get("start", 0) * sr); e = len(L) if not q.get("len") else min(len(L), s + int(q["len"] * sr))
        L, R = L[s:e], R[s:e]
        if q.get("pitch"):
            r = 2 ** (q["pitch"] / 12.0); L, R = resample(L, r), resample(R, r)
        an = q.get("anchor", "onset"); off = find_anchor(L, R, sr, an) if isinstance(an, str) else float(an)
        g = 10 ** (q.get("gain", 0) / 20.0); pan = q.get("pan", 0.0)
        gl = g * min(1.0, 1 - pan); gr = g * min(1.0, 1 + pan)
        fi = max(1, int(q.get("fade_in", 0.003) * sr)); fo = max(1, int(q.get("fade_out", 0.08) * sr)); n = len(L)
        p0 = int(round((q["at"] - off) * sr))
        for i in range(n):
            p = p0 + i
            if p < 0 or p >= N: continue
            f = 1.0
            if i < fi: f = i / fi
            if n - i <= fo: f *= (n - i) / fo
            ML[p] += L[i] * gl * f; MR[p] += R[i] * gr * f
        print("%6.2fs %-16s starts %.2f ends %.2f (anchor +%.3f) %+.0f dB  %s" % (q["at"], q["asset"], p0 / sr, (p0 + n) / sr, off, q.get("gain", 0), q.get("note", "")))
    fe = int(c.get("fade_end", 0.3) * sr)
    for i in range(fe):
        k = N - fe + i; f = 1 - i / fe; ML[k] *= f; MR[k] *= f
    def limit(L, R, ceil=0.89):
        for i in range(len(L)):
            for ch in (L, R):
                v = ch[i]
                if abs(v) > 0.6: ch[i] = math.copysign(0.6 + (ceil - 0.6) * math.tanh((abs(v) - 0.6) / (ceil - 0.6)), v)
    if a.voice:
        VL, VR, _ = load(a.voice, sr); VL += [0.0] * (N - len(VL)); VR += [0.0] * (N - len(VR)); VL, VR = VL[:N], VR[:N]
        duck = c.get("duck_db", 4)
        if duck:  # pull SFX down a little while the voice is speaking (50 ms attack, 250 ms release)
            h = int(sr * 0.01); ve = env_db(VL, VR, sr, 0.01); g = 1.0; tgt = 10 ** (-duck / 20.0)
            up = 1 - math.exp(-1 / (0.25 * sr)); dn = 1 - math.exp(-1 / (0.05 * sr))
            for i in range(N):
                k = min(len(ve) - 1, i // h); t = tgt if ve[k] > -35 else 1.0
                g += (t - g) * (dn if t < g else up); ML[i] *= g; MR[i] *= g
    limit(ML, MR); save(a.out, ML, MR, sr); print("wrote", a.out)
    if a.voice and a.mix_out:
        XL = [x + y for x, y in zip(ML, VL)]; XR = [x + y for x, y in zip(MR, VR)]; limit(XL, XR, 0.95); save(a.mix_out, XL, XR, sr); print("wrote", a.mix_out)

def cmd_check(a):
    c = json.load(open(a.cues, encoding="utf-8")); L, R, sr = load(a.wav); e = env_db(L, R, sr, 0.005); bad = 0
    for q in sorted(c["cues"], key=lambda q: q["at"]):
        if q.get("anchor", "onset") != "onset": continue
        i = int(q["at"] / 0.005); pre = max(e[max(0, i - 12):max(1, i - 2)]); post = max(e[i:i + 16])
        ok = post > -45 and (post - pre > 3 or post > -30)
        bad += not ok
        print("%6.2fs %-16s before %4d dB  after %4d dB  %s" % (q["at"], q["asset"], pre, post, "ok" if ok else "WEAK"))
    e2 = env_db(L, R, sr, 0.1); quiet = sum(1 for v in e2 if v < -55) * 100 // len(e2)
    print("timeline |%s|  (0.1 s per char)\nquiet %d%% of the time; peak %d dB; weak cues: %d" % (bar(e2, 1), quiet, max(e), bad))

p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); sp = p.add_subparsers(dest="cmd", required=True)
m = sp.add_parser("mix"); m.add_argument("cues"); m.add_argument("--out", required=True); m.add_argument("--voice"); m.add_argument("--mix-out"); m.set_defaults(f=cmd_mix)
q = sp.add_parser("qc"); q.add_argument("files", nargs="+"); q.set_defaults(f=cmd_qc)
k = sp.add_parser("check"); k.add_argument("cues"); k.add_argument("wav"); k.set_defaults(f=cmd_check)
a = p.parse_args(); a.f(a)
