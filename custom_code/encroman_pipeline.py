"""EncRoman event pipeline for whole light curves of 7 d to one season.

No event time is required. Each light curve is described by its few most anomalous latent cells
("events"), and each event is classified FFP-like, flare-like or background. Events are found in
the latent space: a search in flux located FFPs more precisely but missed far more flares, and
its answers were no better. The quiet reference and the event classifier were fitted on both
clean and noisy versions of the training light curves.

Input: one light curve on the native slot grid (`DT` = 12.1418 min per slot, no timestamps):
flux `A`, error `E`, and an `observed` mask. Any linear flux unit with a positive baseline works,
because the input is divided by its median. `to_slot_grid` places timed samples on the grid.

Steps:
1. Model input (`model_input`): divide by the median observed flux. The channels are
   asinh((A - 1) / 0.01), E / 0.01, observed. This is exactly the training input transform with
   no injected noise.
2. Encode with the U-Net encoder: one 16-d latent per 64 slots (~13 h), called a cell.
   A cell is *interior* when its centre lies at least `edge_margin_slots` from both ends of the
   light curve and its own 64 slots are at least 25% observed. The reference and the classifier
   (steps 3-5) were fitted with half the 5.9 d receptive field, 350 slots (2.95 d), so a cell's
   whole receptive field lay inside. The bundle scores with 222 slots (1.87 d). Cells 1.9-2.9 d
   from an end then see part of the edge, but on validation light curves their quiet anomaly
   matches the interior's, and clean events there are found 87-90% of the time, where with 350
   slots they were never found. A cell 1-2 cells nearer is far more anomalous.
   A light curve with no such cell falls back to its central observed cell.
3. Anomaly of each cell: robust Mahalanobis distance squared from *quiet* training cells. Quiet
   cells are interior and at least 6 cells from every catalogued event (MinCovDet).
4. Events: the 3 most anomalous interior cells, with non-maximum suppression of +-5 cells.
5. Each event's features (its 16-d latent and log anomaly) go to a 3-class gradient-boosting
   classifier, giving P(background), P(FFP-like) and P(flare-like). It was trained on training
   light curves, with an event labelled FFP / flare when it lies within 5 cells of a catalogued one.
6. Light-curve answers:
     score_includes_ffp    = max over events of P(FFP-like)
     score_includes_flares = max over events of P(flare-like)
     n_flare_like          = number of events with P(flare-like) > 0.5
   These scores assume equal class priors (the classifier is class-balanced).
7. Calibrated probabilities, fitted on class-balanced validation light curves (whole seasons and
   7 d to one season, clean and noisy), all under EQUAL priors (half FFP, half flare light curves;
   `prior_shift` converts to another prior):
     p_includes_ffp    = isotonic map of score_includes_ffp alone
     p_includes_flares = isotonic map of score_includes_flares alone
       Each rises only with its own evidence, so a light curve with neither event gets both low.
     p_ffp_vs_flare    = P(FFP | logit score_includes_ffp, logit score_includes_flares, n_flare_like):
       logistic regression, then an isotonic map of its output. CLOSED WORLD: valid only when the
       light curve is known to hold an FFP or flares (never neither, never both). "No flares found"
       raises it: faint FFPs are missed far more often than flares, so most light curves with nothing
       found are FFPs (test: 58-88%), and they get ~0.65-0.75. A quiet light curve gets the same.
     nothing_found = no event has P(FFP-like) > 0.5 and none has P(flare-like) > 0.5 (all three vector
       slots empty). It flags the light curves whose p_ffp_vs_flare rests on absence of evidence;
       p_ffp_vs_flare keeps its calibrated value rather than being forced to 0.5.
8. Fixed-length light-curve vector ("three gated event slots", 54 numbers):
     slot "ffp":    the event with the largest P(FFP-like)
     slot "flare1": the event with the largest P(flare-like)
     slot "flare2": the event with the second-largest P(flare-like)
   Each slot is the event's 16 latent numbers + its log anomaly. A slot whose event has P <= 0.5 for
   the slot's class is empty: it holds the quiet reference (its centre and log 16, a typical quiet
   cell). The 3 answers follow. Gating keeps light-curve length out of the vector (validation: R^2
   of length within FFP light curves -0.05 to 0.02; 0.18-0.24 ungated).
9. UMAP: the vector is standardised (`umap_input`) and projected into a 2-d map fitted once on
   validation light curves' vectors (`umap_coords`, one light curve at a time), so every light curve
   lands in the same map, at a position that does not depend on the other light curves passed with it.

Usage:
    from EncRoman import EventPipeline, model_input
    pipe = EventPipeline.load("model/EncRoman_bundle.pt")
    out = pipe.predict([model_input(A, E, observed)])[0]
    out["p_includes_ffp"], out["p_includes_flares"], out["p_ffp_vs_flare"], out["vector"], out["umap"], out["events"]
"""
from __future__ import annotations

import os
import sys


def _numba_workqueue_threads():
    """Use numba's own "workqueue" threading layer (for UMAP and pynndescent) unless the user chose one.
    In a pip-installed environment on macOS, numba's default "omp" layer crashed UMAP's transform with
    a segmentation fault once torch had been imported (seen with the pinned versions in a fresh
    environment; a conda environment did not crash). "workqueue" is always available and gave
    identical outputs on the 200 example light curves."""
    if os.environ.get("NUMBA_THREADING_LAYER"):
        return
    os.environ["NUMBA_THREADING_LAYER"] = "workqueue"
    if "numba" in sys.modules:                       # numba imported already: set its config too
        sys.modules["numba"].config.THREADING_LAYER = "workqueue"


_numba_workqueue_threads()

import numpy as np  # noqa: E402
import torch  # noqa: E402

from .encroman_constants import BUCKET, DT, FLUX_SCALE
from .unet_ae import UNetAE, latent_valid

N_EVENTS = 3            # events per light curve
NMS_CELLS = 5           # non-maximum suppression half-width (cells)
QUIET_CELLS = 6         # reference cells lie at least this far from every catalogued event
LABEL_TOL_CELLS = 5     # an event within this many cells of a catalogued one takes its class
FLARE_LIKE_P = 0.5      # threshold of n_flare_like, and the gate of the vector's slots
QUIET_LOG_ANOMALY = float(np.log(16.0))   # log anomaly of an empty slot (median quiet validation cell: 2.6)
CLASSES = ("background", "ffp_like", "flare_like")
SLOTS = ("ffp", "flare1", "flare2")
ANSWERS = ("score_includes_ffp", "score_includes_flares", "n_flare_like")
CONSTANTS = dict(N_EVENTS=N_EVENTS, NMS_CELLS=NMS_CELLS, QUIET_CELLS=QUIET_CELLS, LABEL_TOL_CELLS=LABEL_TOL_CELLS,
                 FLARE_LIKE_P=FLARE_LIKE_P, QUIET_LOG_ANOMALY=QUIET_LOG_ANOMALY)


def vector_columns(latent_dim: int = 16) -> list[str]:
    """Names of the fixed-length vector's numbers, in order."""
    cols = []
    for s in SLOTS:
        cols += [f"{s}_z{k:02d}" for k in range(latent_dim)] + [f"{s}_log_anomaly"]
    return cols + list(ANSWERS)


def joint_features(s_ffp, s_fl, n_fl) -> np.ndarray:
    """Inputs of the p_ffp_vs_flare model: logits of the two scores (clipped at 1e-4) and n_flare_like."""
    lg = lambda p: np.log(np.clip(np.asarray(p, float), 1e-4, 1 - 1e-4) / (1 - np.clip(np.asarray(p, float), 1e-4, 1 - 1e-4)))
    return np.c_[lg(s_ffp), lg(s_fl), np.asarray(n_fl, float)]


def prior_shift(p, prior_ffp: float):
    """Equal-prior P(includes an FFP) -> the same probability when a fraction `prior_ffp` of the
    light curves are FFP (the rest flare): odds are multiplied by prior_ffp / (1 - prior_ffp)."""
    p = np.asarray(p, float)
    r = prior_ffp / (1.0 - prior_ffp)
    return p * r / (p * r + (1.0 - p))


def model_input(A, E, observed) -> np.ndarray:
    """(L,) flux, error, observed mask -> (3, L) float32 model input (no injected noise).
    Arithmetic identical to the training input transform with no injected noise."""
    o = np.asarray(observed, bool)
    if o.sum() == 0:
        raise ValueError("light curve has no observed slot")
    A = np.where(o, np.asarray(A, np.float64), 1.0)
    E = np.where(o, np.asarray(E, np.float64), 1.0)
    med = np.median(A[o])
    A, E = A / med, E / med
    m_in = np.median(A[o])                       # the training transform divides twice; kept for bit-identity
    A, E = A / m_in, E / m_in
    f = np.where(o, np.arcsinh((A - 1.0) / FLUX_SCALE), 0.0)
    e = np.where(o, E / FLUX_SCALE, 0.0)
    return np.stack([f, e, o.astype(np.float64)]).astype(np.float32)


def to_slot_grid(t_days, flux, err, t0: float | None = None):
    """Timed samples -> (A, E, observed) on the slot grid, by nearest slot (no interpolation).
    When several samples fall in one slot, the one nearest the slot centre is kept.
    t0 (default: the first time) is the time of slot 0."""
    t = np.asarray(t_days, np.float64)
    ok = np.isfinite(t) & np.isfinite(flux) & np.isfinite(err)
    t, flux, err = t[ok], np.asarray(flux, np.float64)[ok], np.asarray(err, np.float64)[ok]
    t0 = t.min() if t0 is None else t0
    pos = (t - t0) / DT
    slot = np.round(pos).astype(np.int64)
    keep = slot >= 0
    slot, pos, flux, err = slot[keep], pos[keep], flux[keep], err[keep]
    order = np.lexsort((np.abs(pos - slot), slot))        # by slot, nearest first
    first = np.r_[True, slot[order][1:] != slot[order][:-1]]
    sel = order[first]
    L = int(slot.max()) + 1
    A, E, o = np.ones(L), np.ones(L), np.zeros(L, bool)
    A[slot[sel]], E[slot[sel]], o[slot[sel]] = flux[sel], err[sel], True
    return A, E, o


def nms_pick(score: np.ndarray, allowed: np.ndarray, k: int = N_EVENTS, w: int = NMS_CELLS) -> list[int]:
    """Indices of the k highest allowed scores, each suppressing +-w cells around it."""
    ss = np.where(allowed, score, -np.inf).astype(np.float64)
    idx = np.arange(len(score))
    out = []
    while len(out) < k and np.isfinite(ss).any():
        j = int(np.argmax(ss))
        out.append(j)
        ss[np.abs(idx - j) <= w] = -np.inf
    return out


def default_device() -> str:
    if torch.cuda.is_available():
        return "cuda"
    return "mps" if torch.backends.mps.is_available() else "cpu"


class EventPipeline:
    """Encoder + quiet-cell reference + event classifier (+ calibrators, scaler and UMAP), one file."""

    def __init__(self, model: UNetAE, device="cpu", ref_location=None, ref_precision=None,
                 classifier=None, info: dict | None = None, calibrators: dict | None = None,
                 scaler=None, umap=None, umap_reference: dict | None = None, edge_margin_slots: int | None = None):
        self.device = torch.device(device)
        self.model = model.to(self.device).eval()
        self.stride = model.stride
        self.rf = model.receptive_field()
        # a cell is scored only when its centre lies >= this many slots from both ends
        # (None: half the receptive field, the stage-1 fit's rule)
        self.edge_margin_slots = int(edge_margin_slots) if edge_margin_slots is not None else self.rf // 2
        self.ref_location, self.ref_precision = ref_location, ref_precision
        self.classifier = classifier
        self.info = dict(info or {})
        self.calibrators = calibrators          # {"p_includes_ffp": iso, "p_includes_flares": iso,
                                                #  "p_ffp_vs_flare": {"lr": logistic, "iso": iso}}
        self.scaler, self.umap = scaler, umap   # StandardScaler and UMAP of the fixed-length vector
        self.umap_reference = umap_reference    # the map's own points (dict of arrays), for plotting

    # --- construction / persistence ------------------------------------------
    @classmethod
    def load(cls, path, device=None):
        """Load a bundle. It holds pickled scikit-learn / UMAP objects: load only bundles you trust,
        with the library versions recorded in info["versions"]."""
        b = torch.load(path, map_location="cpu", weights_only=False)
        bad = {k: (v, CONSTANTS.get(k)) for k, v in b["constants"].items() if CONSTANTS.get(k) != v}
        if bad:
            raise ValueError(f"bundle constants differ from this code's (bundle, code): {bad}")
        model = UNetAE(**b["model_config"])
        model.load_state_dict(b["state_dict"])
        return cls(model, device or default_device(), b["ref_location"], b["ref_precision"], b["classifier"],
                   b["info"], b.get("calibrators"), b.get("scaler"), b.get("umap"), b.get("umap_reference"),
                   b.get("edge_margin_slots"))

    # --- steps -----------------------------------------------------------------
    @torch.no_grad()
    def latents(self, xs: list[np.ndarray], batch: int = 32) -> list[tuple[np.ndarray, np.ndarray]]:
        """Model inputs (3, L) -> per light curve (z (16, n_cells) float32, interior (n_cells,) bool).
        Each light curve is padded with unobserved slots to its own multiple of BUCKET, as in training
        (one crop length per training batch), and only light curves with the same padded length share a
        batch. Explicit padding slots give non-zero activations after the first layer, while the
        convolutions' implicit padding beyond the tensor stays zero, so a cell whose receptive field
        passes the light curve's end (scored when edge_margin_slots < rf / 2) would otherwise depend on
        the longest light curve in its batch (by up to 4.2 in a latent number)."""
        order = np.argsort([x.shape[1] for x in xs], kind="stable")
        groups: dict[int, list[int]] = {}
        for j in order:
            groups.setdefault(int(np.ceil(xs[j].shape[1] / BUCKET)), []).append(int(j))
        chunks = [(nb * BUCKET, g[i:i + batch]) for nb, g in sorted(groups.items()) for i in range(0, len(g), batch)]
        out = [None] * len(xs)
        for Lp, idx in chunks:
            lens = [xs[j].shape[1] for j in idx]
            xb = np.zeros((len(idx), 3, Lp), np.float32)
            for k, j in enumerate(idx):
                xb[k, :, :lens[k]] = xs[j]
            x = torch.from_numpy(xb).to(self.device)
            z, _ = self.model.encode(x)
            inter = latent_valid(x[:, 2], self.stride, torch.tensor(lens), 2 * self.edge_margin_slots).cpu().numpy()
            zc = z.float().cpu().numpy()
            for k, j in enumerate(idx):
                nc = int(np.ceil(lens[k] / self.stride))
                out[j] = (zc[k][:, :nc], inter[k][:nc])
        return out

    def anomaly(self, z: np.ndarray) -> np.ndarray:
        """(16, n) latents -> (n,) robust Mahalanobis distance squared from the quiet reference."""
        d = z.T.astype(np.float64) - self.ref_location
        return np.einsum("ij,jk,ik->i", d, self.ref_precision, d)

    def events(self, z: np.ndarray, interior: np.ndarray):
        """-> (cells (n,), features (n, 17) = latent + log anomaly), n <= N_EVENTS."""
        a = self.anomaly(z)
        cells = np.array(nms_pick(a, interior), int)
        feats = np.c_[z[:, cells].T, np.log(a[cells])] if len(cells) else np.zeros((0, z.shape[0] + 1))
        return cells, feats

    def event_table(self, xs: list[np.ndarray], Z=None):
        """All events of many light curves as arrays: features (N, 17), light-curve index (N,),
        cell (N,), class probabilities (N, 3) (None before the classifier is fitted)."""
        Z = self.latents(xs) if Z is None else Z
        F, lc, cells = [], [], []
        for i, (z, inter) in enumerate(Z):
            c, f = self.events(z, inter)
            F.append(f); lc.append(np.full(len(c), i)); cells.append(c)
        F, lc, cells = np.concatenate(F), np.concatenate(lc), np.concatenate(cells)
        P = self.classifier.predict_proba(F) if (self.classifier is not None and len(F)) else None
        return F, lc, cells, P

    @staticmethod
    def answers(P: np.ndarray, lc: np.ndarray, n_lc: int) -> dict:
        """Per light curve: score_includes_ffp, score_includes_flares, n_flare_like (NaN / 0 with no event)."""
        s_ffp, s_fl, n_fl = np.full(n_lc, -np.inf), np.full(n_lc, -np.inf), np.zeros(n_lc, int)
        np.maximum.at(s_ffp, lc, P[:, 1]); np.maximum.at(s_fl, lc, P[:, 2]); np.add.at(n_fl, lc, P[:, 2] > FLARE_LIKE_P)
        return dict(score_includes_ffp=np.where(np.isfinite(s_ffp), s_ffp, np.nan),
                    score_includes_flares=np.where(np.isfinite(s_fl), s_fl, np.nan), n_flare_like=n_fl)

    def lc_vectors(self, F: np.ndarray, lc: np.ndarray, P: np.ndarray, n_lc: int) -> np.ndarray:
        """Fixed-length vectors (n_lc, 54), columns `vector_columns()`: three gated event slots
        (most FFP-like, most and second-most flare-like event; latent + log anomaly; an event with
        P <= FLARE_LIKE_P for the slot's class leaves the slot at the quiet reference) + the answers.
        A light curve with no event gets a row of NaN."""
        pad = np.r_[np.asarray(self.ref_location, np.float64), QUIET_LOG_ANOMALY]   # float64: log 16 unrounded
        ans = self.answers(P, lc, n_lc)
        V = np.full((n_lc, 3 * len(pad) + len(ANSWERS)), np.nan)
        for i in range(n_lc):
            m = np.where(lc == i)[0]
            if len(m) == 0:
                continue
            Fi, Pi = F[m], P[m]
            jf = int(np.argmax(Pi[:, 1]))
            ol = np.argsort(-Pi[:, 2], kind="stable")
            s_ffp = Fi[jf] if Pi[jf, 1] > FLARE_LIKE_P else pad
            s_fl1 = Fi[ol[0]] if Pi[ol[0], 2] > FLARE_LIKE_P else pad
            s_fl2 = Fi[ol[1]] if len(ol) > 1 and Pi[ol[1], 2] > FLARE_LIKE_P else pad
            V[i] = np.r_[s_ffp, s_fl1, s_fl2, [ans[k][i] for k in ANSWERS]]
        return V

    def calibrate(self, s_ffp: np.ndarray, s_fl: np.ndarray, n_fl: np.ndarray) -> dict:
        """Answers -> equal-prior probabilities p_includes_ffp, p_includes_flares and (closed world)
        p_ffp_vs_flare. NaN scores (no event) give NaN."""
        s_ffp, s_fl = np.asarray(s_ffp, float), np.asarray(s_fl, float)
        out = {}
        for name, s in (("p_includes_ffp", s_ffp), ("p_includes_flares", s_fl)):
            p = np.full(len(s), np.nan)
            ok = np.isfinite(s)
            if self.calibrators is not None and ok.any():
                p[ok] = self.calibrators[name].predict(s[ok])
            out[name] = p
        p = np.full(len(s_ffp), np.nan)
        ok = np.isfinite(s_ffp) & np.isfinite(s_fl)
        j = (self.calibrators or {}).get("p_ffp_vs_flare")
        if j is not None and ok.any():
            p[ok] = j["iso"].predict(j["lr"].predict_proba(joint_features(s_ffp[ok], s_fl[ok], np.asarray(n_fl)[ok]))[:, 1])
        out["p_ffp_vs_flare"] = p
        return out

    def umap_input(self, V: np.ndarray) -> np.ndarray:
        """Fixed-length vectors -> the standardised vectors the UMAP takes."""
        return self.scaler.transform(np.asarray(V, dtype=float))

    def umap_coords(self, V: np.ndarray) -> np.ndarray:
        """Fixed-length vectors -> (n, 2) coordinates in the shipped map (NaN rows stay NaN).
        Each vector is projected on its own (~2 ms each). UMAP's transform shares its random draws
        across all points of one call, so projecting a batch makes each point depend on the others
        (on the 200 example light curves: median 0.04, max 2.0 map units between all-at-once and
        one-at-a-time; reference points lie a median 0.018 apart). One at a time,
        the same vector always gives the same coordinates."""
        V = np.asarray(V, dtype=float)              # also accepts a DataFrame with nullable integer columns
        out = np.full((len(V), 2), np.nan)
        ok = np.where(np.isfinite(V).all(1))[0]
        if self.umap is not None and len(ok):
            X = self.umap_input(V[ok])
            for j, i in enumerate(ok):
                out[i] = self.umap.transform(X[j:j + 1])[0]
        return out

    def predict(self, xs: list[np.ndarray], return_sequence: bool = False) -> list[dict]:
        """Model inputs (see `model_input`) -> one dict per light curve: the answers, `nothing_found`, the
        calibrated probabilities, the fixed-length `vector`, its `umap` coordinates, and its events (cell, centre
        slot and day from the start, latent, log anomaly, class probabilities).
        return_sequence adds the whole latent sequence `z` and its `interior` mask."""
        Z = self.latents(xs)
        F, lc, cells, P = self.event_table(xs, Z)
        ans = self.answers(P, lc, len(xs)) if P is not None else None
        if ans is not None:
            cal = self.calibrate(ans["score_includes_ffp"], ans["score_includes_flares"], ans["n_flare_like"]) \
                if self.calibrators is not None else None
            V = self.lc_vectors(F, lc, P, len(xs))
            U = self.umap_coords(V) if self.umap is not None else None
        out = []
        for i, (z, inter) in enumerate(Z):
            m = lc == i
            evs = [dict(cell=int(c), slot_centre=int(c * self.stride + self.stride // 2),
                        day_centre=float((c * self.stride + self.stride / 2) * DT),
                        latent=f[:-1].astype(np.float32), log_anomaly=float(f[-1]),
                        **({k: float(p[j]) for j, k in enumerate(CLASSES)} if P is not None else {}))
                   for c, f, p in zip(cells[m], F[m], (P[m] if P is not None else [None] * m.sum()))]
            d = dict(n_slots=int(xs[i].shape[1]), n_interior_cells=int(inter.sum()), events=evs)
            if ans is not None:
                d.update({k: (float(v[i]) if k != "n_flare_like" else int(v[i])) for k, v in ans.items()})
                d["nothing_found"] = not (d["score_includes_ffp"] > FLARE_LIKE_P or d["score_includes_flares"] > FLARE_LIKE_P)
                if cal is not None:
                    d.update({k: float(v[i]) for k, v in cal.items()})
                d["vector"] = V[i]
                if U is not None:
                    d["umap"] = U[i]
            if return_sequence:
                d.update(z=z, interior=inter)
            out.append(d)
        return out

    def predict_tables(self, xs: list[np.ndarray], ids=None):
        """`predict` as two pandas tables: one row per light curve (probabilities, nothing_found, umap_x,
        umap_y and the 54 vector numbers, whose last 3 are the answers) and one row per event (light curve id,
        rank by anomaly, cell, day, class probabilities, log anomaly, 16 latent numbers)."""
        import pandas as pd
        outs = self.predict(xs)
        ids = list(range(len(xs))) if ids is None else list(ids)
        cols = vector_columns(self.ref_location.shape[0])
        lc_rows, ev_rows = [], []
        for i, o in zip(ids, outs):
            row = dict(lc_id=i, n_slots=o["n_slots"], length_days=o["n_slots"] * DT,
                       n_interior_cells=o["n_interior_cells"], n_events=len(o["events"]))
            row.update({k: o.get(k, np.nan) for k in ("p_includes_ffp", "p_includes_flares", "p_ffp_vs_flare")})
            row["nothing_found"] = o.get("nothing_found", True)
            u = o.get("umap", np.full(2, np.nan))
            row.update(umap_x=u[0], umap_y=u[1])
            row.update(dict(zip(cols, o.get("vector", np.full(len(cols), np.nan)))))
            lc_rows.append(row)
            for r, e in enumerate(o["events"]):
                ev_rows.append(dict(lc_id=i, rank=r, cell=e["cell"], day_centre=e["day_centre"],
                                    **{f"p_{k}": e.get(k, np.nan) for k in CLASSES},
                                    log_anomaly=e["log_anomaly"],
                                    **{f"z{k:02d}": float(v) for k, v in enumerate(e["latent"])}))
        lc_df = pd.DataFrame(lc_rows)
        lc_df["n_flare_like"] = lc_df["n_flare_like"].astype("Int64")      # NaN only for a light curve with no event
        return lc_df, pd.DataFrame(ev_rows)
