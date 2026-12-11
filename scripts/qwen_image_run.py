#!/usr/bin/env python3
"""One Create-image job with Qwen-Image 2.1, run by codec_image in its own process.

It runs under the image model's Python (config `image.python`, a venv with
diffusers + torch MPS), never under the dashboard's. The process loads the model,
writes the images and exits, which frees the memory.
docs/CHAT-CREATE-IMAGE-DESIGN.md

Two stages (default, docs/IMAGE-JOB-MEMORY-DESIGN.md part 1): the text encoder is
loaded alone (16.4 GB), encodes the prompt and the references once for every
image of the job, and is deleted; only then are the transformer and the VAE
loaded, which run the steps from the saved embeddings. The peak drops from about
35 GB to about 19 GB with the same weights and the same images. `"staged": false`
in the spec runs the old one-shot load (all three at once).

Input: one JSON object on stdin
    {"model_path": "...", "out_dir": "...", "prompt": "...", "refs": ["a.png"],
     "size": 512, "steps": 20, "count": 1, "seed": 7, "rgba": false, "staged": true}
Output: one JSON object per line on stdout
    {"stage": "loading"} / {"stage": "loaded", "seconds": 58.1}
    {"stage": "memory", "part": 1, "gb": 18.4}      (staged: one per stage)
    {"stage": "generating", "image": 1, "of": 1, "step": 5, "steps": 20}
    {"stage": "image", "file": "01.png", "seconds": 46.0, "width": 512, "height": 512}
    {"stage": "done"}
Anything else (warnings, tracebacks) goes to stderr.
"""
import gc
import json
import os
import sys
import threading
import time


def emit(**fields):
    print(json.dumps(fields), flush=True)


def _exit_when_orphaned():
    """If the dashboard dies mid-job, stop instead of holding 35 GB for nobody."""
    parent = os.getppid()
    while True:
        time.sleep(2)
        if os.getppid() != parent:
            os._exit(3)


def main():
    job = json.loads(sys.stdin.read())
    threading.Thread(target=_exit_when_orphaned, daemon=True).start()
    out_dir = job["out_dir"]
    size, steps = int(job.get("size", 512)), int(job.get("steps", 20))
    count, seed = int(job.get("count", 1)), int(job.get("seed", 7))
    prompt = job["prompt"]
    if job.get("rgba"):
        # Qwen-Image 2.1's own transparent mode is asked for in the prompt.
        prompt = (f"This is an RGBA image with transparency. {prompt} "
                  "The image has alpha channel and the background is transparent.")

    emit(stage="loading")
    t0 = time.time()
    import torch
    from diffusers import QwenImage21Pipeline
    from PIL import Image

    refs = [Image.open(p).convert("RGB") for p in job.get("refs") or []]
    if job.get("staged", True):
        _staged(job, torch, QwenImage21Pipeline, prompt, refs, size, steps, count, seed, t0)
        return
    pipe = QwenImage21Pipeline.from_pretrained(job["model_path"], dtype=torch.bfloat16).to("mps")
    emit(stage="loaded", seconds=round(time.time() - t0, 1))

    for k in range(count):
        def on_step(_pipe, step, _t, kwargs, _k=k):
            emit(stage="generating", image=_k + 1, of=count, step=step + 1, steps=steps)
            return kwargs

        args = dict(prompt=prompt, num_inference_steps=steps, output_resolution=size,
                    generator=torch.Generator("cpu").manual_seed(seed + k),
                    callback_on_step_end=on_step)
        if refs:
            # Width and height follow the first reference's aspect ratio.
            args["image"] = refs
        else:
            args["width"] = args["height"] = size
        t1 = time.time()
        img = pipe(**args).images[0]
        name = f"{k + 1:02d}.png"
        img.save(os.path.join(out_dir, name))
        emit(stage="image", file=name, seconds=round(time.time() - t1, 1),
             width=img.width, height=img.height)
    emit(stage="done")


def _gb(torch):
    try:
        return torch.mps.driver_allocated_memory() / 1e9
    except Exception:
        return 0.0


def _condition_images(pipe, refs, size):
    """The pipeline's own step 1 for condition images (QwenImage21Pipeline.__call__):
    RGBA, then one resize to the output area at the reference's aspect ratio. The text
    encoder must see exactly what __call__ would have handed it."""
    from diffusers.pipelines.qwenimage21.pipeline_qwenimage21 import calculate_dimensions
    out = []
    for img in refs:
        if hasattr(img, "mode") and img.mode != "RGBA":
            img = img.convert("RGBA")
        w, h = img.size
        iw, ih, _ = calculate_dimensions(size * size, w / h)
        out.append(pipe.image_processor.resize(img, width=iw, height=ih))
    return out


def _staged(job, torch, Pipeline, prompt, refs, size, steps, count, seed, t0):
    """Stage 1: text encoder alone, encode once, free it. Stage 2: transformer + VAE."""
    device = torch.device("mps")

    # Stage 1. The prompt is the same for every image of the job (only the seed
    # changes), so one encoding serves them all.
    enc = Pipeline.from_pretrained(job["model_path"], transformer=None, vae=None,
                                   dtype=torch.bfloat16).to("mps")
    images = _condition_images(enc, refs, size) if refs else None
    with torch.no_grad():
        saved = enc.encode_prompt(prompt=prompt, image=images, device=device,
                                  num_images_per_prompt=1)
    emit(stage="memory", part=1, gb=round(_gb(torch), 1))
    del enc, images
    gc.collect()
    torch.mps.empty_cache()

    # Stage 2. __call__ in diffusers 0.41.0.dev0 does not pass `image_pad_mask` on, so
    # handing it prompt_embeds with references raises; its encode_prompt is replaced by
    # one that returns the saved tuple instead. The references still go in as `image`:
    # __call__ needs them for the output size and the VAE latents (the same resize).
    pipe = Pipeline.from_pretrained(job["model_path"], text_encoder=None,
                                    dtype=torch.bfloat16).to("mps")
    pipe.encode_prompt = lambda *a, **kw: saved
    if size >= 1024 and hasattr(pipe.vae, "enable_tiling"):
        pipe.vae.enable_tiling()
    emit(stage="loaded", seconds=round(time.time() - t0, 1))
    peak = [_gb(torch)]

    out_dir = job["out_dir"]
    for k in range(count):
        def on_step(_pipe, step, _t, kwargs, _k=k):
            peak[0] = max(peak[0], _gb(torch))
            emit(stage="generating", image=_k + 1, of=count, step=step + 1, steps=steps)
            return kwargs

        args = dict(prompt=prompt, num_inference_steps=steps, output_resolution=size,
                    generator=torch.Generator("cpu").manual_seed(seed + k),
                    callback_on_step_end=on_step)
        if refs:
            args["image"] = refs
        else:
            args["width"] = args["height"] = size
        t1 = time.time()
        img = pipe(**args).images[0]
        peak[0] = max(peak[0], _gb(torch))      # after the VAE decode
        name = f"{k + 1:02d}.png"
        img.save(os.path.join(out_dir, name))
        emit(stage="image", file=name, seconds=round(time.time() - t1, 1),
             width=img.width, height=img.height)
    emit(stage="memory", part=2, gb=round(peak[0], 1))
    emit(stage="done")


if __name__ == "__main__":
    main()
