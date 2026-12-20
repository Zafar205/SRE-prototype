
import sys, json, time, csv, torch
from pathlib import Path
from transformers import AutoModelForCausalLM, AutoProcessor
from moss_transcribe_diarize.inference_utils import build_transcription_messages, generate_transcription, resolve_device

manifest, out_p, repo = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
done = set()
if out_p.exists():
    done = {json.loads(l)["uid"] for l in out_p.read_text(encoding="utf-8").splitlines() if l.strip()}
rows = [r for r in csv.DictReader(open(manifest, encoding="utf-8")) if r["uid"] not in done]
print("MOSS clips to do:", len(rows), flush=True)

device = resolve_device("auto")
bf16 = device.type == "cuda" and torch.cuda.get_device_capability()[0] >= 8
dtype = torch.bfloat16 if bf16 else torch.float32
print("device", device, "dtype", dtype, flush=True)
model = AutoModelForCausalLM.from_pretrained(repo, trust_remote_code=True, dtype="auto", attn_implementation="sdpa").to(dtype=dtype).to(device).eval()
processor = AutoProcessor.from_pretrained(repo, trust_remote_code=True)

with open(out_p, "a", encoding="utf-8") as fo:
    for i, r in enumerate(rows):
        t0 = time.time(); err = None
        try:
            res = generate_transcription(model, processor, build_transcription_messages(r["path"]),
                                         max_new_tokens=512, do_sample=False, device=device, dtype=dtype)
            text = res["text"]
        except Exception as e:
            text, err = "", f"{type(e).__name__}: {e}"
        fo.write(json.dumps(dict(uid=r["uid"], hyp=text, sec=time.time() - t0, err=err), ensure_ascii=False) + "\n"); fo.flush()
        if i % 25 == 0: print(i, round(time.time() - t0, 2), "s |", text[:80], err or "", flush=True)
