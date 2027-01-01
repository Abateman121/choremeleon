"""Parent badge builder (v0.33.0): /parent/badges.

* Built-in badges: change name, emoji, description, points, picture, or turn one off.
  The rules stay; changes apply from now on (badges already earned keep what they paid).
* Parent-made badges: handed out by a parent (once or again and again), a chore
  approved N times, a must-do ticked N times, or reach a number (badges.METRICS).
  Optionally for one kid only.
* Pictures: an uploaded image (PNG/JPG/WebP, up to 1 MB) shown instead of the emoji.
"""
from __future__ import annotations

import json
import re
import secrets
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import achievements, badge_ai, badges, models
from app.database import _DATA_DIR, get_db
from app.web import redirect, render

router = APIRouter()  # public: the pictures kids see
parent_router = APIRouter()

IMAGE_DIR = Path(_DATA_DIR) / "badge-images"
_IMAGE_TYPES = {b"\x89PNG": ".png", b"\xff\xd8\xff": ".jpg", b"RIFF": ".webp"}
_MAX_IMAGE = 1024 * 1024
_NAME = re.compile(r"^[a-z0-9]{8,40}\.(png|jpg|webp)$")
BACK = "/parent/badges"


@router.get("/badge-image/{name}")
def badge_image(name: str) -> Response:
    path = IMAGE_DIR / name
    if not _NAME.match(name) or not path.is_file():
        return Response(status_code=404)
    return FileResponse(path, headers={"Cache-Control": "public, max-age=604800"})


def _save_image(data: bytes) -> str | None:
    """Store an uploaded picture; its file name, or None if it isn't a PNG/JPG/WebP up to 1 MB."""
    if not data or len(data) > _MAX_IMAGE:
        return None
    ext = next((e for sig, e in _IMAGE_TYPES.items() if data.startswith(sig)), None)
    if ext == ".webp" and data[8:12] != b"WEBP":
        ext = None
    if ext is None:
        return None
    IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    name = secrets.token_hex(12) + ext
    (IMAGE_DIR / name).write_bytes(data)
    return name


def _clean(text: str, limit: int) -> str:
    return " ".join(text.split())[:limit]


def _points(raw: str) -> int | None:
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if 0 <= value <= 1000 else None


@parent_router.get("/parent/badges", response_class=HTMLResponse)
def parent_badges(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    settings = badges._settings(db)
    earned = dict(db.execute(select(models.KidBadge.badge_key, func.count(models.KidBadge.id))
                             .group_by(models.KidBadge.badge_key)).all())
    builtin = [{**badges.spec_for(db, b["key"], settings), "default": b, "earned_count": earned.get(b["key"], 0)}
               for b in achievements.BADGES]
    custom = [(b, earned.get(b.key, 0)) for b in db.execute(select(models.CustomBadge).order_by(models.CustomBadge.id)).scalars()]
    kids = db.execute(select(models.Kid).order_by(models.Kid.name)).scalars().all()
    chores = db.execute(select(models.Chore).where(models.Chore.is_system.is_(False)).order_by(models.Chore.name)).scalars().all()
    must_dos = sorted({n for (n,) in db.execute(select(models.RequiredChore.name))}, key=str.casefold)
    jobs = {j.badge_key: {"job": j, "files": json.loads(j.files or "[]")} for j in db.execute(
        select(models.BadgePictureJob).where(models.BadgePictureJob.status.in_(("queued", "running", "done", "failed")))
        .order_by(models.BadgePictureJob.id)).scalars()}
    return render(request, "parent_badges.html", builtin=builtin, custom=custom, kids=kids, chores=chores,
                  must_dos=must_dos, metrics=badges.METRICS, rules=_RULES, jobs=jobs, ai_ready=badge_ai.configured(db))


_RULES = {
    models.BADGE_RULE_PARENT: "Handed out by a parent",
    models.BADGE_RULE_CHORE: "A chore done N times",
    models.BADGE_RULE_MUST_DO: "A must-do done N times",
    models.BADGE_RULE_METRIC: "Reach a number",
}


def _apply_form(badge: models.CustomBadge, db: Session, name: str, emoji: str, description: str, points: str,
                rule: str, chore_id: int, must_do_name: str, metric: str, target: int, kid_id: int,
                repeatable: str) -> str | None:
    """Copy the form into `badge`. Returns an error message, or None."""
    name = _clean(name, 64)
    value = _points(points)
    if not name:
        return "Give the badge a name."
    if value is None:
        return "Points must be a whole number from 0 to 1000."
    if rule not in _RULES:
        return "Pick how the badge is earned."
    if rule == models.BADGE_RULE_CHORE and not db.get(models.Chore, chore_id):
        return "Pick the chore that earns this badge."
    if rule == models.BADGE_RULE_MUST_DO and not _clean(must_do_name, 128):
        return "Pick the must-do that earns this badge."
    if rule == models.BADGE_RULE_METRIC and metric not in badges.METRICS:
        return "Pick what the kid has to reach."
    if rule != models.BADGE_RULE_PARENT and not 1 <= target <= 100000:
        return "The number to reach must be from 1 to 100,000."
    if kid_id and not db.get(models.Kid, kid_id):
        return "Unknown kid."
    badge.name, badge.emoji, badge.description = name, (emoji.strip() or "🏅")[:8], _clean(description, 256)
    badge.points, badge.rule, badge.kid_id = value, rule, kid_id or None
    badge.chore_id = chore_id if rule == models.BADGE_RULE_CHORE else None
    badge.must_do_name = _clean(must_do_name, 128) if rule == models.BADGE_RULE_MUST_DO else None
    badge.metric = metric if rule == models.BADGE_RULE_METRIC else None
    badge.target = target if rule != models.BADGE_RULE_PARENT else 1
    badge.repeatable = rule == models.BADGE_RULE_PARENT and repeatable == "on"
    return None


@parent_router.post("/parent/badges/add")
def parent_badges_add(
    name: Annotated[str, Form()], emoji: Annotated[str, Form()] = "🏅", description: Annotated[str, Form()] = "",
    points: Annotated[str, Form()] = "5", rule: Annotated[str, Form()] = models.BADGE_RULE_PARENT,
    chore_id: Annotated[int, Form()] = 0, must_do_name: Annotated[str, Form()] = "", metric: Annotated[str, Form()] = "",
    target: Annotated[int, Form()] = 1, kid_id: Annotated[int, Form()] = 0, repeatable: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    badge = models.CustomBadge()
    error = _apply_form(badge, db, name, emoji, description, points, rule, chore_id, must_do_name, metric, target, kid_id, repeatable)
    if error:
        return redirect(BACK, error=error)
    db.add(badge)
    db.commit()
    new = [b for b in badges.sync_all(db) if b.badge_key == badge.key]
    extra = f" Already earned by {len(new)} kid{'s' if len(new) != 1 else ''}." if new else ""
    return redirect(BACK, msg=f"Added the badge '{badge.name}'.{extra}")


@parent_router.post("/parent/badges/{badge_id}/edit")
def parent_badges_edit(
    badge_id: int, name: Annotated[str, Form()], emoji: Annotated[str, Form()] = "🏅", description: Annotated[str, Form()] = "",
    points: Annotated[str, Form()] = "5", rule: Annotated[str, Form()] = models.BADGE_RULE_PARENT,
    chore_id: Annotated[int, Form()] = 0, must_do_name: Annotated[str, Form()] = "", metric: Annotated[str, Form()] = "",
    target: Annotated[int, Form()] = 1, kid_id: Annotated[int, Form()] = 0, repeatable: Annotated[str, Form()] = "",
    is_active: Annotated[str, Form()] = "", db: Session = Depends(get_db),
) -> RedirectResponse:
    badge = db.get(models.CustomBadge, badge_id)
    if badge is None:
        return redirect(BACK, error="Badge not found.")
    error = _apply_form(badge, db, name, emoji, description, points, rule, chore_id, must_do_name, metric, target, kid_id, repeatable)
    if error:
        db.rollback()
        return redirect(BACK, error=error)
    badge.is_active = is_active == "on"
    db.commit()
    badges.sync_all(db)
    return redirect(BACK, msg=f"Saved '{badge.name}'.")


@parent_router.post("/parent/badges/{badge_id}/delete")
def parent_badges_delete(badge_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    badge = db.get(models.CustomBadge, badge_id)
    if badge is None:
        return redirect(BACK, error="Badge not found.")
    if db.execute(select(models.KidBadge.id).where(models.KidBadge.badge_key == badge.key)).first():
        return redirect(BACK, error=f"'{badge.name}' was already earned, so it can only be turned off (kids keep it).")
    db.delete(badge)
    db.commit()
    return redirect(BACK, msg=f"Deleted '{badge.name}'.")


@parent_router.post("/parent/badges/{badge_id}/give")
def parent_badges_give(badge_id: int, kid_id: Annotated[int, Form()], db: Session = Depends(get_db)) -> RedirectResponse:
    badge, kid = db.get(models.CustomBadge, badge_id), db.get(models.Kid, kid_id)
    if badge is None or kid is None or badge.rule != models.BADGE_RULE_PARENT:
        return redirect(BACK, error="Pick a kid and a badge that's handed out by a parent.")
    if not badge.is_active:
        return redirect(BACK, error=f"'{badge.name}' is turned off.")
    if badge.kid_id and badge.kid_id != kid.id:
        return redirect(BACK, error=f"'{badge.name}' is only for {badge.kid.name}.")
    awarded = badges.give(db, badge, kid)
    db.commit()
    if awarded is None:
        return redirect(BACK, error=f"{kid.name} already has '{badge.name}' (it can only be earned once).")
    return redirect(BACK, msg=f"{badge.emoji} Gave '{badge.name}' to {kid.name} (+{awarded.points} points).")


@parent_router.post("/parent/badges/builtin/{key}")
def parent_badges_builtin(
    key: str, name: Annotated[str, Form()] = "", emoji: Annotated[str, Form()] = "", description: Annotated[str, Form()] = "",
    points: Annotated[str, Form()] = "", is_active: Annotated[str, Form()] = "", reset: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    default = achievements.BADGES_BY_KEY.get(key)
    if default is None:
        return redirect(BACK, error="Badge not found.")
    setting = db.get(models.BadgeSetting, key) or models.BadgeSetting(key=key)
    if reset:
        db.delete(setting) if setting in db else None
        db.commit()
        return redirect(BACK + "#builtin", msg=f"'{default['name']}' is back to how it came.")
    value = _points(points) if points.strip() else default["points"]
    if value is None:
        return redirect(BACK + "#builtin", error="Points must be a whole number from 0 to 1000.")
    keep = lambda new, old: None if new in ("", old) else new  # noqa: E731 - store only real changes
    setting.name = keep(_clean(name, 64), default["name"])
    setting.emoji = keep(emoji.strip()[:8], default["emoji"])
    setting.description = keep(_clean(description, 256), default["description"])
    setting.points = None if value == default["points"] else value
    setting.is_active = is_active == "on"
    db.add(setting)
    db.commit()
    return redirect(BACK + "#builtin", msg=f"Saved '{setting.name or default['name']}'.")


def _picture_target(db: Session, key: str):
    """The row that holds a badge's picture: its BadgeSetting (built-in) or CustomBadge; None if unknown."""
    cid = badges._custom_id(key)
    if cid is not None:
        return db.get(models.CustomBadge, cid)
    if key not in achievements.BADGES_BY_KEY:
        return None
    target = db.get(models.BadgeSetting, key)
    if target is None:
        target = models.BadgeSetting(key=key)
        db.add(target)
    return target


def _drop_files(names: list[str], keep: str | None = None) -> None:
    for n in names:
        if n != keep and _NAME.match(n):
            (IMAGE_DIR / n).unlink(missing_ok=True)


@parent_router.post("/parent/badges/generate")
def parent_badges_generate(key: Annotated[str, Form()], background: BackgroundTasks, db: Session = Depends(get_db)) -> RedirectResponse:
    """Ask ComfyUI (the family's own GPU) for picture suggestions for one badge."""
    if not badge_ai.configured(db):
        return redirect(BACK, error="Badge pictures aren't set up: the admin adds the ComfyUI address on /admin.")
    if badges.spec_for(db, key) is None:
        return redirect(BACK, error="Badge not found.")
    busy = db.execute(select(models.BadgePictureJob.id).where(
        models.BadgePictureJob.status.in_(("queued", "running")))).first()
    if busy:
        return redirect(BACK, error="Another badge picture is being drawn. Try again when it's done.")
    for old in db.execute(select(models.BadgePictureJob).where(
            models.BadgePictureJob.badge_key == key, models.BadgePictureJob.status.in_(("done", "failed")))).scalars():
        _drop_files(json.loads(old.files or "[]"))  # unpicked suggestions from an earlier try
        old.status = "used"
    job = models.BadgePictureJob(badge_key=key)
    db.add(job)
    db.commit()
    background.add_task(badge_ai.run_job, job.id)
    return redirect(BACK + f"#pic-{key}", msg=f"🎨 Drawing {badge_ai.SUGGESTIONS} suggestions on the PC. Takes about a minute; refresh this page to see them.")


@parent_router.post("/parent/badges/pick")
def parent_badges_pick(job_id: Annotated[int, Form()], choice: Annotated[str, Form()] = "", db: Session = Depends(get_db)) -> RedirectResponse:
    """Use one suggested picture (`choice` = its file name), or none (empty)."""
    job = db.get(models.BadgePictureJob, job_id)
    if job is None or job.status != "done":
        return redirect(BACK, error="Those suggestions are gone. Generate new ones.")
    files = json.loads(job.files or "[]")
    if choice and choice not in files:
        return redirect(BACK, error="Pick one of the suggestions.")
    if choice:
        target = _picture_target(db, job.badge_key)
        if target is None:
            return redirect(BACK, error="Badge not found.")
        target.image = choice
    _drop_files(files, keep=choice or None)
    job.status = "used"
    db.commit()
    return redirect(BACK + f"#pic-{job.badge_key}", msg="Picture saved." if choice else "Suggestions thrown away; the badge keeps its look.")


@parent_router.post("/parent/badges/picture")
async def parent_badges_picture(
    key: Annotated[str, Form()], picture: Annotated[UploadFile | None, File()] = None,
    remove: Annotated[str, Form()] = "", db: Session = Depends(get_db),
) -> RedirectResponse:
    """Upload (or remove) the picture of a built-in ("half_century") or parent-made ("c3") badge."""
    cid = badges._custom_id(key)
    target = db.get(models.CustomBadge, cid) if cid is not None else None
    if cid is None:
        if key not in achievements.BADGES_BY_KEY:
            return redirect(BACK, error="Badge not found.")
        target = db.get(models.BadgeSetting, key) or models.BadgeSetting(key=key)
        db.add(target)
    if target is None:
        return redirect(BACK, error="Badge not found.")
    if remove:
        target.image = None
        db.commit()
        return redirect(BACK, msg="Picture removed; the emoji shows again.")
    name = _save_image(await picture.read(_MAX_IMAGE + 1)) if picture else None
    if name is None:
        db.rollback()
        return redirect(BACK, error="The picture must be a PNG, JPG or WebP file of up to 1 MB.")
    target.image = name
    db.commit()
    return redirect(BACK, msg="Picture saved.")
