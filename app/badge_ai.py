"""Badge pictures drawn by ComfyUI on the family's own GPU (v0.34.0).

The parent presses "Generate picture" on /parent/badges. A BadgePictureJob is made
and `run_job` (a background task) sends a small SDXL workflow to ComfyUI
(setting "badge_ai_url", e.g. the SSH tunnel to the Windows PC), waits for the
pictures, shrinks them to 256 px PNGs into the badge image folder and lists them
on the job. The parent then picks one ("Use this"), or none.
Nothing runs unless the parent presses the button.
"""
from __future__ import annotations

import io
import json
import logging
import secrets
import time
from datetime import datetime, timezone

import httpx
from PIL import Image

from app import models, notify
from app.database import SessionLocal

log = logging.getLogger("summer.badge_ai")

SUGGESTIONS = 4
NEGATIVE = "text, letters, words, numbers, watermark, signature, blurry, photo, realistic, scary, dark, gore, frame cut off"
TIMEOUT_SECONDS = 600


def configured(db) -> bool:
    return bool(notify.get_setting(db, "badge_ai_url").strip())


def workflow(prompt: str, model: str, seed: int) -> dict:
    """ComfyUI API workflow: checkpoint -> prompts -> 4 pictures at 1024 px -> decode -> save."""
    return {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": model}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["1", 1]}},
        "3": {"class_type": "CLIPTextEncode", "inputs": {"text": NEGATIVE, "clip": ["1", 1]}},
        "4": {"class_type": "EmptyLatentImage", "inputs": {"width": 1024, "height": 1024, "batch_size": SUGGESTIONS}},
        "5": {"class_type": "KSampler", "inputs": {"model": ["1", 0], "positive": ["2", 0], "negative": ["3", 0],
                                                   "latent_image": ["4", 0], "seed": seed, "steps": 25, "cfg": 6.5,
                                                   "sampler_name": "euler_ancestral", "scheduler": "normal", "denoise": 1.0}},
        "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
        "7": {"class_type": "SaveImage", "inputs": {"images": ["6", 0], "filename_prefix": "choremeleon-badge"}},
    }


def prompt_for(spec: dict, style: str) -> str:
    subject = spec["name"] + (f": {spec['description']}" if spec.get("description") else "")
    return style.replace("{subject}", subject) if "{subject}" in style else f"{style}, {subject}"


def draw(url: str, prompt: str, model: str, timeout: float = TIMEOUT_SECONDS) -> list[bytes]:
    """Ask ComfyUI for the pictures; returns the PNG bytes ComfyUI made."""
    base = url.rstrip("/")
    with httpx.Client(timeout=30) as http:
        r = http.post(f"{base}/prompt", json={"prompt": workflow(prompt, model, secrets.randbelow(2**31)),
                                              "client_id": "choremeleon"})
        r.raise_for_status()
        pid = r.json()["prompt_id"]
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            hist = http.get(f"{base}/history/{pid}").json().get(pid)
            if hist and hist.get("status", {}).get("status_str") == "error":
                raise RuntimeError("ComfyUI reported an error: " + json.dumps(hist["status"].get("messages", []))[:180])
            if hist and hist.get("outputs"):
                images = [img for out in hist["outputs"].values() for img in out.get("images", [])]
                return [http.get(f"{base}/view", params={"filename": i["filename"], "subfolder": i.get("subfolder", ""),
                                                          "type": i.get("type", "output")}).content for i in images]
            time.sleep(2)
    raise TimeoutError("ComfyUI didn't finish in time (is the PC on and ComfyUI running?)")


def _store(png: bytes) -> str:
    from app.badge_admin import IMAGE_DIR  # local import: badge_admin imports this module

    img = Image.open(io.BytesIO(png)).convert("RGBA")
    img.thumbnail((256, 256))
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    name = secrets.token_hex(12) + ".png"
    (IMAGE_DIR / name).write_bytes(out.getvalue())
    return name


def run_job(job_id: int, draw_fn=None) -> None:
    """Background task: draw the suggestions for one job. `draw_fn` lets tests stand in for ComfyUI."""
    from app import badges  # local import: badges imports nothing from here, but keep startup light

    db = SessionLocal()
    try:
        job = db.get(models.BadgePictureJob, job_id)
        if job is None or job.status != "queued":
            return
        spec = badges.spec_for(db, job.badge_key)
        default = lambda key: notify.SETTINGS_BY_KEY[key].default  # noqa: E731 - an emptied field means "use the default"
        url = notify.get_setting(db, "badge_ai_url").strip()
        model = notify.get_setting(db, "badge_ai_model").strip() or default("badge_ai_model")
        style = notify.get_setting(db, "badge_ai_style").strip() or default("badge_ai_style")
        job.status = "running"
        db.commit()
        try:
            pngs = (draw_fn or draw)(url, prompt_for(spec, style), model)
            names = [_store(p) for p in pngs[:SUGGESTIONS]]
            if not names:
                raise RuntimeError("ComfyUI sent no pictures back.")
            job.files, job.status = json.dumps(names), "done"
        except Exception as exc:  # noqa: BLE001 - shown to the parent on the Badges page
            log.warning("badge picture job %s failed: %s", job_id, exc)
            job.status, job.error = "failed", str(exc)[:250]
        job.finished_at = datetime.now(timezone.utc)
        db.commit()
    finally:
        db.close()
