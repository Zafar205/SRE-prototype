
import sys, json, time, torch, numpy as np, pandas as pd, soundfile as sf
from transformers import WhisperForConditionalGeneration, WhisperProcessor, GenerationConfig
manifest, repo, out_p, beams, bs, deadline, lang, allow_blank = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5]), float(sys.argv[6]), sys.argv[7], sys.argv[8] == "1"
df = pd.read_csv(manifest)
done = set()
try:
    done = {json.loads(l)["uid"] for l in open(out_p, encoding="utf-8") if l.strip()}
except FileNotFoundError: pass
df = df[~df.uid.isin(done)].sample(frac=1, random_state=0)       # random order: a cut-short run is still a fair sample
if "first" in df: df = df.sort_values("first", ascending=False, kind="stable")   # ...except priority clips (eval) go first
df = df.reset_index(drop=True)
print(f"[{repo}] {len(df)} clips to go", flush=True)
if df.empty: sys.exit(0)
try: proc = WhisperProcessor.from_pretrained(repo)
except Exception: proc = WhisperProcessor.from_pretrained("openai/whisper-large-v3")
dt = torch.float16
model = WhisperForConditionalGeneration.from_pretrained(repo, torch_dtype=dt).to("cuda").eval()
kw = dict(task="transcribe", num_beams=beams, max_new_tokens=440, do_sample=False)   # 28 s pieces need long outputs; 448 is Whisper's limit
if lang != "none": kw["language"] = lang
try:
    model.generate(torch.zeros(1, model.config.num_mel_bins, 3000, dtype=dt, device="cuda"), **{**kw, "max_new_tokens": 2})
except Exception as e:
    print("borrowing OpenAI generation config:", e, flush=True)
    model.generation_config = GenerationConfig.from_pretrained("openai/whisper-large-v3")
if allow_blank:          # Whisper normally forbids an empty transcript; Sukhan is trained to stop on non-speech
    model.generation_config.begin_suppress_tokens = None
    print("empty transcripts allowed", flush=True)
def run(paths):
    audio = [sf.read(p, dtype="float32")[0] for p in paths]
    f = proc.feature_extractor(audio, sampling_rate=16000, return_tensors="pt", return_attention_mask=True)
    with torch.inference_mode():
        ids = model.generate(f.input_features.to("cuda", dt), attention_mask=f.attention_mask.to("cuda"), **kw)
    return proc.batch_decode(ids, skip_special_tokens=True)
t0 = time.time()
with open(out_p, "a", encoding="utf-8") as fo:
    for s in range(0, len(df), bs):
        if time.time() > deadline:
            print(f"[{repo}] time budget reached after {s}/{len(df)} clips, stopping", flush=True); break
        b = df.iloc[s:s + bs]
        try: hyps = run(list(b.path))
        except Exception as e:
            print("batch failed, retrying one by one:", type(e).__name__, str(e)[:150], flush=True)
            torch.cuda.empty_cache(); hyps = []
            for p in b.path:
                try: hyps.append(run([p])[0])
                except Exception as e2: torch.cuda.empty_cache(); hyps.append(None); print("  clip failed:", p, str(e2)[:150], flush=True)
        for u, h in zip(b.uid, hyps):
            if h is not None: fo.write(json.dumps(dict(uid=u, hyp=h), ensure_ascii=False) + "\n")
        fo.flush()
        if (s // bs) % 20 == 0:
            el = time.time() - t0; n = s + len(b)
            print(f"[{repo}] {n}/{len(df)}  {el/60:.1f} min, ~{el/n*(len(df)-n)/60:.1f} min left", flush=True)
print(f"[{repo}] done in {(time.time()-t0)/60:.1f} min", flush=True)
