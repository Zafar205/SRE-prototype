"""Tiny Urdu ASR: a 4.5M-parameter Conformer-CTC student distilled from Urdu Sukhan ASR.

Usage:
    python tiny_urdu_asr.py <model_dir> audio1.wav [audio2.wav ...]      # model_dir holds student_fp32.pt + student_config.json
In Python:
    from tiny_urdu_asr import load, transcribe
    model, vocab = load("model_dir", int8=True)
    print(transcribe(model, vocab, "audio.wav"))
"""
import json, random, re, sys
from pathlib import Path
import numpy as np, torch, torch.nn as nn, torch.nn.functional as F
import librosa, soundfile as sf
SR = 16000


class LogMel(nn.Module):
    def __init__(self, n_mels=80):
        super().__init__()
        self.register_buffer("win", torch.hann_window(400), persistent=False)
        self.register_buffer("fb", torch.tensor(librosa.filters.mel(sr=SR, n_fft=400, n_mels=n_mels), dtype=torch.float32), persistent=False)
    def forward(self, wav, lens):                      # wav (B, T) float32
        spec = torch.stft(wav, 400, 160, 400, self.win, return_complex=True).abs().pow(2)
        x = torch.log(self.fb @ spec + 1e-6).transpose(1, 2)         # (B, frames, mels)
        flen = lens // 160 + 1
        mask = (torch.arange(x.size(1), device=x.device)[None] < flen[:, None]).unsqueeze(-1)
        n = flen.clamp(min=1)[:, None, None].float()
        mean = (x * mask).sum(1, keepdim=True) / n
        std = (((x - mean) * mask) ** 2).sum(1, keepdim=True).div(n).sqrt()
        return ((x - mean) / (std + 1e-5)) * mask, flen

def spec_augment(x, flen, F_=27, n_f=2, t_frac=0.05, n_t=5):
    B, T, Fd = x.shape
    x = x.clone()
    for b in range(B):
        for _ in range(n_f):
            f = random.randint(0, F_); f0 = random.randint(0, Fd - f); x[b, :, f0:f0 + f] = 0
        L = int(flen[b]); tmax = max(1, int(L * t_frac))
        for _ in range(n_t):
            t = random.randint(0, tmax); t0 = random.randint(0, max(0, L - t)); x[b, t0:t0 + t] = 0
    return x

def rope(x, base=10000):                              # x (B, H, T, Dh)
    Dh, T = x.size(-1), x.size(-2)
    inv = 1.0 / (base ** (torch.arange(0, Dh, 2, device=x.device, dtype=torch.float32) / Dh))
    ang = torch.arange(T, device=x.device, dtype=torch.float32)[:, None] * inv[None]
    cos, sin = ang.cos().to(x.dtype), ang.sin().to(x.dtype)
    x1, x2 = x[..., ::2], x[..., 1::2]
    return torch.stack((x1 * cos - x2 * sin, x1 * sin + x2 * cos), -1).flatten(-2)

class FFN(nn.Module):
    def __init__(s, d, m, p):
        super().__init__(); s.net = nn.Sequential(nn.LayerNorm(d), nn.Linear(d, d * m), nn.SiLU(), nn.Dropout(p), nn.Linear(d * m, d), nn.Dropout(p))
    def forward(s, x): return s.net(x)

class MHSA(nn.Module):
    def __init__(s, d, h, p):
        super().__init__(); s.h = h; s.ln = nn.LayerNorm(d); s.qkv = nn.Linear(d, 3 * d); s.o = nn.Linear(d, d); s.p = p; s.drop = nn.Dropout(p)
    def forward(s, x, mask):                         # mask (B, T) True = valid
        B, T, D = x.shape
        q, k, v = s.qkv(s.ln(x)).view(B, T, 3, s.h, D // s.h).permute(2, 0, 3, 1, 4)
        q, k = rope(q), rope(k)
        y = F.scaled_dot_product_attention(q, k, v, attn_mask=mask[:, None, None, :], dropout_p=s.p if s.training else 0.0)
        return s.drop(s.o(y.transpose(1, 2).reshape(B, T, D)))

class ConvModule(nn.Module):
    def __init__(s, d, k, p):
        super().__init__(); s.ln = nn.LayerNorm(d); s.pw1 = nn.Conv1d(d, 2 * d, 1); s.dw = nn.Conv1d(d, d, k, padding=k // 2, groups=d)
        s.ln2 = nn.LayerNorm(d); s.pw2 = nn.Conv1d(d, d, 1); s.drop = nn.Dropout(p)
    def forward(s, x, mask):
        y = s.ln(x).masked_fill(~mask[..., None], 0).transpose(1, 2)
        y = F.glu(s.pw1(y), dim=1).masked_fill(~mask[:, None, :], 0)
        y = s.dw(y).transpose(1, 2)
        y = F.silu(s.ln2(y)).transpose(1, 2)
        return s.drop(s.pw2(y).transpose(1, 2))

class ConformerBlock(nn.Module):
    def __init__(s, d, h, m, k, p):
        super().__init__(); s.ff1 = FFN(d, m, p); s.att = MHSA(d, h, p); s.conv = ConvModule(d, k, p); s.ff2 = FFN(d, m, p); s.ln = nn.LayerNorm(d)
    def forward(s, x, mask):
        x = x + 0.5 * s.ff1(x); x = x + s.att(x, mask); x = x + s.conv(x, mask); x = x + 0.5 * s.ff2(x)
        return s.ln(x)

class TinyUrduASR(nn.Module):
    def __init__(s, vocab, d=144, layers=8, heads=4, ffn_mult=4, kernel=31, dropout=0.1, n_mels=80):
        super().__init__()
        s.fe = LogMel(n_mels)
        s.sub = nn.Sequential(nn.Conv2d(1, d, 3, 2), nn.SiLU(), nn.Conv2d(d, d, 3, 2), nn.SiLU())
        f = ((n_mels - 1) // 2 - 1) // 2
        s.proj = nn.Sequential(nn.Linear(d * f, d), nn.Dropout(dropout))
        s.blocks = nn.ModuleList([ConformerBlock(d, heads, ffn_mult, kernel, dropout) for _ in range(layers)])
        s.head = nn.Linear(d, vocab)
    @staticmethod
    def sub_len(l): return ((l - 1) // 2 - 1) // 2
    def forward(s, wav, lens, augment=False):
        with torch.autocast(wav.device.type, enabled=False):
            x, flen = s.fe(wav.float(), lens)
        if augment: x = spec_augment(x, flen)
        x = s.sub(x.unsqueeze(1))                       # (B, d, T/4, F/4)
        B, Cc, T, Fq = x.shape
        x = s.proj(x.permute(0, 2, 1, 3).reshape(B, T, Cc * Fq))
        olen = s.sub_len(flen).clamp(min=1, max=T)
        mask = torch.arange(T, device=x.device)[None] < olen[:, None]
        for b in s.blocks: x = b(x, mask)
        return s.head(x), olen


def greedy_decode(logits, olen, vocab):
    out = []
    for row, L in zip(logits.argmax(-1).cpu(), olen.cpu()):
        ids = torch.unique_consecutive(row[:L]).tolist()
        out.append(re.sub(r"\s+", " ", "".join(vocab[i] for i in ids if i != 0)).strip())
    return out


def load(model_dir, int8=False, device="cpu"):
    model_dir = Path(model_dir)
    cfg = json.loads((model_dir / "student_config.json").read_text(encoding="utf-8"))
    c = cfg["config"]
    m = TinyUrduASR(len(cfg["vocab"]), c["D_MODEL"], c["N_LAYERS"], c["N_HEADS"], c["FFN_MULT"], c["CONV_KERNEL"], 0.0)
    m.load_state_dict(torch.load(model_dir / "student_fp32.pt", map_location="cpu"))
    m.eval()
    if int8:
        m = torch.ao.quantization.quantize_dynamic(m, {nn.Linear}, dtype=torch.qint8)
    return m.to(device), cfg["vocab"]


@torch.no_grad()
def transcribe(model, vocab, path_or_array, sr=SR):
    if isinstance(path_or_array, (str, Path)):
        a, sr = sf.read(str(path_or_array), dtype="float32", always_2d=True); a = a.mean(1)
    else:
        a = np.asarray(path_or_array, dtype=np.float32)
    if sr != SR: a = librosa.resample(a, orig_sr=sr, target_sr=SR)
    dev = next(model.parameters()).device if any(True for _ in model.parameters()) else torch.device("cpu")
    wav = torch.from_numpy(a)[None].to(dev)
    logits, olen = model(wav, torch.tensor([wav.size(1)], device=dev))
    return greedy_decode(logits, olen, vocab)[0]


if __name__ == "__main__":
    if len(sys.argv) < 3: print(__doc__); sys.exit(1)
    model, vocab = load(sys.argv[1])
    for p in sys.argv[2:]: print(f"{p}\t{transcribe(model, vocab, p)}")
