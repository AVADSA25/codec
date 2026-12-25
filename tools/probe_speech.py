import os, subprocess, sys, time
sys.path[:0] = [".", "scripts"]
import requests
import codec_win_speech as s
print("cpus", os.cpu_count(), s.machine(), "problem:", repr(s.problem()))
import win_tts_server as t
import codec_win_supervisor as sup, ctypes
K = "https://huggingface.co/onnx-community/Kokoro-82M-v1.0-ONNX/resolve/1939ad2a8e416c0acfeecc08a694d14ef25f2231/onnx/"
W = "https://huggingface.co/ggerganov/whisper.cpp/resolve/5359861c739e955e79d9a303bcbc70fb988958b1/"
def dl(u, p):
    with requests.get(u, stream=True, timeout=60) as r, open(p, "wb") as f:
        r.raise_for_status()
        for c in r.iter_content(1 << 20): f.write(c)
    return p
SHORT = "Good morning. The meeting starts at nine."
LONG = ("Good morning. You have three meetings today, and the first one starts at nine thirty. The weather is dry until "
        "the afternoon, so take the bicycle. Doctor Xiaomeng Farinelli wrote back about the budget of 4,250 euros.")
clips = {}
if len(sys.argv) < 2:
    for name in ("model_q8f16", "model_fp16", "model", "model_quantized"):
        print("exit", name, subprocess.run([sys.executable, "-X", "faulthandler", __file__, name]).returncode, flush=True)
for name in sys.argv[1:] or ("model_quantized",):
    s.KOKORO_MODEL = os.path.join(s.FOLDER, "kokoro.onnx") if name == "model_quantized" else dl(K + name + ".onnx", name + ".onnx")
    try:
        a = time.monotonic(); k = t.Kokoro(); load = time.monotonic() - a
        k.speak("Ready.", "am_adam", 1.1)
        for label, text in (("short", SHORT), ("long", LONG)):
            a = time.monotonic(); w = k.speak(text, "am_adam", 1.1); took = time.monotonic() - a
            dur = (len(w) - 44) / 48000
            clips[name, label] = w
            print(f"TTS {name:16} load {load:5.1f}s {label:5} {took:5.2f}s for {dur:5.2f}s of sound, factor {took/dur:.2f}", flush=True)
    except Exception as e:
        print("TTS", name, "FAILED", type(e).__name__, str(e)[:200])
if len(sys.argv) > 1: sys.exit(0)
print("sounds", k.read["a"]("Xiaomeng Farinelli wrote 4,250 euros to CODEC.")[0])
long, short = clips.get(("model", "long")) or clips["model_quantized", "long"], clips.get(("model", "short")) or clips["model_quantized", "short"]
cores = os.cpu_count()
for m in ("ggml-base-q5_1", "ggml-base.en-q5_1", "ggml-small-q5_1", "ggml-small.en-q5_1", "ggml-large-v3-turbo-q5_0"):
    path = os.path.join(s.FOLDER, "whisper-small.bin") if m == "ggml-small-q5_1" else dl(W + m + ".bin", m + ".bin")
    p = subprocess.Popen([s.whisper_server(), "-m", path, "--host", "127.0.0.1", "--port", "18084", "-t", str(cores), "-l", "auto"], stdout=open("w.log", "wb"), stderr=subprocess.STDOUT)
    a = time.monotonic()
    while time.monotonic() - a < 90:
        try:
            if requests.get("http://127.0.0.1:18084/health", timeout=2).status_code == 200: break
        except requests.RequestException: pass
        if p.poll() is not None: break
        time.sleep(.3)
    print(f"STT {m} loaded in {time.monotonic()-a:.1f}s", "exit", p.poll())
    for lang in ("en", "auto"):
        for label, clip in (("short", short), ("long", long)):
            for ctx in (None, 768):
                d = {"language": lang, "response_format": "json"} | ({"audio_ctx": ctx} if ctx else {})
                a = time.monotonic()
                try: r = requests.post("http://127.0.0.1:18084/inference", files={"file": ("a.wav", clip)}, data=d, timeout=200); x = r.text
                except requests.RequestException as e: x = type(e).__name__
                print(f"STT {m:26} {lang:4} {label:5} ctx {ctx} {time.monotonic()-a:6.2f}s {' '.join(x.split())[:260]}", flush=True)
    p.kill(); p.wait()
print(open("w.log", errors="replace").read()[:1500])
