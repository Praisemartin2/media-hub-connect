#!/usr/bin/env python3
"""Log an event's footage so the edit can be planned shot by shot.

usage: python ingest.py "EVENT_FOLDER" [--whisper] [--fast]

Writes EVENT_FOLDER/_analysis/:
  inventory.csv      every file: kind, size, fps, duration, codec, bitrate, time taken, quality flags
  seconds.csv        every second of every clip: sharpness, camera motion, action, exposure, faces, smiles,
                     blurred-background (bokeh) and colourfulness scores, loudness
  shotlog.csv        every shot (split at camera cuts): in/out, scores, auto rating, empty tags/rating for review
  photos.csv         every photo: sharpness, exposure, faces, smiles, near-duplicate group
  sheets/<clip>_N.jpg  one labelled frame per second (60 per sheet) for visual review
  photos_sheet_N.jpg   all photos in time order, labelled
  transcripts.txt    speech with timestamps (only with --whisper; needs pip install faster-whisper)
  summary.md         counts, total footage, and files to replace with originals
"""
import argparse, csv, math, sys, tempfile
from pathlib import Path
import numpy as np
import cv2
from PIL import Image, ImageDraw
from common import need, run, media_files, probe, open_photo, font, messaging_copy

FACE = cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_frontalface_default.xml')
SMILE = cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_smile.xml')


def faces_smiles(gray):
    """(face count, largest face as a share of frame width, smiling faces, face centre x/y of the largest)."""
    h, w = gray.shape
    fs = FACE.detectMultiScale(gray, 1.1, 5, minSize=(max(20, w // 40),) * 2)
    smiles, big, cx, cy = 0, 0.0, None, None
    for (x, y, fw, fh) in fs:
        if fw / w > big:
            big, cx, cy = fw / w, (x + fw / 2) / w, (y + fh / 2) / h
        face = cv2.equalizeHist(cv2.resize(gray[y:y + fh, x:x + fw], (160, 160), interpolation=cv2.INTER_CUBIC))
        if len(SMILE.detectMultiScale(face[85:150, 20:140], 1.1, 32, minSize=(50, 18))):   # enlarged so small faces in group shots count
            smiles += 1
    return len(fs), round(big, 3), smiles, cx, cy


def bokeh_score(gray):
    """Subject isolation: how much sharper the sharpest parts are than the rest. Shallow focus with a blurred
    background scores high (about 6+); everything-in-focus scenes score about 2-3."""
    h, w = gray.shape; g = cv2.GaussianBlur(gray, (3, 3), 0); lap = cv2.Laplacian(g, cv2.CV_32F)
    v = [lap[y * h // 6:(y + 1) * h // 6, x * w // 8:(x + 1) * w // 8].var() for y in range(6) for x in range(8)]
    return float(np.percentile(v, 90) / max(np.median(v), 1.0))


def colourfulness(rgb):
    """Hasler-Suesstrunk colourfulness: about 15 dull, 35 colourful, 60+ vivid coloured lighting."""
    f = rgb.astype(np.float32); rg = f[..., 0] - f[..., 1]; yb = 0.5 * (f[..., 0] + f[..., 1]) - f[..., 2]
    return float(np.hypot(rg.std(), yb.std()) + 0.3 * np.hypot(rg.mean(), yb.mean()))


def frame_stats(rgb):
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    sharp = cv2.Laplacian(gray, cv2.CV_64F).var()
    mean = gray.mean() / 255; clip_hi = (gray > 250).mean(); clip_lo = (gray < 5).mean()
    n, big, sm, cx, cy = faces_smiles(gray)
    return gray, {'sharp': round(float(sharp), 1), 'expo': round(float(mean), 3), 'hi': round(float(clip_hi), 3),
                  'lo': round(float(clip_lo), 3), 'faces': n, 'face_w': big, 'smiles': sm,
                  'face_x': None if cx is None else round(cx, 3), 'face_y': None if cy is None else round(cy, 3),
                  'bokeh': round(bokeh_score(gray), 1), 'colour': round(colourfulness(rgb), 1)}


def read_frames(path, fps, width):
    """Decode a clip at a fixed rate and width as RGB numpy frames (rotation applied by ffmpeg)."""
    import subprocess
    info = probe(path); w = width; h = int(round(width * info['h'] / info['w'] / 2)) * 2
    p = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-vf', f'fps={fps},scale={w}:{h}:flags=area',
                        '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'], capture_output=True, stdin=subprocess.DEVNULL)
    a = np.frombuffer(p.stdout, np.uint8)
    n = a.size // (w * h * 3)
    return a[:n * w * h * 3].reshape(n, h, w, 3)


def audio_db(path, dur):
    """Loudness per second (dBFS) and loud moments (applause, laughter, cheers): a jump over the recent level."""
    import subprocess
    p = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-vn', '-ac', '1', '-ar', '16000', '-f', 's16le', '-'],
                       capture_output=True, stdin=subprocess.DEVNULL)
    x = np.frombuffer(p.stdout, np.int16).astype(np.float32) / 32768
    secs = int(math.ceil(dur)); db = []
    for s in range(secs):
        seg = x[s * 16000:(s + 1) * 16000]
        db.append(round(float(20 * np.log10(np.sqrt((seg ** 2).mean()) + 1e-9)), 1) if seg.size else -90.0)
    loud = []
    for s in range(secs):
        base = np.median(db[max(0, s - 6):s] or [db[s]])
        if db[s] > -40 and db[s] - base >= 7:
            loud.append(s)
    return db, set(loud)


def scene_cuts(path):
    r = run(['ffmpeg', '-v', 'info', '-i', path, '-vf', "scale=320:-2,select='gt(scene,0.32)',showinfo", '-an', '-f', 'null', '-'],
            check=False)
    return [float(l.split('pts_time:')[1].split()[0]) for l in r.stderr.splitlines() if 'pts_time:' in l]


def sheet(frames_rgb, labels, out_base, title, per=60, cols=6):
    paths = []
    for page in range(0, len(frames_rgb), per):
        fr, lb = frames_rgb[page:page + per], labels[page:page + per]
        th, tw = fr[0].shape[:2]; rows = (len(fr) + cols - 1) // cols
        im = Image.new('RGB', (cols * tw, rows * (th + 22) + 34), (16, 16, 16)); d = ImageDraw.Draw(im)
        d.text((8, 8), f'{title}  (page {page // per + 1})', font=font(size=18), fill=(240, 240, 240))
        for k, (f, l) in enumerate(zip(fr, lb)):
            x, y = (k % cols) * tw, 34 + (k // cols) * (th + 22)
            im.paste(Image.fromarray(f), (x, y)); d.text((x + 4, y + th + 2), l, font=font(size=15), fill=(255, 210, 120))
        p = f'{out_base}_{page // per + 1}.jpg'; im.save(p, quality=82); paths.append(p)
    return paths


ORB = cv2.ORB_create(600)


def orb_feats(img):
    g = cv2.cvtColor(np.asarray(img.resize((640, int(640 * img.size[1] / img.size[0])))), cv2.COLOR_RGB2GRAY)
    return ORB.detectAndCompute(g, None)[1]


def same_moment(da, db):
    """Share of strong feature matches: bursts of one moment score high, other tables in the same room score low."""
    if da is None or db is None:
        return 0.0
    m = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True).match(da, db)
    return sum(1 for x in m if x.distance < 32) / max(1, min(len(da), len(db)))


def phash(img):
    g = cv2.resize(cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2GRAY), (32, 32)).astype(np.float32)
    d = cv2.dct(g)[:8, :8]; return (d > np.median(d)).flatten()


def main():
    ap = argparse.ArgumentParser(); ap.add_argument('event'); ap.add_argument('--whisper', action='store_true')
    ap.add_argument('--fast', action='store_true', help='skip per-clip scene detection')
    a = ap.parse_args(); need('ffmpeg'); need('ffprobe')
    ev = Path(a.event); out = ev / '_analysis'; (out / 'sheets').mkdir(parents=True, exist_ok=True)
    files = media_files(ev)
    if not files:
        sys.exit(f'No photos or videos found in {ev}')
    print(f'{len(files)} files in {ev.name}')
    inv, secs_rows, shots, photos = [], [], [], []
    for kind, p in files:
        rel = str(p.relative_to(ev))
        if kind == 'video':
            info = probe(p)
            if not info or info['dur'] < 0.3:
                print('  skip (no video stream):', rel); continue
            flag = messaging_copy(p.name, info['w'], info['h'], info['mbps'], 'video')
            inv.append({'file': rel, 'kind': 'video', 'w': info['w'], 'h': info['h'], 'fps': info['fps'],
                        'dur': round(info['dur'], 2), 'codec': info['codec'], 'mbps': info['mbps'],
                        'orient': 'portrait' if info['h'] > info['w'] else 'landscape', 'hdr': info['hdr'],
                        'taken': info['created'].strftime('%Y-%m-%d %H:%M:%S'),
                        'flag': 'CHECK: looks like a compressed copy' if flag else ''})
            print(f'  video {rel}: {info["w"]}x{info["h"]} {info["fps"]}fps {info["dur"]:.1f}s {info["mbps"]}Mbps')
            fr = read_frames(p, 1, 960)                      # 1 frame per second for scoring and sheets
            mo = read_frames(p, 4, 160)                      # 4 per second, small, for camera motion
            db, loud = audio_db(p, info['dur']) if info['audio'] else ([-90.0] * len(fr), set())
            motion, action = [], []
            g = [cv2.cvtColor(f, cv2.COLOR_RGB2GRAY).astype(np.float32) for f in mo]
            for s in range(len(fr)):
                seg = g[s * 4:(s + 1) * 4 + 1]
                if len(seg) < 2:
                    motion.append(0.0); action.append(0.0); continue
                sh = [cv2.phaseCorrelate(seg[i], seg[i + 1])[0] for i in range(len(seg) - 1)]
                motion.append(round(float(np.mean([math.hypot(*v) for v in sh])), 2))
                # action: what still changes once the camera's own movement is taken out (people moving)
                ch = []
                for i, (dx, dy) in enumerate(sh):
                    al = cv2.warpAffine(seg[i + 1], np.float32([[1, 0, -dx], [0, 1, -dy]]), seg[i].shape[::-1], borderMode=cv2.BORDER_REPLICATE)
                    ch.append(float(np.abs(al - seg[i])[6:-6, 6:-6].mean()))
                action.append(round(float(np.mean(ch)), 1))
            per = []
            for s, f in enumerate(fr):
                _, st = frame_stats(f)
                st.update({'file': rel, 'sec': s, 'motion_px': motion[s] if s < len(motion) else 0, 'action': action[s] if s < len(action) else 0,
                           'db': db[s] if s < len(db) else -90, 'loud': int(s in loud)})
                per.append(st)
            secs_rows += per
            cuts = [] if a.fast else scene_cuts(p)
            bounds = [0.0] + [c for c in cuts if 0.5 < c < info['dur'] - 0.5] + [info['dur']]
            for i in range(len(bounds) - 1):
                s0, s1 = bounds[i], bounds[i + 1]; rows = [r for r in per if s0 <= r['sec'] < s1] or per[-1:]
                sharp = np.median([r['sharp'] for r in rows]); mot = np.median([r['motion_px'] for r in rows])
                fac = max(r['faces'] for r in rows); sm = sum(r['smiles'] for r in rows)
                expo = np.mean([r['expo'] for r in rows]); ld = sum(r['loud'] for r in rows)
                bok = np.median([r['bokeh'] for r in rows]); col = np.median([r['colour'] for r in rows]); act = np.mean([r['action'] for r in rows])
                steady = [r['sec'] for r in rows if r['motion_px'] <= np.percentile([q['motion_px'] for q in rows], 30)]
                # auto rating 1-5: sharp, steady, well exposed; people and smiles and loud reactions count up
                score = (min(sharp, 400) / 400) * 1.6 + (1 - min(mot, 8) / 8) * 1.0 + (1 - min(abs(expo - 0.45), 0.35) / 0.35) * 0.6 \
                    + min(fac, 4) * 0.25 + min(sm, 4) * 0.3 + min(ld, 3) * 0.2
                shots.append({'file': rel, 'shot': i + 1, 'in': round(s0, 2), 'out': round(s1, 2), 'len': round(s1 - s0, 2),
                              'fps': info['fps'], 'orient': inv[-1]['orient'], 'sharp': round(float(sharp), 1),
                              'motion_px': round(float(mot), 2), 'expo': round(float(expo), 3), 'faces_max': fac,
                              'smiles': sm, 'loud_secs': ld, 'bokeh': round(float(bok), 1), 'colour': round(float(col), 1),
                              'action': round(float(act), 1), 'steadiest_sec': steady[0] if steady else '',
                              'auto_rating': max(1, min(5, round(score))),
                              'slowmo_ok': int(info['fps'] >= 50), 'tags': '', 'rating': '', 'note': ''})
            step = max(1, len(fr) // 600)                    # cap very long clips at ~600 tiles
            idx = list(range(0, len(fr), step))
            small = [cv2.resize(fr[i], (240, int(240 * fr[i].shape[0] / fr[i].shape[1]))) for i in idx]
            lab = [f'{i}s' + (' *' if i in loud else '') for i in idx]
            sheet(small, lab, out / 'sheets' / p.stem, f'{rel}   * = loud moment')
        else:
            im, t = open_photo(p)
            W, H = im.size; small = im.copy(); small.thumbnail((1280, 1280))
            _, st = frame_stats(np.asarray(small))
            flag = messaging_copy(p.name, W, H, 0, 'photo')
            inv.append({'file': rel, 'kind': 'photo', 'w': W, 'h': H, 'fps': '', 'dur': '', 'codec': p.suffix.lower()[1:],
                        'mbps': '', 'orient': 'portrait' if H > W else 'landscape', 'hdr': '',
                        'taken': t.strftime('%Y-%m-%d %H:%M:%S'), 'flag': 'CHECK: looks like a compressed copy' if flag else ''})
            st.update({'file': rel, 'w': W, 'h': H, 'taken': t.strftime('%Y-%m-%d %H:%M:%S'), '_hash': phash(small), '_orb': orb_feats(small)})
            photos.append(st); print(f'  photo {rel}: {W}x{H}')
    # near-duplicate groups (bursts): same group when the hashes differ in <= 22 of 64 bits (bursts measure 16-18, different scenes 30+)
    photos.sort(key=lambda r: r['taken']); grp = 0
    for i, r in enumerate(photos):
        r['dup_group'] = None
        for q in photos[max(0, i - 8):i]:
            if (r['_hash'] != q['_hash']).sum() <= 22 and (r['w'] > r['h']) == (q['w'] > q['h']) \
                    and same_moment(r['_orb'], q['_orb']) >= 0.012:   # bursts 0.02-0.5, other scenes ~0
                r['dup_group'] = q['dup_group']; break
        if r['dup_group'] is None:
            grp += 1; r['dup_group'] = grp
    for r in photos:
        r.pop('_hash'); r.pop('_orb')

    def write(name, rows):
        if not rows:
            return
        keys = list(dict.fromkeys(k for r in rows for k in r))
        with open(out / name, 'w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, keys); w.writeheader(); w.writerows(rows)
    inv.sort(key=lambda r: r['taken'])
    write('inventory.csv', inv); write('seconds.csv', secs_rows); write('shotlog.csv', shots); write('photos.csv', photos)
    if photos:
        thumbs, labs = [], []
        for r in photos:
            im, _ = open_photo(ev / r['file'], 360)
            c = Image.new('RGB', (360, 360), (16, 16, 16)); c.paste(im, ((360 - im.size[0]) // 2, (360 - im.size[1]) // 2))
            thumbs.append(np.asarray(c)); labs.append(f'{Path(r["file"]).name[:22]} g{r["dup_group"]}')
        sheet(thumbs, labs, out / 'photos_sheet', f'{ev.name} photos in time order (gN = near-duplicate group)', per=48, cols=8)
    if a.whisper:
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            sys.exit('run  pip install faster-whisper  to transcribe speech')
        m = WhisperModel('small.en', device='cpu', compute_type='int8')
        with open(out / 'transcripts.txt', 'w', encoding='utf-8') as f:
            for r in inv:
                if r['kind'] != 'video':
                    continue
                segs, _ = m.transcribe(str(ev / r['file']), vad_filter=True)
                f.write(f'=== {r["file"]}\n')
                for s in segs:
                    f.write(f'[{s.start:7.2f} -> {s.end:7.2f}] {s.text.strip()}\n')
        print('transcripts written')
    vids = [r for r in inv if r['kind'] == 'video']; bad = [r['file'] for r in inv if r['flag']]
    hi = sum(1 for r in vids if max(r['w'], r['h']) >= 3840)
    with open(out / 'summary.md', 'w', encoding='utf-8') as f:
        f.write(f'# {ev.name}\n\n- {len(vids)} clips, {sum(r["dur"] for r in vids) / 60:.1f} min of footage; '
                f'{hi} in 4K; {sum(1 for r in vids if r["fps"] >= 50)} at 50 fps or more (slow-motion ready)\n'
                f'- {len(photos)} photos in {grp} distinct moments\n- {len(shots)} shots logged\n'
                f'- Master resolution: {"4K" if vids and hi / len(vids) >= 0.5 else "1080p"}\n')
        def top(key, title, n=12, minv=None):
            rows = sorted((r for r in shots if minv is None or r[key] >= minv), key=lambda r: -r[key])[:n]
            if rows:
                f.write(f'\n## {title}\n' + ''.join(f'- {r["file"]} {r["in"]}-{r["out"]}s  {key} {r[key]}  (steadiest second: {r["steadiest_sec"]})\n' for r in rows))
        top('bokeh', 'Blurred backgrounds (shallow focus): the subject stands out', minv=4.0)
        top('colour', 'Most colourful lighting')
        top('action', 'Most action (people moving: games, bowling, dancing)')
        top('smiles', 'Most smiles', minv=1)
        if bad:
            f.write('\n## Check these: they look like compressed copies\nLow resolution or bitrate, or a messaging-app name. Replace them with the originals if you can:\n')
            f.writelines(f'- {b}\n' for b in bad)
    print((out / 'summary.md').read_text(encoding='utf-8'))


if __name__ == '__main__':
    main()
