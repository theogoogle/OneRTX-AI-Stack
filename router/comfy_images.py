"""
Image generation through ComfyUI (127.0.0.1:8188) for the router. Standard library only.

Model: Qwen-Image-2.1 (#1 open-weights text-to-image model on the Artificial Analysis v2.1 leaderboard, Nov 2026),
built as the official ComfyUI template "Qwen Image 2.1 Text to Image" (image_qwen_image_2_1_t2i.json), flattened.
Files: %USERPROFILE%\\AI\\models\\ (see extra_model_paths.yaml in %USERPROFILE%\\AI\\ComfyUI).

GPU sharing with LM Studio (12 GB card):
  - before an image: if free VRAM is below IMAGE_VRAM_MB, LM Studio's GPU models are unloaded (LFM3 runs on the CPU
    and stays). The router waits for chat answers in flight to finish first.
  - after an image: ComfyUI keeps its model until the next chat request, which first calls free() so LM Studio can load.
"""
import base64
import email.parser
import email.policy
import json
import mimetypes
import random
import re
import shutil
import struct
import subprocess
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

COMFY = "http://127.0.0.1:8188"
LMS = shutil.which("lms") or str(Path.home() / ".lmstudio" / "bin" / "lms.exe")
NO_WINDOW = 0x08000000   # CREATE_NO_WINDOW: no console flashes from the pythonw router

# Defaults chosen by the parameter tests on 2026-11-07 (benchmark\image-params\): see CHANGES.md
DEFAULTS = {
    "unet": "qwen_image_2.1_int8_convrot.safetensors",
    "text_encoder": "qwen3vl_8b_int8_convrot.safetensors",
    "vae": "qwen_image_2.1_vae_bf16.safetensors",
    "prompt_enhancer": "qwen3.5_9b_qwen_image_2.1_pe_t2i.int8_convrot.safetensors",
    "steps": 25,
    "cfg": 1.0,
    "sampler": "euler",
    "scheduler": "simple",
    "width": 1024,
    "height": 1024,
    "enhance": False,
    "negative": "",
}
IMAGE_VRAM_MB = 10500          # measured peak during generation; below this much free VRAM, LM Studio is unloaded
KEEP_IN_LMSTUDIO = {"lfm3-1.7b", "qwen3.5-4b"}   # CPU-only (router labeller, Flash): they use no VRAM, never unload
PE_SYSTEM_FILE = Path.home() / "AI" / "qwen_image_2.1_pe_system_prompt.txt"   # from the official template
# Native aspect ratios from the model card (2K); smaller sizes keep the same shapes, rounded to 32
SIZES_2K = {"1:1": (2048, 2048), "4:3": (2400, 1792), "3:4": (1792, 2400), "3:2": (2528, 1696),
            "2:3": (1696, 2528), "16:9": (2752, 1536), "9:16": (1536, 2752)}


def _post(path, body, timeout=30):
    req = urllib.request.Request(COMFY + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


def _get(path, timeout=30):
    with urllib.request.urlopen(COMFY + path, timeout=timeout) as r:
        return r.read()


def available():
    try:
        _get("/system_stats", timeout=3)
        return True
    except Exception:
        return False


def status():
    """(jobs running or queued, VRAM held by ComfyUI in MB). (0, 0) when ComfyUI is not reachable."""
    try:
        stats = json.loads(_get("/system_stats", timeout=1.0))
        q = json.loads(_get("/queue", timeout=1.0))
        dev = (stats.get("devices") or [{}])[0]
        held = (dev.get("torch_vram_total", 0) - dev.get("torch_vram_free", 0)) // 2**20 if dev else 0
        return len(q.get("queue_running", [])) + len(q.get("queue_pending", [])), max(0, held)
    except Exception:
        return 0, 0


def _sys_vram_free_mb():
    try:
        dev = (json.loads(_get("/system_stats", timeout=1.0)).get("devices") or [{}])[0]
        vf = dev.get("vram_free")
        return int(vf) // 2**20 if isinstance(vf, (int, float)) and vf >= 0 else -1
    except Exception:
        return -1


def free(wait_s=10.0, hold_mb=600):
    """Ask ComfyUI to drop its models from VRAM and poll /system_stats until memory drains (PyTorch & comfy-aimdo)."""
    before_free = _sys_vram_free_mb() if wait_s > 0 else -1
    try:
        _post("/free", {"unload_models": True, "free_memory": True}, timeout=30)
    except Exception:
        return False
    now = time.time()
    deadline = now + max(0.0, wait_s)
    aimdo_deadline = now + min(max(0.0, wait_s), 3.0)
    while time.time() < deadline:
        jobs, held = status()
        if jobs == 0 and held < hold_mb:
            if 0 <= before_free < 4000 and time.time() < aimdo_deadline:
                cur_free = _sys_vram_free_mb()
                if cur_free < 0 or cur_free >= max(6000, before_free + 1000):
                    break
            else:
                break
        time.sleep(0.25)
    return True


def vram_free_mb():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW).stdout
        return int(out.strip().splitlines()[0])
    except Exception:
        return -1


def unload_lmstudio_gpu_models(log=print):
    """Unload every LM Studio model except the CPU-only ones (KEEP_IN_LMSTUDIO). Returns the identifiers unloaded."""
    to_unload = None
    try:
        with urllib.request.urlopen("http://127.0.0.1:1234/api/v0/models", timeout=2) as r:
            payload = json.loads(r.read() or b"{}")
        data = payload.get("data")
        if isinstance(data, list):
            to_unload = [
                m.get("id") for m in data
                if isinstance(m, dict) and m.get("state") == "loaded"
                and m.get("id") and m.get("id") not in KEEP_IN_LMSTUDIO
            ]
    except Exception:
        to_unload = None

    if to_unload is None:
        try:
            ps = json.loads(subprocess.run([LMS, "ps", "--json"], capture_output=True, text=True, timeout=60,
                                           creationflags=NO_WINDOW).stdout or "[]")
        except Exception as e:
            log(f"images: could not list LM Studio models: {e}")
            return []
        to_unload = []
        for m in ps:
            ident = m.get("identifier") or m.get("modelKey")
            if ident and ident not in KEEP_IN_LMSTUDIO:
                to_unload.append(ident)

    if not to_unload:
        return []

    gone = []
    for ident in to_unload:
        try:
            subprocess.run([LMS, "unload", ident], capture_output=True, timeout=120, creationflags=NO_WINDOW)
            gone.append(ident)
        except Exception as e:
            log(f"images: could not unload {ident}: {e}")
    return gone


def size_for(size=None, aspect=None, megapixels=None):
    """'1024x1024' | aspect '16:9' with megapixels (default from DEFAULTS) -> (w, h), multiples of 32."""
    if size and "x" in str(size):
        w, h = (int(v) for v in str(size).lower().split("x"))
    else:
        base_w, base_h = SIZES_2K.get(aspect or "1:1", SIZES_2K["1:1"])
        mp = megapixels or (DEFAULTS["width"] * DEFAULTS["height"] / 1e6)
        scale = (mp * 1e6 / (base_w * base_h)) ** 0.5
        w, h = base_w * scale, base_h * scale
    return max(256, round(w / 32) * 32), max(256, round(h / 32) * 32)


def _base_workflow(unet, text_encoder, vae, seed, steps, cfg, sampler, scheduler, latent_ref, prefix):
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": unet or DEFAULTS["unet"], "weight_dtype": "default"}},
        "2": {"class_type": "QwenImage21Cache", "inputs": {"model": ["1", 0], "device": "auto", "dtype": "default"}},
        "3": {"class_type": "CLIPLoader",
              "inputs": {"clip_name": text_encoder or DEFAULTS["text_encoder"], "type": "qwen_image", "device": "default"}},
        "4": {"class_type": "VAELoader", "inputs": {"vae_name": vae or DEFAULTS["vae"]}},
        "7": {"class_type": "KSampler", "inputs": {
            "model": ["2", 0],
            "seed": int(seed),
            "steps": int(steps if steps is not None else DEFAULTS["steps"]),
            "cfg": float(cfg if cfg is not None else DEFAULTS["cfg"]),
            "sampler_name": sampler or DEFAULTS["sampler"],
            "scheduler": scheduler or DEFAULTS["scheduler"],
            "positive": ["5", 0],
            "negative": ["5", 1],
            "latent_image": latent_ref,
            "denoise": 1.0,
        }},
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["7", 0], "vae": ["4", 0]}},
        "9": {"class_type": "SaveImage", "inputs": {"images": ["8", 0], "filename_prefix": prefix}},
    }


def _run_workflow(wf, timeout=1800, label="image"):
    """Submit a ComfyUI workflow, poll /history until output images arrive, and download the first PNG."""
    t = time.time()
    pid = _post("/prompt", {"prompt": wf, "client_id": str(uuid.uuid4())})["prompt_id"]
    while True:
        hist = json.loads(_get(f"/history/{pid}"))
        if pid in hist:
            entry = hist[pid]
            st = entry.get("status") or {}
            if st.get("status_str") == "error":
                msgs = [
                    m for m in (st.get("messages") or [])
                    if isinstance(m, (list, tuple)) and m and m[0] == "execution_error"
                ]
                raise RuntimeError(f"ComfyUI {label} error: {json.dumps(msgs)[:600]}")
            imgs = [i for out in (entry.get("outputs") or {}).values() for i in (out.get("images") or [])]
            if imgs:
                im = imgs[0]
                q = (
                    f"/view?filename={urllib.parse.quote(str(im['filename']), safe='')}"
                    f"&subfolder={urllib.parse.quote(str(im.get('subfolder') or ''))}"
                    f"&type={urllib.parse.quote(str(im.get('type') or 'output'), safe='')}"
                )
                png = _get(q, timeout=60)
                return png, im, entry, round(time.time() - t, 1)
            if st.get("completed"):
                raise RuntimeError("ComfyUI finished with no output images")
        if time.time() - t > timeout:
            raise TimeoutError(f"{label} not finished after {timeout}s")
        time.sleep(1.0)


def build_workflow(prompt, width, height, seed, steps, cfg, sampler, scheduler, negative, enhance, unet,
                   text_encoder, vae, prompt_enhancer, prefix="router/qwen_image"):
    wf = _base_workflow(unet, text_encoder, vae, seed, steps, cfg, sampler, scheduler, ["6", 0], prefix)
    wf["5"] = {"class_type": "TextEncodeQwenImage21",
               "inputs": {"clip": ["3", 0], "prompt": prompt, "negative_prompt": negative, "resolution": 1024}}
    wf["6"] = {"class_type": "EmptyLatentImage", "inputs": {"width": width, "height": height, "batch_size": 1}}
    if enhance:   # the official prompt enhancer (Qwen3.5 9B), same settings as the template
        wf["10"] = {"class_type": "CLIPLoader", "inputs": {"clip_name": prompt_enhancer, "type": "stable_diffusion",
                                                           "device": "default"}}
        wf["11"] = {"class_type": "TextGenerate", "inputs": {
            "clip": ["10", 0], "prompt": prompt, "max_length": 4096, "sampling_mode": "on",
            "sampling_mode.temperature": 1.0, "sampling_mode.top_k": 20, "sampling_mode.top_p": 0.95,
            "sampling_mode.min_p": 0.0, "sampling_mode.repetition_penalty": 1.0, "sampling_mode.seed": seed % 2**63,
            "sampling_mode.presence_penalty": 1.5, "thinking": False, "use_default_template": True, "mtp": "auto",
            "system_prompt": PE_SYSTEM_FILE.read_text(encoding="utf-8")}}
        wf["5"]["inputs"]["prompt"] = ["11", 0]
    return wf


def generate(prompt, size=None, aspect=None, megapixels=None, seed=None, steps=None, cfg=None, sampler=None,
             scheduler=None, negative=None, enhance=None, unet=None, text_encoder=None, timeout=1800, prefix=None):
    """Runs one image. Returns (png_bytes, info dict)."""
    o = {k: v for k, v in dict(steps=steps, cfg=cfg, sampler=sampler, scheduler=scheduler, negative=negative,
                               enhance=enhance, unet=unet, text_encoder=text_encoder).items() if v is not None}
    p = {**DEFAULTS, **o}
    w, h = size_for(size, aspect, megapixels)
    seed = random.randint(0, 2**48) if seed is None else int(seed)
    wf = build_workflow(prompt, w, h, seed, p["steps"], p["cfg"], p["sampler"], p["scheduler"], p["negative"],
                        p["enhance"], p["unet"], p["text_encoder"], p["vae"], p["prompt_enhancer"],
                        prefix or "router/qwen_image")
    png, im, entry, seconds = _run_workflow(wf, timeout, "image")
    enhanced = None
    for out in (entry.get("outputs") or {}).values():
        if "text" in out:
            enhanced = out["text"]
    return png, {"seconds": seconds, "width": w, "height": h, "seed": seed,
                 "steps": p["steps"], "cfg": p["cfg"], "unet": p["unet"], "enhance": p["enhance"],
                 "file": im["filename"], "enhanced_prompt": enhanced}


def _ext_for_image(filename: str, mime_type: str) -> str:
    ext = Path(filename or "").suffix.lower()
    if ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"):
        return ext
    guessed = mimetypes.guess_extension((mime_type or "image/png").split(";")[0].strip().lower())
    return ".jpg" if guessed == ".jpe" else (guessed or ".png")


def upload_image(img_bytes: bytes, filename: str = "input.png", mime_type: str = "image/png") -> str:
    """Upload raw image bytes to ComfyUI's input folder via POST /upload/image and return ComfyUI image ref."""
    ext = _ext_for_image(filename, mime_type)
    unique_name = f"router_edit_{uuid.uuid4().hex[:12]}{ext}"
    ctype = (mime_type or mimetypes.guess_type(unique_name)[0] or "image/png").split(";")[0].strip()
    boundary = f"----RouterComfyBoundary{uuid.uuid4().hex}"
    parts = [
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="image"; filename="{unique_name}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n"
        ).encode("utf-8")
        + img_bytes
        + b"\r\n",
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n'
        ).encode("utf-8"),
        f"--{boundary}--\r\n".encode("utf-8"),
    ]
    body = b"".join(parts)
    req = urllib.request.Request(
        COMFY + "/upload/image",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}", "Content-Length": str(len(body))},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        res = json.loads(r.read())
    name = res["name"]
    sub = res.get("subfolder") or ""
    return f"{sub}/{name}" if sub else name


def build_edit_workflow(prompt, image_names, size=None, seed=0, steps=None, cfg=None, sampler=None, scheduler=None,
                        negative="", resolution=1024, unet=None, text_encoder=None, vae=None,
                        prefix="router/qwen_image_edit"):
    """Build ComfyUI Qwen-Image-2.1 Image Edit API graph using TextEncodeQwenImage21 + LoadImage."""
    explicit_size = bool(size and str(size).lower() != "auto")
    latent_ref = ["6", 0] if explicit_size else ["5", 2]
    wf = _base_workflow(unet, text_encoder, vae, seed, steps, cfg, sampler, scheduler, latent_ref, prefix)
    encode_inputs = {
        "clip": ["3", 0],
        "vae": ["4", 0],
        "prompt": prompt,
        "negative_prompt": negative or "",
        "resolution": int(resolution),
    }
    for idx, img_name in enumerate(image_names[:10], 1):
        nid = str(19 + idx)
        wf[nid] = {"class_type": "LoadImage", "inputs": {"image": img_name}}
        encode_inputs[f"images.image_{idx}"] = [nid, 0]
    wf["5"] = {"class_type": "TextEncodeQwenImage21", "inputs": encode_inputs}
    if explicit_size:
        w, h = size_for(size=size)
        wf["6"] = {"class_type": "EmptyLatentImage", "inputs": {"width": w, "height": h, "batch_size": 1}}
    return wf


def edit(prompt, images, size=None, seed=None, steps=None, cfg=None, sampler=None, scheduler=None,
         negative=None, resolution=1024, unet=None, text_encoder=None, timeout=1800, prefix=None):
    """Run one native Qwen-Image-2.1 edit from 1..10 source images. Returns (png_bytes, info dict)."""
    if not images:
        raise ValueError("at least one source image is required")
    o = {k: v for k, v in dict(
        steps=int(steps) if steps is not None else None,
        cfg=float(cfg) if cfg is not None else None,
        sampler=sampler, scheduler=scheduler, negative=negative,
        unet=unet, text_encoder=text_encoder,
    ).items() if v is not None}
    p = {**DEFAULTS, **o}
    seed = random.randint(0, 2**48) if seed is None else int(seed)

    uploaded = []
    for item in images[:10]:
        if isinstance(item, (bytes, bytearray)):
            uploaded.append(upload_image(bytes(item)))
        else:
            raw, fname, mtype = item
            uploaded.append(upload_image(bytes(raw), fname, mtype))

    wf = build_edit_workflow(
        prompt, uploaded, size=size, seed=seed, steps=p["steps"], cfg=p["cfg"], sampler=p["sampler"],
        scheduler=p["scheduler"], negative=p["negative"], resolution=int(resolution),
        unet=p["unet"], text_encoder=p["text_encoder"], vae=p["vae"], prefix=prefix or "router/qwen_image_edit",
    )
    png, im, _entry, seconds = _run_workflow(wf, timeout, "image edit")
    w, h = (struct.unpack(">II", png[16:24]) if len(png) >= 24 and png[:8] == b"\x89PNG\r\n\x1a\n"
            else (int(resolution), int(resolution)))
    return png, {
        "seconds": seconds,
        "width": w,
        "height": h,
        "seed": seed,
        "steps": p["steps"],
        "cfg": p["cfg"],
        "unet": p["unet"],
        "source_images": len(uploaded),
        "file": im["filename"],
    }


# ------------------------------------------------ image-intent & edit-request domain helpers
# Image "quality" (OpenAI parameter) -> sampling steps; anything else uses DEFAULTS
IMAGE_QUALITY_STEPS = {"low": 15, "high": 50, "hd": 50}
IMAGE_GEN_TOOLS = {"generate_image", "edit_image"}
IMAGE_MODE_HINT = "Image Generation mode is enabled for this message"
NON_IMAGE_ARTIFACT_TOOLS = frozenset({
    "generate_slides", "inspect_slides", "edit_presentation",
    "build_advanced_deck",
    "generate_family_table",
    "export_markdown_to_docx", "export_markdown_to_pdf",
    "run_deep_research",
    "create_infographic_or_mindmap",
    "get_market_quote", "compare_tickers",
})
IMAGE_EDIT_DIRECT_RE = re.compile(
    r"\b(edit|modify|retouch|inpaint|outpaint|recolor|restyle|modifie(r|z)?|retouche(r|z)?)\b"
    r"[^.?!\n]{0,60}?\b(images?|pictures?|photos?|photographs?|illustrations?|portraits?|drawings?|visuels?)\b",
    re.I,
)
IMAGE_EDIT_FOLLOWUP_RE = re.compile(
    r"\b(add|put|place|give|wear(ing)?|dress|remove|erase|delete|replace|swap|change|turn|transform|"
    r"convert|make|keep|recolor|restyle|relight|brighten|darken|zoom|extend|crop|"
    r"ajoute(r|z)?|mets|mettre|enl[èe]ve(r|z)?|supprime(r|z)?|remplace(r|z)?|change(r|z)?|"
    r"transforme(r|z)?|rends?|rendre|garde(r|z)?|habille(r|z)?)\b",
    re.I,
)
_OCR_EXTRACT_RE = re.compile(
    r"\b(?:markdown|json|csv|yaml|xml|tsv|table|tables|text|plaintext|summary|bullet|bullets|"
    r"list|transcript|transcribe|ocr|tableau|texte|résumé|liste)\b",
    re.I,
)
_IMAGE_CONVERT_VERBS_RE = re.compile(
    r"\b(?:convert|turn|make|transform|transforme(?:r|z)?|rends?|rendre)\b",
    re.I,
)
_IMAGE_EDIT_NOUN_RE = re.compile(
    r"\b(?:images?|photos?|photographs?|pictures?|portraits?|illustrations?|drawings?|paintings?|"
    r"backgrounds?|styles?|colou?rs?|sky|sunglasses|lighting|fond|ciel|couleurs?|visuels?)\b",
    re.I,
)
PURE_IMAGE_QUESTION_RE = re.compile(
    r"^\s*(what|why|who|where|when|which|how\s+(?:many|much|old|long|big|far|does|do|is|are)|is|are|does|do|"
    r"describe|explain|summarize|summarise|read|extract|transcribe|analyze|analyse|calculate|compute|count|"
    r"quel(le)?s?|pourquoi|combien|d[ée]cris|explique|lis|extrais|calcule|analyse)\b",
    re.I,
)
_FILE_TAG_RE = re.compile(r"<file\b[^>]*>", re.I)
_ATTACHED_FILES_RE = re.compile(r"<attached_files>.*?</attached_files>|<file\b[^>]*>", re.S | re.I)
_OWUI_FILE_URL_RE = re.compile(r"/api/v1/files/[0-9a-fA-F-]+/content")
_UUID_PAT = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_FILE_URL_UUID_RE = re.compile(rf"""\burl\s*=\s*(["'])({_UUID_PAT})\1""", re.I)
_FILE_ID_UUID_RE = re.compile(rf"""\bid\s*=\s*(["'])({_UUID_PAT})\1""", re.I)
_PPTX_REF_RE = re.compile(r"\.(?:pptx|potx)\b", re.I)
_REMINDER_BLOCKS_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S | re.I)
_DEFAULT_SCREEN_WORDS_RE = re.compile(
    r"\b(click|tap|button|where (is|do|can|should)|which (icon|menu|tab|field|button)|"
    r"coordinates?|on (my|the|this) screen|screenshot|ui element|menu item|checkbox|dropdown)\b",
    re.I,
)
IMAGE_GEN_REQUEST_RE = re.compile(
    r"(\b(generate|create|make|draw|paint|sketch|illustrate|render|produce|"
    r"g[ée]n[èe]re(r|z)?|cr[ée]{1,2}(e|r|z)?|fais(-moi)?|faites(-moi)?|dessine(r|z|-moi)?|"
    r"peins(-moi)?|peindre|illustre(r|z)?)\b"
    r"[^.?!\n]{0,80}?\b(images?|pictures?|photos?|photographs?|illustrations?|drawings?|paintings?|"
    r"portraits?|artworks?|wallpapers?|posters?|cartoons?|anime|avatars?|thumbnails?|renders?|"
    r"dessins?|peintures?|visuels?)\b"
    r"|^\s*(an?\s+|the\s+|une?\s+|la\s+|le\s+)?(image|picture|photo|photograph|illustration|drawing|painting|"
    r"portrait|wallpaper|dessin|peinture)\s+(of|showing|depicting|with|de|d['\u2019])\b"
    r"|^\s*(?:(?:please|can\s+you(?:\s+please)?|could\s+you(?:\s+please)?|would\s+you(?:\s+please)?|"
    r"s['\u2019]il\s+(?:te|vous)\s+pla[îi]t|peux[- ]tu|pourrais[- ]tu|pouvez[- ]vous|tu\s+peux)[\s,]+(?:me\s+)?)?"
    r"(?:draw|paint|sketch|dessine(?:r|z|-moi)?|peins(?:-moi)?|peindre|esquisse(?:r|z|-moi)?)\b"
    r"(?:\s+(?:me|us))?\s+"
    r"(?!(?:up|out|on|upon|from|in|into|back|down|near|away|off|over|to|how|why|what|when|where|whether|if|comment|pourquoi)\b)"
    r"(?!(?:(?:an?|the|my|your|our|some|any|deep|quick|brief|rough|broad|high[- ]level|un|une|des|les?|la|l['\u2019])\s+){0,3}"
    r"(?:conclusions?|comparisons?|distinctions?|parallels?|lines?|blanks?|attention|breath|inspiration|"
    r"lessons?|insights?|inferences?|plans?|outlines?|roadmaps?|architectures?|strateg(?:y|ies)|proposals?|"
    r"summaries?|summary|schemas?|models?|concepts?|ideas?|thoughts?|budget|timelines?|schedules?|agendas?|"
    r"flow ?charts?|mind ?maps?|infographics?|wireframes?|mockups?|uml|erds?|"
    r"lots?|straws?|cards?|blood|interest|curtains?|blinds?|"
    r"parall[èe]les?|comparaisons?|lignes?|limites?|strat[ée]gies?|infographies?|cartes?\s+mentales?|frises?\s+chronologiques?)\b)"
    r"\w+)",
    re.I,
)
IMAGE_GEN_CODE_EXCLUDE_RE = re.compile(
    r"(\b(html|css|svg|canvas|webgl2?|webgpu|three\.?js|glsl|shader|javascript|typescript|python|react|vue|"
    r"code|coding|script|function|component|app|application|website|web ?page|landing page|game|jeu|"
    r"chart|plot|graph|diagram|mermaid|matplotlib|d3\.?js|pillow|opencv|cli|ascii|screenshot|capture d['\u2019][ée]cran)\b"
    r"|`)",
    re.I,
)


def _user_text(content):
    if isinstance(content, str):
        parts = [content]
    else:
        parts = [b.get("text", "") for b in (content or []) if isinstance(b, dict) and b.get("type") == "text"]
    return _REMINDER_BLOCKS_RE.sub("", "\n".join(parts)).strip()


def _has_image(content):
    return isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") in ("image", "image_url") for b in content
    )


def is_image_gen_request(text, *, screen_words_re=None, max_chars=2400):
    if not text:
        return False
    snippet = text[:max_chars]
    if IMAGE_GEN_CODE_EXCLUDE_RE.search(snippet):
        return False
    if screen_words_re is not None and screen_words_re.search(snippet):
        return False
    return bool(IMAGE_GEN_REQUEST_RE.search(snippet))


def image_kwargs(body, *, quality_steps=None):
    size = body.get("size")
    size = None if not size or str(size).lower() == "auto" else str(size)
    quality = str(body.get("quality") or "").lower()
    qsteps = IMAGE_QUALITY_STEPS if quality_steps is None else quality_steps
    raw_steps = body.get("steps")
    steps = int(raw_steps) if raw_steps not in (None, "") else (qsteps.get(quality) if quality else None)
    raw_seed = body.get("seed")
    seed = int(raw_seed) if raw_seed not in (None, "") else None
    return dict(
        size=size, aspect=body.get("aspect_ratio"), megapixels=body.get("megapixels"), steps=steps, seed=seed,
        negative=body.get("negative_prompt"), enhance=body.get("enhance"), unet=body.get("unet"),
        text_encoder=body.get("text_encoder"), prefix=body.get("filename_prefix"),
    )


def parse_images_edit_request(content_type, raw_bytes):
    ctype = (content_type or "").strip()
    if ctype.lower().startswith("multipart/form-data"):
        hdr = f"Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", "replace")
        msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(hdr + raw_bytes)
        fields, images = {}, []
        for part in msg.walk():
            if part.is_multipart():
                continue
            name = part.get_param("name", header="content-disposition") or ""
            fname = part.get_filename()
            payload = part.get_payload(decode=True) or b""
            if fname or name in ("image", "image[]", "images"):
                if payload:
                    images.append((payload, fname or "input.png", part.get_content_type() or "image/png"))
            elif name:
                fields[name] = payload.decode("utf-8", "replace")
        return fields, images
    body = json.loads(raw_bytes or b"{}")
    images = []
    raw_imgs = body.get("images") if body.get("images") is not None else body.get("image")
    if isinstance(raw_imgs, str):
        raw_imgs = [raw_imgs]
    for idx, item in enumerate(raw_imgs or [], 1):
        if isinstance(item, str) and item.strip():
            s = item.strip()
            mime = "image/png"
            if s.startswith("data:") and "," in s:
                head, s = s.split(",", 1)
                mime = head[5:].split(";")[0].strip() or "image/png"
            images.append((base64.b64decode(s), f"input_{idx}.png", mime))
    return body, images


def chat_image_file_urls(messages, *, exclude_tool_names=None, user_text_fn=None):
    """Collect deduplicated Open WebUI /api/v1/files/<id>/content image URLs in chronological order."""
    seen, urls = set(), []
    u_text = user_text_fn or _user_text
    excluded = NON_IMAGE_ARTIFACT_TOOLS if exclude_tool_names is None else exclude_tool_names

    def _add(url):
        if url and url not in seen:
            seen.add(url)
            urls.append(url)

    slide_call_ids = set()
    for m in messages or []:
        if m.get("role") == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = (tc.get("function") or {}).get("name") or tc.get("name") or ""
                if fn in excluded and tc.get("id"):
                    slide_call_ids.add(tc["id"])

    for m in messages or []:
        role = m.get("role")
        if role not in ("user", "tool"):
            continue
        if role == "tool" and m.get("tool_call_id") in slide_call_ids:
            continue
        raw = m.get("content")
        txt = u_text(raw) if isinstance(raw, (str, list)) else json.dumps(raw or "", ensure_ascii=False)
        if not txt:
            continue
        if role == "tool":
            if _PPTX_REF_RE.search(txt):
                continue
            for u in _OWUI_FILE_URL_RE.findall(txt):
                _add(u)
            continue
        consumed = set()
        for tag in _FILE_TAG_RE.findall(txt):
            is_img = bool(
                re.search(r'type="image"', tag, re.I)
                or re.search(r'content_type="image/', tag, re.I)
                or re.search(r'name="[^"]*\.(?:png|jpe?g|webp|gif|bmp)"', tag, re.I)
            )
            has_ctype = bool(re.search(r'content_type="[^"]+"', tag, re.I))
            m_u = _OWUI_FILE_URL_RE.search(tag)
            if m_u:
                u = m_u.group(0)
                consumed.add(u)
                if is_img or not has_ctype:
                    _add(u)
            elif is_img:
                m_uuid = _FILE_URL_UUID_RE.search(tag) or _FILE_ID_UUID_RE.search(tag)
                if m_uuid:
                    _add(m_uuid.group(2))
        for u in _OWUI_FILE_URL_RE.findall(txt):
            if u not in consumed:
                _add(u)
    return urls


def has_prior_or_attached_image(messages, *, exclude_tool_names=None, user_text_fn=None, has_image_fn=None):
    if chat_image_file_urls(messages, exclude_tool_names=exclude_tool_names, user_text_fn=user_text_fn):
        return True
    has_img = has_image_fn or _has_image
    for m in messages or []:
        if has_img(m.get("content")):
            return True
        if m.get("role") == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = (tc.get("function") or {}).get("name") or tc.get("name") or ""
                if fn in IMAGE_GEN_TOOLS:
                    return True
    return False


def has_image_gen_intent(
    body,
    *,
    screen_words_re=None,
    max_chars=2400,
    user_text_fn=None,
    has_image_fn=None,
    exclude_tool_names=None,
):
    """True when the user explicitly asked to generate/edit an image (EN/FR), toggled Open WebUI's Image switch,
    issued an edit follow-up on a prior/attached image, or is continuing right after generate_image/edit_image ran."""
    u_text = user_text_fn or _user_text
    screen_re = _DEFAULT_SCREEN_WORDS_RE if screen_words_re is None else screen_words_re
    msgs = body.get("messages") or []
    for m in msgs:
        if m.get("role") in ("system", "developer") and IMAGE_MODE_HINT in u_text(m.get("content")):
            return True
    last_u_idx = next((i for i in range(len(msgs) - 1, -1, -1) if msgs[i].get("role") == "user"), None)
    if last_u_idx is None:
        return False
    for m in msgs[last_u_idx + 1:]:
        if m.get("role") == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = (tc.get("function") or {}).get("name") or tc.get("name") or ""
                if fn in IMAGE_GEN_TOOLS:
                    return True
    txt = _ATTACHED_FILES_RE.sub("", u_text(msgs[last_u_idx].get("content"))).strip()
    if is_image_gen_request(txt, max_chars=max_chars):
        return True
    snippet = txt[:max_chars]
    if not snippet or IMAGE_GEN_CODE_EXCLUDE_RE.search(snippet) or (screen_re and screen_re.search(snippet)):
        return False
    if IMAGE_EDIT_DIRECT_RE.search(snippet):
        return True
    if (
        has_prior_or_attached_image(
            msgs,
            exclude_tool_names=exclude_tool_names,
            user_text_fn=u_text,
            has_image_fn=has_image_fn,
        )
        and not PURE_IMAGE_QUESTION_RE.search(snippet)
        and IMAGE_EDIT_FOLLOWUP_RE.search(snippet)
    ):
        if (
            _IMAGE_CONVERT_VERBS_RE.search(snippet)
            and _OCR_EXTRACT_RE.search(snippet)
            and not _IMAGE_EDIT_NOUN_RE.search(snippet)
        ):
            return False
        return True
    return False
