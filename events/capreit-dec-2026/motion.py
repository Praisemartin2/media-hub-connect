"""Camera stabilisation, optical-flow slow motion and speed curves for render_event.py.

Stabilisation (what pro stabilisers do, in plain terms):
  1. Track a few hundred corners from frame to frame on a small grey copy and fit the dominant motion
     (shift, rotation, scale) with RANSAC, so people moving in the foreground don't steer it.
  2. Chain those into the camera's path over the shot.
  3. Solve for the smoothest new path that stays inside a crop window: an L1-optimal path (Grundmann et al. 2011,
     the method behind YouTube's stabiliser). It is made of still, constant-speed and gently eased segments,
     so the result looks like a tripod, slider or gimbal rather than a floaty, wobbly average.
  4. Each frame is then shifted and rotated onto the new path. The renderer folds this into its own crop-and-move
     warp, so the picture is resampled only once.

Slow motion: a frame between two real frames is built from optical flow in both directions (DIS flow), with
occlusion-aware blending, instead of repeating or cross-fading frames, which is what makes slowed 24/30 fps
footage stutter or ghost.
"""
import math
import numpy as np
import cv2

AW = 960                      # analysis width (pixels)


# ---------------------------------------------------------------- motion estimation
def _features(g, n=480, grid=4):
    """Corners spread over a grid, so a busy patterned shirt can't outvote the room around it."""
    h, w = g.shape; out = []
    for gy in range(grid):
        for gx in range(grid):
            y0, y1, x0, x1 = gy * h // grid, (gy + 1) * h // grid, gx * w // grid, (gx + 1) * w // grid
            p = cv2.goodFeaturesToTrack(g[y0:y1, x0:x1], maxCorners=n // grid ** 2, qualityLevel=0.01,
                                        minDistance=max(5, w // 70), blockSize=5)
            if p is not None:
                out.append(p + np.float32([x0, y0]))
    return np.concatenate(out).astype(np.float32) if out else None


def track(frames):
    """Frame-to-frame similarity motion, centre-relative: list of 2x3 matrices (frame k -> k+1) and a quality flag."""
    h, w = frames[0].shape; c = np.float32([w / 2, h / 2])
    Ms, ok = [], []
    lk = dict(winSize=(21, 21), maxLevel=3, criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 30, 0.01))
    for a, b in zip(frames[:-1], frames[1:]):
        M = None
        p0 = _features(a)
        if p0 is not None and len(p0) >= 12:
            p1, st, _ = cv2.calcOpticalFlowPyrLK(a, b, p0, None, **lk)
            pb, st2, _ = cv2.calcOpticalFlowPyrLK(b, a, p1, None, **lk)
            good = (st[:, 0] == 1) & (st2[:, 0] == 1) & (np.linalg.norm((pb - p0)[:, 0], axis=1) < 0.8)
            if good.sum() >= 12:
                M, inl = cv2.estimateAffinePartial2D(p0[good, 0] - c, p1[good, 0] - c, method=cv2.RANSAC,
                                                     ransacReprojThreshold=1.0, maxIters=3000, confidence=0.995, refineIters=10)
                if M is None or inl is None or inl.sum() < max(10, 0.2 * good.sum()):
                    M = None
        ok.append(M is not None)
        Ms.append(M if M is not None else np.float64([[1, 0, 0], [0, 1, 0]]))
    # a step that jumps far beyond its neighbours is a mis-match (a flash, a blur), not the camera
    sh = np.array([np.hypot(M[0, 2], M[1, 2]) for M in Ms])
    if len(sh) >= 5:
        med = np.median(sh)
        for k in np.where(sh > max(8 * med, w * 0.08))[0]:
            Ms[k] = np.float64([[1, 0, 0], [0, 1, 0]]); ok[k] = False
    return Ms, ok


def trajectory(Ms):
    """Cumulative path: p_t = A_t p_0 + X_t. Returns X (N x 2) and the rotation angle of A_t (N)."""
    A = np.eye(2); X = np.zeros(2); xs, angs = [X.copy()], [0.0]
    for M in Ms:
        R, d = M[:, :2], M[:, 2]
        A = R @ A; X = R @ X + d
        xs.append(X.copy()); angs.append(math.atan2(A[1, 0], A[0, 0]))
    return np.array(xs), np.unwrap(np.array(angs))


# ---------------------------------------------------------------- smooth path
def _gauss(x, sigma):
    if sigma <= 0 or len(x) < 3:
        return x.copy()
    r = int(3 * sigma); k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2); k /= k.sum()
    return np.convolve(np.pad(x, r, mode='edge'), k, mode='valid')


def l1_path(x, lo, hi, w=(10.0, 1.0, 100.0)):
    """Smoothest path within [lo, hi] per frame, minimising w1|P'| + w2|P''| + w3|P'''| (L1, via linear programming)."""
    N = len(x)
    lo, hi = np.minimum(lo, hi), np.maximum(lo, hi)
    if lo.max() <= hi.min():                                   # a perfectly still camera fits
        return np.full(N, (lo.max() + hi.min()) / 2)
    try:
        from scipy.optimize import linprog
        from scipy import sparse
    except Exception:
        return np.clip(_gauss(x, 12), lo, hi)
    if N < 5:
        return np.clip(np.full(N, x.mean()), lo, hi)

    def D(order):
        coef = {1: [-1, 1], 2: [1, -2, 1], 3: [-1, 3, -3, 1]}[order]; m = N - order
        return sparse.diags([float(c) for c in coef], list(range(order + 1)), shape=(m, N))
    cost, nslack = [np.zeros(N)], []
    for o, wo in zip((1, 2, 3), w):
        nslack.append(N - o); cost.append(np.full(N - o, wo))
    nv = N + sum(nslack); rows = []; off = N
    for o, m in zip((1, 2, 3), nslack):
        Do = D(o); I = sparse.identity(m)
        def block(sign):
            parts = [sign * Do]
            if off > N:
                parts.append(sparse.csr_matrix((m, off - N)))
            parts.append(-I)
            rest = nv - off - m
            if rest:
                parts.append(sparse.csr_matrix((m, rest)))
            return sparse.hstack(parts)
        rows += [block(1), block(-1)]; off += m
    A = sparse.vstack(rows).tocsr(); b = np.zeros(A.shape[0])
    bounds = [(float(l), float(h)) for l, h in zip(lo, hi)] + [(0, None)] * (nv - N)
    r = linprog(np.concatenate(cost), A_ub=A, b_ub=b, bounds=bounds, method='highs')
    if r.status != 0:
        return np.clip(_gauss(x, 12), lo, hi)
    return r.x[:N]


def plan(frames, fps, mode='auto', max_crop=1.15):
    """Stabilisation plan for a shot from its small grey frames (one per decoded frame).

    mode: 'auto' (correct only real shake), 'smooth' (always), 'lock' (tripod-still when the crop allows).
    Returns None when the shot is steady enough as it is, else a dict used by matrix()."""
    if len(frames) < 4:
        return None
    h, w = frames[0].shape
    Ms, ok = track(frames)
    X, ang = trajectory(Ms)
    sig = max(2.0, 0.6 * fps)
    hp = np.stack([X[:, 0] - _gauss(X[:, 0], sig), X[:, 1] - _gauss(X[:, 1], sig)], 1)
    hpa = ang - _gauss(ang, sig)
    jit = np.percentile(np.abs(hp), 98, axis=0)               # shake amplitude in px (x, y)
    jit_a = float(np.percentile(np.abs(hpa), 98))
    shaky = jit.max() > w * 0.0025 or jit_a > math.radians(0.12)
    if mode == 'auto' and not shaky:
        return None
    # crop: enough room for the shake (and, in lock mode, for the whole drift)
    if mode == 'lock':
        need = np.array([np.ptp(X[:, 0]), np.ptp(X[:, 1])]) / 2 + 2
    else:
        need = jit * 2.2 + 2
    rot_need = (min(math.radians(2.0), jit_a * 2.5 + math.radians(0.05))) if jit_a > math.radians(0.05) else 0.0
    need_x = need[0] + rot_need * h / 2; need_y = need[1] + rot_need * w / 2
    sz = max(1.0 / max(1e-3, 1 - 2 * need_x / w), 1.0 / max(1e-3, 1 - 2 * need_y / h), 1.03)
    sz = min(sz, max_crop)
    Mx, My = w * (1 - 1 / sz) / 2, h * (1 - 1 / sz) / 2
    Wv, Hv = w / sz, h / sz
    # rotation first, allowed to use at most 40% of the vertical room
    amax = min(rot_need, 0.4 * My / (Wv / 2)) if rot_need else 0.0
    Sa = l1_path(ang, ang - amax, ang + amax) if amax > 0 else ang.copy()
    phi = Sa - ang
    bx = np.maximum(0.5, 0.95 * (Mx - (Hv / 2) * np.abs(phi)))
    by = np.maximum(0.5, 0.95 * (My - (Wv / 2) * np.abs(phi)))
    S = np.stack([l1_path(X[:, 0], X[:, 0] - bx, X[:, 0] + bx), l1_path(X[:, 1], X[:, 1] - by, X[:, 1] + by)], 1)
    # exact check: every corner of the crop window must stay inside the frame; widen the crop if needed
    def fits(s):
        hw, hh = w / s / 2, h / s / 2
        q = np.float64([[-hw, -hh], [hw, -hh], [hw, hh], [-hw, hh]])
        for t in range(len(X)):
            c, sn = math.cos(-phi[t]), math.sin(-phi[t])
            R = np.array([[c, -sn], [sn, c]])
            p = (q - S[t]) @ R.T + X[t]
            if np.abs(p[:, 0]).max() > w / 2 or np.abs(p[:, 1]).max() > h / 2:
                return False
        return True
    s = sz
    while not fits(s) and s < 1.3:
        s += 0.005
    after = np.stack([S[:, 0] - _gauss(S[:, 0], sig), S[:, 1] - _gauss(S[:, 1], sig)], 1)
    return {'aw': w, 'ah': h, 'sz': float(s), 'X': X, 'S': S, 'phi': phi,
            'shake_px': float(np.hypot(*jit) / w * 1920), 'rot_deg': math.degrees(jit_a),
            'left_px': float(np.percentile(np.hypot(after[:, 0], after[:, 1]), 98) / w * 1920),
            'tracked': float(np.mean(ok)) if ok else 0.0}


def matrix(P, p, W0, H0):
    """3x3 matrix from working-frame pixels (W0 x H0) to the stabilised crop's pixels, at (fractional) frame p.
    Returns (matrix, crop width, crop height). Without a plan it is the identity on the full frame."""
    if P is None:
        return np.eye(3), float(W0), float(H0)
    n = len(P['phi']); p = min(max(p, 0.0), n - 1.0); i = int(math.floor(p)); j = min(i + 1, n - 1); f = p - i
    k = W0 / P['aw']
    phi = P['phi'][i] * (1 - f) + P['phi'][j] * f
    X = (P['X'][i] * (1 - f) + P['X'][j] * f) * k
    S = (P['S'][i] * (1 - f) + P['S'][j] * f) * k
    Wv, Hv = W0 / P['sz'], H0 / P['sz']
    c, s = math.cos(phi), math.sin(phi)
    T1 = np.array([[1, 0, -W0 / 2 - X[0]], [0, 1, -H0 / 2 - X[1]], [0, 0, 1]])
    R = np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]])
    T2 = np.array([[1, 0, Wv / 2 + S[0]], [0, 1, Hv / 2 + S[1]], [0, 0, 1]])
    return T2 @ R @ T1, Wv, Hv


# ---------------------------------------------------------------- speed curves
PRESETS = {                                   # (position in the shot 0..1, speed as a share of the slow speed or 1)
    'ramp_in': [(0, 'n'), (0.35, 's'), (1, 's')],          # normal, then eases into slow motion
    'ramp_out': [(0, 's'), (0.65, 's'), (1, 'n')],         # slow motion that speeds back up
    'ramp_dip': [(0, 'n'), (0.3, 's'), (0.72, 's'), (1, 'n')],   # normal, slow at the key moment, normal
}


def speed_points(spec, slow=0.4):
    """Speed keypoints [(u, speed)] from a number, a preset name or a list of [u, speed]."""
    if isinstance(spec, (int, float)):
        return [(0.0, float(spec)), (1.0, float(spec))]
    if isinstance(spec, str):
        pts = PRESETS.get(spec)
        if pts is None:
            raise ValueError(f'unknown speed preset "{spec}" (use a number, a list, or {", ".join(PRESETS)})')
        return [(u, slow if v == 's' else 1.0) for u, v in pts]
    pts = sorted((float(u), float(v)) for u, v in spec)
    if pts[0][0] > 0:
        pts.insert(0, (0.0, pts[0][1]))
    if pts[-1][0] < 1:
        pts.append((1.0, pts[-1][1]))
    return pts


def speed_at(pts, u):
    u = min(max(u, 0.0), 1.0)
    for (u0, v0), (u1, v1) in zip(pts[:-1], pts[1:]):
        if u <= u1:
            a = 0.0 if u1 == u0 else (u - u0) / (u1 - u0); a = a * a * (3 - 2 * a)   # eased, no sudden jumps
            return v0 + (v1 - v0) * a
    return pts[-1][1]


def time_map(pts, n, fps, head_f, slot_f):
    """Source seconds elapsed at each output frame (n + 1 values), integrating the speed curve over the slot."""
    tau = [0.0]
    for f in range(n):
        acc = 0.0
        for sub in range(4):                                   # midpoint rule, 4 steps per frame
            ff = f + (sub + 0.5) / 4
            acc += speed_at(pts, (ff - head_f) / max(1.0, slot_f))
        tau.append(tau[-1] + acc / 4 / fps)
    return np.array(tau)


# ---------------------------------------------------------------- optical-flow in-between frames
class FlowInterp:
    """Builds the frame at time t between two real frames, sampled straight into the output grid."""

    def __init__(self, aw=AW):
        self.aw = aw; self.key = None; self.grids = {}
        self.dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)

    def _small(self, F):
        h, w = F.shape[:2]; s = min(1.0, self.aw / w)
        g = cv2.resize((F >> 8).astype(np.uint8) if F.dtype == np.uint16 else F, (max(2, int(round(w * s))), max(2, int(round(h * s)))),
                       interpolation=cv2.INTER_AREA)
        return cv2.cvtColor(g, cv2.COLOR_RGB2GRAY), s

    def _flows(self, A, B, key):
        if key == self.key:
            return
        a, s = self._small(A); b, _ = self._small(B)
        F01 = self.dis.calc(a, b, None); F10 = self.dis.calc(b, a, None)
        h, w = a.shape; gx, gy = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
        # forward-backward consistency: large where a point is hidden in the other frame
        e0 = np.linalg.norm(F01 + cv2.remap(F10, gx + F01[..., 0], gy + F01[..., 1], cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE), axis=2)
        e1 = np.linalg.norm(F10 + cv2.remap(F01, gx + F10[..., 0], gy + F10[..., 1], cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE), axis=2)
        self.key, self.s, self.F01, self.F10, self.e0, self.e1 = key, s, F01, F10, e0, e1

    def _grid(self, w, h, coarse=False):
        k = (w, h, coarse)
        if k not in self.grids:
            u, v = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
            self.grids[k] = (u, v)
        return self.grids[k]

    def sample(self, A, B, t, M, size, key, interp=cv2.INTER_CUBIC):
        """Frame at time t (0..1) between A and B, warped by the 2x3 matrix M (frame pixels -> output) into size (w, h).
        The smooth fields (flow, visibility) are worked out on a quarter-size grid; only the final two
        lookups into the real frames run at full size."""
        self._flows(A, B, key)
        ow, oh = size; s = self.s
        Mi = cv2.invertAffineTransform(np.float32(M)).astype(np.float32)
        cw, ch = max(2, ow // 4), max(2, oh // 4); fx, fy = ow / cw, oh / ch
        uc, vc = self._grid(cw, ch, True)
        uc = (uc + 0.5) * fx - 0.5; vc = (vc + 0.5) * fy - 0.5                # coarse pixel centres in output pixels
        xs = (Mi[0, 0] * uc + Mi[0, 1] * vc + Mi[0, 2]) * s; ys = (Mi[1, 0] * uc + Mi[1, 1] * vc + Mi[1, 2]) * s
        F01 = cv2.remap(self.F01, xs, ys, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        F10 = cv2.remap(self.F10, xs, ys, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        Ft0 = (-(1 - t) * t) * F01 + (t * t) * F10                       # flow from the in-between frame to A
        Ft1 = ((1 - t) ** 2) * F01 - (t * (1 - t)) * F10                  # ... and to B (small-frame pixels)
        e0 = cv2.remap(self.e0, xs + Ft0[..., 0], ys + Ft0[..., 1], cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        e1 = cv2.remap(self.e1, xs + Ft1[..., 0], ys + Ft1[..., 1], cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        w0 = (1 - t) * np.exp(-(e0 / 1.5) ** 2); w1 = t * np.exp(-(e1 / 1.5) ** 2)
        tot = w0 + w1
        w0 = np.where(tot < 0.05, 1 - t, w0 / np.maximum(tot, 1e-6)).astype(np.float32)
        up = lambda a: cv2.resize(a, (ow, oh), interpolation=cv2.INTER_LINEAR)
        Ft0, Ft1, w0 = up(Ft0 / s), up(Ft1 / s), up(w0)
        u, v = self._grid(ow, oh)
        x = Mi[0, 0] * u + Mi[0, 1] * v + Mi[0, 2]; y = Mi[1, 0] * u + Mi[1, 1] * v + Mi[1, 2]
        ga = cv2.remap(A, x + Ft0[..., 0], y + Ft0[..., 1], interp, borderMode=cv2.BORDER_REFLECT).astype(np.float32)
        gb = cv2.remap(B, x + Ft1[..., 0], y + Ft1[..., 1], interp, borderMode=cv2.BORDER_REFLECT).astype(np.float32)
        out = cv2.blendLinear(ga, gb, w0, 1 - w0)
        return np.clip(out, 0, 65535 if A.dtype == np.uint16 else 255).astype(A.dtype)
