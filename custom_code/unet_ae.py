"""1-D U-Net denoising autoencoder for whole light curves.

A convolutional U-Net on a regular slot grid with no timestamps: gaps are masked, and
skip dropout keeps the bottleneck meaningful.

Input per slot (3 channels): asinh((A-1)/FLUX_SCALE), A_err/FLUX_SCALE, observed (0/1);
both flux channels are 0 at unobserved slots. Any length that is a multiple of
2**depth works (pad with unobserved slots).

Architecture:
- encoder: stem conv, then `depth` levels of [residual block -> stride-2 conv]. Each
  level's output before downsampling is a skip.
- bottleneck: residual block, 1x1 conv to `latent_dim` channels = the latent sequence z
  (one latent_dim-vector per 2**depth slots; 64 slots ~ 13 h at depth 6).
- decoder: 1x1 conv up, then per level [transposed stride-2 conv -> concat(skip * keep)
  -> 1x1 merge -> residual block], then a 1x1 head -> predicted (A-1)/FLUX_SCALE.
- normalisation: LayerNorm over channels at each position only (no statistic over the
  length axis, so nothing global can carry the sequence length).
- skip dropout: `keep` (B,) in {0, 1} multiplies every skip of a sample. Training draws
  keep ~ Bernoulli(1 - skip_drop_p) per sample, so the bottleneck alone must be able to
  rebuild the curve. Evaluate with keep = 1 (denoiser) and keep = 0 (bottleneck only).
"""
from __future__ import annotations

import torch
import torch.nn as nn
import torch.nn.functional as F

MODEL_TYPE = "unet_ae"
FLUX_SCALE = 0.01


class ChannelNorm(nn.Module):
    def __init__(self, c: int):
        super().__init__()
        self.ln = nn.LayerNorm(c)

    def forward(self, x):                      # (B, C, L)
        return self.ln(x.transpose(1, 2)).transpose(1, 2)


class ResBlock(nn.Module):
    def __init__(self, c: int, k: int):
        super().__init__()
        self.n1, self.c1 = ChannelNorm(c), nn.Conv1d(c, c, k, padding=k // 2)
        self.n2, self.c2 = ChannelNorm(c), nn.Conv1d(c, c, k, padding=k // 2)

    def forward(self, x):
        h = self.c1(F.gelu(self.n1(x)))
        return x + self.c2(F.gelu(self.n2(h)))


class UNetAE(nn.Module):
    model_type = MODEL_TYPE

    def __init__(self, widths=(48, 64, 96, 128, 192, 192), latent_dim: int = 16, kernel: int = 3):
        super().__init__()
        widths = tuple(int(w) for w in widths)
        self.config = dict(widths=list(widths), latent_dim=latent_dim, kernel=kernel)
        self.depth = len(widths)
        self.stride = 2 ** self.depth
        k = kernel
        self.stem = nn.Conv1d(3, widths[0], k, padding=k // 2)
        nxt = list(widths[1:]) + [widths[-1]]
        self.enc = nn.ModuleList([ResBlock(w, k) for w in widths])
        self.down = nn.ModuleList([nn.Conv1d(w, w2, 4, stride=2, padding=1) for w, w2 in zip(widths, nxt)])
        wb = widths[-1]
        self.mid = ResBlock(wb, k)
        self.to_z = nn.Conv1d(wb, latent_dim, 1)
        self.from_z = nn.Conv1d(latent_dim, wb, 1)
        self.mid_dec = ResBlock(wb, k)
        self.up = nn.ModuleList([nn.ConvTranspose1d(w2, w, 4, stride=2, padding=1) for w, w2 in zip(widths, nxt)])
        self.merge = nn.ModuleList([nn.Conv1d(2 * w, w, 1) for w in widths])
        self.dec = nn.ModuleList([ResBlock(w, k) for w in widths])
        self.head_norm = ChannelNorm(widths[0])
        self.head = nn.Conv1d(widths[0], 1, 1)
        self._rf = None

    def receptive_field(self) -> int:
        """Input slots that can influence one latent position (measured by a gradient).
        kernel 3 / depth 6: 700 slots = 5.9 d; kernel 7: 1,720 slots = 14.5 d."""
        if self._rf is None:
            dev = next(self.parameters()).device
            n = 8 * self.stride + 4096
            x = torch.zeros(1, 3, n, device=dev, requires_grad=True)
            with torch.enable_grad():
                z, _ = self.encode(x)
                z[0, :, z.shape[-1] // 2].sum().backward()
            nz = torch.where(x.grad.abs().sum(1)[0] > 0)[0]
            self._rf = int(nz.max() - nz.min() + 1)
            self.zero_grad(set_to_none=True)
        return self._rf

    def encode(self, x):
        """x (B, 3, L) -> (z (B, latent_dim, L/stride), skips)."""
        if x.shape[-1] % self.stride:
            raise ValueError(f"length {x.shape[-1]} is not a multiple of {self.stride}")
        h = self.stem(x)
        skips = []
        for blk, dn in zip(self.enc, self.down):
            h = blk(h)
            skips.append(h)
            h = dn(h)
        return self.to_z(self.mid(h)), skips

    def decode(self, z, skips, keep=None):
        h = self.mid_dec(self.from_z(z))
        for i in reversed(range(self.depth)):
            h = self.up[i](h)
            s = skips[i] if keep is None else skips[i] * keep.view(-1, 1, 1).to(skips[i].dtype)
            h = self.dec[i](self.merge[i](torch.cat([h, s], dim=1)))
        return self.head(F.gelu(self.head_norm(h))).squeeze(1)       # (B, L), units of FLUX_SCALE

    def forward(self, x, keep=None):
        z, skips = self.encode(x)
        return {"z": z, "mu": self.decode(z, skips, keep)}


def latent_valid(mask: torch.Tensor, stride: int, crop_len: torch.Tensor | None = None,
                 rf: int | None = None, min_frac: float = 0.25) -> torch.Tensor:
    """(B, L) observed mask -> (B, L/stride) bool: latent positions whose own `stride`
    slots are at least `min_frac` observed and, if `crop_len` and `rf` are given, whose
    whole receptive field lies inside the crop [0, crop_len). Such a latent cannot tell
    how long the crop is (verified: identical when the light curve is extended). If a
    crop has no such position, its central valid position is used."""
    v = F.avg_pool1d(mask.unsqueeze(1).float(), stride, stride).squeeze(1) >= min_frac
    if crop_len is None or rf is None:
        return v
    centre = torch.arange(v.shape[1], device=v.device) * stride + stride / 2
    inside = (centre[None, :] - rf / 2 >= 0) & (centre[None, :] + rf / 2 <= crop_len.to(v.device)[:, None])
    out = v & inside
    for b in torch.where(out.sum(1) == 0)[0]:
        idx = torch.where(v[b])[0]
        if len(idx):
            out[b, idx[len(idx) // 2]] = True
    return out
