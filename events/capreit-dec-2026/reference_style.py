#!/usr/bin/env python3
"""Measure the editing style of reference videos, so the edits can match it with numbers, not guesses.

usage: python reference_style.py REF_FOLDER [--target 90]

REF_FOLDER holds reference video files and/or subfolders of screenshots (one subfolder per reference).
Videos are analysed privately and never reused in an edit; delete them afterwards.

Writes REF_FOLDER/_style/:
  <name>_shots_N.jpg   one frame from the middle of every shot, labelled with time and length
  <name>.json          all measurements
  reference_style.md   comparison table, pacing curves, and target numbers for the edits
"""
import argparse, json, math, subprocess, sys
from pathlib import Path
import numpy as np
import cv2
from PIL import Image, ImageDraw
from common import need, run, probe, VIDEO_EXT, PHOTO_EXT, open_photo, font


def frames(path, fps, width=320):
    info = probe(path); h = int(round(width * info['h'] / info['w'] / 2)) * 2
    p = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-vf', f'fps={fps},scale={width}:{h}:flags=area',
                        '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'], capture_output=True, stdin=subprocess.DEVNULL)
    a = np.frombuffer(p.stdout, np.uint8); n = a.size // (width * h * 3)
    return a[:n * width * h * 3].reshape(n, h, width, 3)


def colour(fr):
    """Look of a set of frames: exposure, contrast, black and white points, saturation, warm/cool split."""
    rgb = fr.reshape(-1, 3).astype(np.float32) / 255
    if rgb.shape[0] > 400000:
        rgb = rgb[np.random.default_rng(0).choice(rgb.shape[0], 400000, replace=False)]
    y = rgb @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    mx, mn = rgb.max(1), rgb.min(1); sat = np.where(mx > 0.02, (mx - mn) / np.maximum(mx, 1e-3), 0)
    sh, hi = y < 0.25, y > 0.70
    tone = lambda m: float((rgb[m, 0] - rgb[m, 2]).mean()) if m.any() else 0.0     # + warm, - cool
    return {'luma_mean': round(float(y.mean()), 3), 'contrast_std': round(float(y.std()), 3),
            'black_p2': round(float(np.percentile(y, 2)), 3), 'white_p98': round(float(np.percentile(y, 98)), 3),
            'saturation': round(float(sat.mean()), 3), 'shadow_tint': round(tone(sh), 3), 'highlight_tint': round(tone(hi), 3)}


def analyse_video(path, out):
    info = probe(path); dur = info['dur']
    r = run(['ffmpeg', '-v', 'info', '-i', path, '-vf', "scale=480:-2,select='gt(scene,0.27)',showinfo", '-an', '-f', 'null', '-'], check=False)
    cuts = sorted({round(float(l.split('pts_time:')[1].split()[0]), 2) for l in r.stderr.splitlines() if 'pts_time:' in l})
    cuts = [c for i, c in enumerate(cuts) if c > 0.15 and (i == 0 or c - cuts[i - 1] > 0.12)]
    bounds = [0.0] + cuts + [dur]; lens = np.diff(bounds)
    fr = frames(path, 8, 240)                                       # 8 fps: flashes, dips, colour
    y = fr.mean(axis=(1, 2, 3)) / 255
    med = np.array([np.median(y[max(0, i - 6):i + 7]) for i in range(len(y))])
    flash = int(((y - med) > 0.18).sum()); flash_events = []
    for i in np.where((y - med) > 0.18)[0]:
        if not flash_events or i / 8 - flash_events[-1] > 0.5:
            flash_events.append(round(i / 8, 2))
    dips = []
    for i in np.where(y < 0.05)[0]:
        if not dips or i / 8 - dips[-1] > 0.6:
            dips.append(round(i / 8, 2))
    top = fr[:, :max(2, fr.shape[1] // 12)].mean() / 255; bot = fr[:, -max(2, fr.shape[1] // 12):].mean() / 255
    bars = bool(top < 0.03 and bot < 0.03 and y.mean() > 0.12)
    win = []                                                         # pacing: shots per 10 s window
    for w0 in range(0, int(math.ceil(dur)), 10):
        n = sum(1 for c in cuts if w0 <= c < w0 + 10) + 1
        win.append(round(min(10, dur - w0) / n, 2))
    look = colour(fr[::4])
    music = {}
    try:
        import librosa
        raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-vn', '-ac', '1', '-ar', '22050', '-f', 'f32le', '-'],
                             capture_output=True, stdin=subprocess.DEVNULL).stdout
        a, sr = np.frombuffer(raw, np.float32).copy(), 22050
        if a.size < sr:
            raise ValueError('no audio')
        tempo, beats = librosa.beat.beat_track(y=a, sr=sr); bt = librosa.frames_to_time(beats, sr=sr)
        rms = librosa.feature.rms(y=a, hop_length=sr // 2)[0]
        curve = [round(float(20 * np.log10(np.mean(rms[i:i + 10]) + 1e-9)), 1) for i in range(0, len(rms), 10)]
        near = [min(abs(c - b) for b in bt) for c in cuts] if len(bt) else []
        music = {'tempo_bpm': round(float(np.atleast_1d(tempo)[0]), 1), 'energy_db_per_5s': curve,
                 'cuts_on_beat_pct': round(100 * np.mean([d < 0.09 for d in near]), 0) if near else None}
    except Exception as e:
        music = {'note': f'audio not analysed ({type(e).__name__})'}
    # one frame from the middle of every shot
    mids = [(bounds[i] + bounds[i + 1]) / 2 for i in range(len(bounds) - 1)]
    big = frames(path, 8, 320); tiles, labels = [], []
    for k, m in enumerate(mids):
        i = min(len(big) - 1, int(m * 8)); tiles.append(big[i]); labels.append(f'#{k + 1} {bounds[k]:.1f}s  {lens[k]:.1f}s long')
    sheets = []
    for page in range(0, len(tiles), 48):
        t, lb = tiles[page:page + 48], labels[page:page + 48]; th, tw = t[0].shape[:2]; cols = 6; rows = (len(t) + cols - 1) // cols
        im = Image.new('RGB', (cols * tw, rows * (th + 20) + 30), (14, 14, 14)); d = ImageDraw.Draw(im)
        d.text((6, 6), f'{path.name}: one frame per shot', font=font(size=16), fill=(240, 240, 240))
        for j, (f, l) in enumerate(zip(t, lb)):
            x, yy = (j % cols) * tw, 30 + (j // cols) * (th + 20); im.paste(Image.fromarray(f), (x, yy))
            d.text((x + 3, yy + th + 2), l, font=font(size=13), fill=(255, 210, 120))
        p = out / f'{path.stem}_shots_{page // 48 + 1}.jpg'; im.save(p, quality=82); sheets.append(p.name)
    return {'name': path.name, 'duration_s': round(dur, 1), 'resolution': f'{info["w"]}x{info["h"]}', 'fps': info['fps'],
            'shots': len(lens), 'avg_shot_s': round(float(lens.mean()), 2), 'median_shot_s': round(float(np.median(lens)), 2),
            'shortest_s': round(float(lens.min()), 2), 'longest_s': round(float(lens.max()), 2),
            'cuts_per_min': round(60 * len(cuts) / dur, 1), 'avg_shot_per_10s': win,
            'flash_transitions': flash_events, 'dips_to_black': dips, 'letterbox_bars': bars,
            'look': look, 'music': music, 'cut_times': cuts, 'sheets': sheets}


def analyse_stills(folder, out):
    ims = [np.asarray(open_photo(p, 480)[0]) for p in sorted(folder.iterdir()) if p.suffix.lower() in PHOTO_EXT]
    if not ims:
        return None
    small = [cv2.resize(i, (320, int(320 * i.shape[0] / i.shape[1]))) for i in ims]
    return {'name': folder.name + ' (screenshots)', 'screenshots': len(ims),
            'look': colour(np.concatenate([s.reshape(-1, 3) for s in small])[None, :, None, :].reshape(1, -1, 1, 3))}


def main():
    ap = argparse.ArgumentParser(); ap.add_argument('refs'); ap.add_argument('--target', type=float, default=90)
    a = ap.parse_args(); need('ffmpeg'); ref = Path(a.refs); out = ref / '_style'; out.mkdir(exist_ok=True)
    res = []
    for p in sorted(ref.iterdir()):
        if p.is_file() and p.suffix.lower() in VIDEO_EXT:
            print('analysing', p.name); r = analyse_video(p, out)
        elif p.is_dir() and p.name != '_style':
            print('analysing screenshots in', p.name); r = analyse_stills(p, out)
        else:
            continue
        if r:
            (out / f'{p.stem}.json').write_text(json.dumps(r, indent=1), encoding='utf-8'); res.append(r)
    if not res:
        sys.exit('no reference videos or screenshot folders found')
    vids = [r for r in res if 'avg_shot_s' in r]
    L = ['# Reference style\n', '| Reference | Length | Shots | Avg shot | Cuts/min | Flashes | Dips | Tempo | Cuts on beat | Look |',
         '|---|---|---|---|---|---|---|---|---|---|']
    for r in res:
        lk = r['look']; look = (f'luma {lk["luma_mean"]}, contrast {lk["contrast_std"]}, sat {lk["saturation"]}, '
                                f'blacks {lk["black_p2"]}, shadows {"cool" if lk["shadow_tint"] < 0 else "warm"} {lk["shadow_tint"]:+}, '
                                f'highlights {"warm" if lk["highlight_tint"] > 0 else "cool"} {lk["highlight_tint"]:+}')
        if 'avg_shot_s' in r:
            m = r['music']
            L.append(f'| {r["name"]} | {r["duration_s"]}s | {r["shots"]} | {r["avg_shot_s"]}s | {r["cuts_per_min"]} | '
                     f'{len(r["flash_transitions"])} | {len(r["dips_to_black"])} | {m.get("tempo_bpm", "-")} | '
                     f'{m.get("cuts_on_beat_pct", "-")}% | {look} |')
        else:
            L.append(f'| {r["name"]} | - | - | - | - | - | - | - | - | {look} |')
    if vids:
        L.append('\n## Pacing curves (average shot length per 10 s window)\n')
        for r in vids:
            L.append(f'- **{r["name"]}**: ' + ' '.join(f'{v}s' for v in r['avg_shot_per_10s']))
        asl = float(np.median([r['avg_shot_s'] for r in vids]))
        fast = float(np.median([np.percentile(r['avg_shot_per_10s'], 25) for r in vids]))
        slow = float(np.median([np.percentile(r['avg_shot_per_10s'], 85) for r in vids]))
        lk = {k: round(float(np.median([r['look'][k] for r in res])), 3) for k in res[0]['look']}
        L += ['\n## Targets for a %d s edit\n' % a.target,
              f'- About **{round(a.target / asl)} shots**, average **{asl:.2f} s** each.',
              f'- Calm sections (open, emotional beat): about **{slow:.1f} s** per shot. Peak sections: about **{fast:.1f} s** per shot.',
              f'- Transitions: flashes in {sum(1 for r in vids if r["flash_transitions"])} of {len(vids)} references, '
              f'dips to black in {sum(1 for r in vids if r["dips_to_black"])} of {len(vids)}; letterbox bars in '
              f'{sum(1 for r in vids if r["letterbox_bars"])} of {len(vids)}.',
              f'- Look (median of all references): {json.dumps(lk)}',
              '- Judge slow-motion share, text and graphics, and story beats from the shot sheets.']
    (out / 'reference_style.md').write_text('\n'.join(L) + '\n', encoding='utf-8')
    print((out / 'reference_style.md').read_text(encoding='utf-8'))


if __name__ == '__main__':
    main()
