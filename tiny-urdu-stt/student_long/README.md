# Tiny Urdu ASR student (4.48M parameters)

Conformer-CTC, character outputs, distilled from `Loudness-ai/urdu-sukhan-asr-v1`, checked against `kingabzpro/whisper-large-v3-urdu`, trained only on teacher labels.
Training audio after filtering: 109.1 h (46273 clips) from the UrduSpeech corpus.

## Results on 300 hand-corrected UrduSpeech benchmark (Std) clips

```
                        params  CER-nospace   CER   WER
model                                                  
teacher     809M (Urdu Sukhan)         13.0  12.6  23.4
checker  1.55B (large-v3-urdu)         10.2   9.6  18.6
student                  4.48M         15.2  14.0  30.5
```

## Files
- `student_fp32.pt`: weights. `student_int8.pt`: dynamic int8 weights. `student_config.json`: vocab and architecture.
- `tiny_urdu_asr.py`: standalone inference. `python tiny_urdu_asr.py . audio.wav`
- `eval_predictions.csv`: ground truth, teacher, checker and student on every eval clip.
- `history.csv`: training curve. `pseudo_labels.csv`: the filtered training labels. `labels_all.jsonl.gz`: every label from every model.
