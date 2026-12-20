// Tiny Urdu ASR in the browser: log-mel front end (same as the PyTorch LogMel) + ONNX Conformer-CTC + greedy CTC decoding.
const $ = (id) => document.getElementById(id);
const SR = 16000, NFFT = 400, HOP = 160, NBIN = NFFT / 2 + 1, MAX_SEC = 60;
let session = null, meta = null, fb = null, COS = null, SIN = null, WIN = null;

function setStatus(t) { $("status").textContent = t; }

async function init() {
  try {
    ort.env.wasm.numThreads = 1;
    meta = await (await fetch("model/meta.json")).json();
    fb = meta.mel_fb.map((r) => Float32Array.from(r));
    WIN = new Float32Array(NFFT); COS = new Float32Array(NBIN * NFFT); SIN = new Float32Array(NBIN * NFFT);
    for (let n = 0; n < NFFT; n++) WIN[n] = 0.5 - 0.5 * Math.cos((2 * Math.PI * n) / NFFT);   // periodic Hann, like torch.hann_window
    for (let k = 0; k < NBIN; k++) for (let n = 0; n < NFFT; n++) {
      const a = (2 * Math.PI * k * n) / NFFT; COS[k * NFFT + n] = Math.cos(a); SIN[k * NFFT + n] = Math.sin(a);
    }
    setStatus("Loading model (18 MB)…");
    session = await ort.InferenceSession.create("model/student.onnx", { executionProviders: ["wasm"] });
    $("rec").disabled = false; $("rec").textContent = "● Record"; $("selftest").disabled = false;
    setStatus(`Model ready · ${(meta.params / 1e6).toFixed(2)}M parameters`);
  } catch (e) { setStatus("Failed to load model: " + e); console.error(e); }
}

// ---- features: torch.stft(center=True, reflect pad) -> power -> mel (librosa slaney) -> log -> per-utterance mean/std norm
function logMel(x) {
  const pad = NFFT / 2, L = x.length, P = new Float32Array(L + 2 * pad);
  for (let i = 0; i < P.length; i++) {
    let j = i - pad;
    if (j < 0) j = -j; else if (j >= L) j = 2 * (L - 1) - j;
    P[i] = x[Math.min(Math.max(j, 0), L - 1)];
  }
  const T = Math.floor(L / HOP) + 1, M = meta.n_mels, feats = new Float32Array(T * M);
  const seg = new Float32Array(NFFT), pow = new Float32Array(NBIN);
  for (let t = 0; t < T; t++) {
    const o = t * HOP;
    for (let n = 0; n < NFFT; n++) seg[n] = P[o + n] * WIN[n];
    for (let k = 0; k < NBIN; k++) {
      let re = 0, im = 0; const b = k * NFFT;
      for (let n = 0; n < NFFT; n++) { re += seg[n] * COS[b + n]; im -= seg[n] * SIN[b + n]; }
      pow[k] = re * re + im * im;
    }
    for (let m = 0; m < M; m++) {
      let s = 0; const row = fb[m];
      for (let k = 0; k < NBIN; k++) s += row[k] * pow[k];
      feats[t * M + m] = Math.log(s + 1e-6);
    }
  }
  for (let m = 0; m < M; m++) {
    let mean = 0; for (let t = 0; t < T; t++) mean += feats[t * M + m]; mean /= T;
    let v = 0; for (let t = 0; t < T; t++) { const d = feats[t * M + m] - mean; v += d * d; }
    const std = Math.sqrt(v / T) + 1e-5;
    for (let t = 0; t < T; t++) feats[t * M + m] = (feats[t * M + m] - mean) / std;
  }
  return { feats, T };
}

function greedy(lp, T4, V) {
  let prev = -1, out = "";
  for (let t = 0; t < T4; t++) {
    let best = 0, bv = -Infinity;
    for (let v = 0; v < V; v++) { const x = lp[t * V + v]; if (x > bv) { bv = x; best = v; } }
    if (best !== prev && best !== 0) out += meta.vocab[best];
    prev = best;
  }
  return out.replace(/\s+/g, " ").trim();
}

async function transcribe(audio) {
  const t0 = performance.now();
  const { feats, T } = logMel(audio);
  const t1 = performance.now();
  const res = await session.run({ feats: new ort.Tensor("float32", feats, [1, T, meta.n_mels]) });
  const lp = res.logprobs, [, T4, V] = lp.dims;
  const text = greedy(lp.data, T4, V);
  const t2 = performance.now(), dur = audio.length / SR;
  return { text, dur, feat_ms: t1 - t0, model_ms: t2 - t1, rtf: (t2 - t0) / 1000 / dur };
}

function readWav16k(ab) {          // 16 kHz mono PCM16 WAV: read samples exactly (no browser resampling)
  const dv = new DataView(ab);
  if (ab.byteLength < 44 || dv.getUint32(0, false) !== 0x52494646 || dv.getUint32(8, false) !== 0x57415645) return null;
  let p = 12, fmt = null;
  while (p + 8 <= ab.byteLength) {
    const id = dv.getUint32(p, false), size = dv.getUint32(p + 4, true);
    if (id === 0x666d7420) fmt = { ch: dv.getUint16(p + 10, true), sr: dv.getUint32(p + 12, true), bits: dv.getUint16(p + 22, true), tag: dv.getUint16(p + 8, true) };
    else if (id === 0x64617461) {
      if (!fmt || fmt.tag !== 1 || fmt.ch !== 1 || fmt.sr !== SR || fmt.bits !== 16) return null;
      const n = Math.min(size, ab.byteLength - p - 8) >> 1, out = new Float32Array(n);
      for (let i = 0; i < n; i++) out[i] = dv.getInt16(p + 8 + 2 * i, true) / 32768;
      return out;
    }
    p += 8 + size + (size & 1);
  }
  return null;
}

async function toMono16k(arrayBuffer) {
  const direct = readWav16k(arrayBuffer);
  if (direct) return direct.subarray(0, MAX_SEC * SR);
  const ctx = new (window.AudioContext || window.webkitAudioContext)();
  const buf = await ctx.decodeAudioData(arrayBuffer); ctx.close();
  const secs = Math.min(buf.duration, MAX_SEC);
  const off = new OfflineAudioContext(1, Math.max(1, Math.ceil(secs * SR)), SR);
  const src = off.createBufferSource(); src.buffer = buf; src.connect(off.destination); src.start(0, 0, secs);
  return (await off.startRendering()).getChannelData(0);
}

async function run(arrayBuffer, blobForPlayer) {
  try {
    setStatus("Transcribing…");
    if (blobForPlayer) { const p = $("player"); p.src = URL.createObjectURL(blobForPlayer); p.hidden = false; }
    const audio = await toMono16k(arrayBuffer);
    if (audio.length < SR * 0.3) { setStatus("Too short: record at least half a second."); return null; }
    const r = await transcribe(audio);
    $("out").classList.toggle("empty", !r.text);
    $("out").textContent = r.text || "(no speech recognized)";
    $("meta").textContent = `${r.dur.toFixed(1)} s audio · features ${r.feat_ms.toFixed(0)} ms · model ${r.model_ms.toFixed(0)} ms · ${(1 / r.rtf).toFixed(0)}× faster than real time`;
    setStatus("Done.");
    return r;
  } catch (e) { setStatus("Error: " + e); console.error(e); return null; }
}

// ---- recording
let recorder = null, chunks = [], tStart = 0, tick = null;
$("rec").onclick = async () => {
  if (recorder && recorder.state === "recording") { recorder.stop(); return; }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } });
    recorder = new MediaRecorder(stream); chunks = [];
    recorder.ondataavailable = (e) => e.data.size && chunks.push(e.data);
    recorder.onstop = async () => {
      stream.getTracks().forEach((t) => t.stop()); clearInterval(tick);
      $("rec").classList.remove("on"); $("rec").textContent = "● Record";
      const blob = new Blob(chunks, { type: recorder.mimeType });
      await run(await blob.arrayBuffer(), blob);
    };
    recorder.start(); tStart = Date.now();
    $("rec").classList.add("on"); $("rec").textContent = "■ Stop"; setStatus("Recording… speak Urdu");
    tick = setInterval(() => {
      const s = Math.floor((Date.now() - tStart) / 1000);
      $("timer").textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
      if (s >= MAX_SEC) recorder.stop();
    }, 250);
  } catch (e) { setStatus("Microphone not available: " + e.message); }
};

$("file").onchange = async (e) => {
  const f = e.target.files[0]; if (!f) return;
  await run(await f.arrayBuffer(), f); e.target.value = "";
};

// ---- self-test: bundled benchmark clip vs the PyTorch transcript
$("selftest").onclick = async () => {
  const [wav, ref] = await Promise.all([fetch("model/test.wav").then((r) => r.arrayBuffer()), fetch("model/test_ref.json").then((r) => r.json())]);
  const r = await run(wav, new Blob([wav], { type: "audio/wav" }));
  if (r) setStatus(r.text === ref.text ? "Self-test passed: identical to the PyTorch output." : "Self-test: differs from PyTorch → " + ref.text);
  window.__selftest = { ok: r && r.text === ref.text, got: r && r.text, want: ref.text };
};

init();
