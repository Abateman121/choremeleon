"""Award badges and their reward points (v0.11.0).

The rules live in achievements.py (pure functions); this module stores what
has been earned (models.KidBadge) and pays each reward as an approved
completion of the hidden system chore "Badge reward", so balances and
leaderboards need no changes. `sync_all` is idempotent: it runs from the
background scheduler every minute and after the actions that can earn a
badge, and only ever adds what's missing.

Fresh start: only activity since the global setting "badges_since" counts.
It is set the first time this version starts (the user chose to wipe the
old badges and let kids earn them again, with rewards).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app import achievements, models, notify

log = logging.getLogger("summer.badges")

DEDUCT_SINCE_KEY = "badges_deduct_since"
SINCE_KEY = "badges_since"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _since(db: Session, key: str) -> datetime:
    """A stored start time; set to now on first use (caller commits)."""
    raw = notify.get_setting(db, key)
    if raw:
        return datetime.fromisoformat(raw)
    now = _utcnow()
    notify.set_setting(db, key, now.isoformat())
    db.flush()  # so the next lookup in this session finds it
    return now


def badges_since(db: Session) -> datetime:
    """When badge counting started."""
    return _since(db, SINCE_KEY)


def reward_chore(db: Session) -> models.Chore:
    chore = db.execute(
        select(models.Chore).where(
            models.Chore.is_system.is_(True), models.Chore.name == achievements.BADGE_REWARD_CHORE
        )
    ).scalars().first()
    if chore is None:
        chore = models.Chore(
            name=achievements.BADGE_REWARD_CHORE, description="Reward points for earning badges (added by the app).",
            points=0, is_active=False, is_system=True,
        )
        db.add(chore)
        db.flush()
    return chore


# ---------------------------------------------------------------------------
# Badge builder (v0.33.0): parent changes to built-in badges + parent-made badges
# ---------------------------------------------------------------------------

# "Reach a number" badges: key -> (label, unit). Counted since badges started, like the built-ins.
METRICS = {
    "points": ("Lifetime points", "points"),
    "chores": ("Chores done", "chores"),
    "books": ("Books passed (reading quizzes)", "books"),
    "ar_points": ("AR points", "AR points"),
    "perfect_days": ("Days with all must-dos done", "days"),
    "streak": ("Chore streak (days in a row)", "days in a row"),
}


def _settings(db: Session) -> dict[str, models.BadgeSetting]:
    return {s.key: s for s in db.execute(select(models.BadgeSetting)).scalars()}


def _custom_id(key: str) -> int | None:
    return int(key[1:]) if key[:1] == "c" and key[1:].isdigit() else None


def custom_spec(b: models.CustomBadge) -> dict:
    return {"key": b.key, "name": b.name, "emoji": b.emoji, "description": b.description, "points": b.points,
            "image": b.image, "custom": True, "repeat": b.rule == models.BADGE_RULE_PARENT and b.repeatable,
            "weekly": False, "active": b.is_active, "kid_id": b.kid_id}


def spec_for(db: Session, key: str, settings: dict | None = None) -> dict | None:
    """A badge as it's shown and paid now: built-in with the parent's changes, or a parent-made one."""
    cid = _custom_id(key)
    if cid is not None:
        b = db.get(models.CustomBadge, cid)
        return custom_spec(b) if b else None
    base = achievements.BADGES_BY_KEY.get(key)
    if base is None:
        return None
    s = (settings if settings is not None else _settings(db)).get(key)
    spec = {**base, "image": None, "custom": False, "active": True, "kid_id": None}
    if s:
        for f in ("name", "emoji", "description", "points", "image"):
            if getattr(s, f) not in (None, ""):
                spec[f] = getattr(s, f)
        spec["active"] = s.is_active
    return spec


def custom_progress(db: Session, kid: models.Kid, since: datetime, completions, quizzes) -> dict[int, tuple[int, int]]:
    """{custom badge id: (have, need)} for this kid's automatic parent-made badges."""
    badges = db.execute(select(models.CustomBadge).where(
        models.CustomBadge.is_active.is_(True), models.CustomBadge.rule != models.BADGE_RULE_PARENT)).scalars().all()
    badges = [b for b in badges if b.kid_id in (None, kid.id)]
    if not badges:
        return {}
    ok = [c for c in completions if c.status == models.STATUS_APPROVED and achievements._utc(c.completed_at) >= since]
    real = [c for c in ok if achievements._kind(c) == "chore" and (c.points_earned or 0) > 0]
    passed: dict[int, float] = {}
    for q in quizzes:
        if q.passed and achievements._utc(q.finished_at) >= since:
            passed[q.book_id] = q.ar_points or 0.0
    metrics = {
        "points": sum(achievements.counted_points(c) for c in ok if achievements._kind(c) != "reward")
        + sum(d.points for d in _badge_deductions(db, kid.id)),
        "chores": len(real),
        "books": len(passed),
        "ar_points": int(sum(passed.values())),
        "perfect_days": sum(1 for c in ok if c.chore and c.chore.name == achievements.MUSTDO_DAY_CHORE),
        "streak": achievements.streak_from_days({achievements.to_local_date(c.completed_at) for c in real}),
    }
    out = {}
    for b in badges:
        if b.rule == models.BADGE_RULE_CHORE:
            have = sum(1 for c in ok if c.chore_id == b.chore_id)
        elif b.rule == models.BADGE_RULE_MUST_DO:
            name = (b.must_do_name or "").casefold()
            have = db.execute(select(func.count(models.RequiredCheck.id)).join(
                models.RequiredChore, models.RequiredChore.id == models.RequiredCheck.required_chore_id).where(
                models.RequiredChore.kid_id == kid.id, func.lower(models.RequiredChore.name) == name,
                models.RequiredCheck.day >= achievements.to_local_date(since))).scalar_one()
        else:
            have = metrics.get(b.metric or "", 0)
        out[b.id] = (max(0, have), max(1, b.target))
    return out


def give(db: Session, badge: models.CustomBadge, kid: models.Kid) -> models.KidBadge | None:
    """A parent hands out a parent-awarded badge. None if it's one-time and the kid has it. Caller commits."""
    have = db.execute(select(models.KidBadge).where(
        models.KidBadge.kid_id == kid.id, models.KidBadge.badge_key == badge.key)).scalars().all()
    if have and not badge.repeatable:
        return None
    period = f"p{len(have) + 1}" if badge.repeatable else ""
    return _award(db, kid.id, badge.key, period, _utcnow())


def _award(db: Session, kid_id: int, key: str, period: str, when: datetime) -> models.KidBadge:
    spec = spec_for(db, key)
    badge = models.KidBadge(kid_id=kid_id, badge_key=key, period=period, earned_at=when, points=spec["points"])
    db.add(badge)
    if spec["points"]:
        db.add(models.ChoreCompletion(
            kid_id=kid_id, chore_id=reward_chore(db).id, points_earned=spec["points"], base_points=0,
            completed_at=when, note=f"{spec['emoji']} Badge: {spec['name']}"[:256],
            status=models.STATUS_APPROVED,
        ))
    db.flush()
    log.info("kid %s earned badge %s %s (+%s)", kid_id, key, period, spec["points"])
    return badge


def _deductions(db: Session, kid_id: int) -> list[models.Deduction]:
    return list(db.execute(select(models.Deduction).where(models.Deduction.kid_id == kid_id)).scalars())


def _badge_deductions(db: Session, kid_id: int) -> list[models.Deduction]:
    """Deductions that lower the points badges: from v0.22.0 on, not older ones."""
    since = _since(db, DEDUCT_SINCE_KEY)
    return [d for d in _deductions(db, kid_id) if achievements._utc(d.created_at) >= since]


def _history(db: Session, kid_id: int):
    completions = db.execute(
        select(models.ChoreCompletion).options(selectinload(models.ChoreCompletion.chore))
        .where(models.ChoreCompletion.kid_id == kid_id)
    ).scalars().all()
    redemptions = db.execute(
        select(models.RewardRedemption).where(models.RewardRedemption.kid_id == kid_id)
    ).scalars().all()
    attempts = db.execute(
        select(models.QuizAttempt).options(selectinload(models.QuizAttempt.quiz).selectinload(models.Quiz.book))
        .where(models.QuizAttempt.kid_id == kid_id, models.QuizAttempt.finished_at.is_not(None))
    ).scalars().all()
    quizzes = [
        achievements.QuizPass(
            a.finished_at, a.quiz.book_id, a.percent, bool(a.passed), a.quiz.book.series or "", a.quiz.book.ar_points or 0.0
        ) for a in attempts
    ]
    return completions, redemptions, quizzes


def _catches(db: Session, kid_id: int) -> list[datetime]:
    """When a parent corrected each quiz question this kid flagged."""
    return list(db.execute(
        select(models.QuizFlag.resolved_at).where(
            models.QuizFlag.kid_id == kid_id, models.QuizFlag.status == models.FLAG_CORRECTED,
            models.QuizFlag.resolved_at.is_not(None),
        )
    ).scalars())


def sync_kid(db: Session, kid: models.Kid, since: datetime) -> list[models.KidBadge]:
    """Store (and pay) every one-time badge the kid has reached but not yet got."""
    have = set(db.execute(
        select(models.KidBadge.badge_key).where(models.KidBadge.kid_id == kid.id, models.KidBadge.period == "")
    ).scalars())
    completions, redemptions, quizzes = _history(db, kid.id)
    times = achievements.badge_earn_times(
        completions, redemptions, quizzes, since, deductions=_badge_deductions(db, kid.id), catches=_catches(db, kid.id),
    )
    off = {s.key for s in _settings(db).values() if not s.is_active}  # built-ins a parent turned off
    new = [
        _award(db, kid.id, key, "", when)
        for key, when in sorted(times.items(), key=lambda kv: kv[1])
        if key not in have and key not in off
    ]
    now = _utcnow()
    for cid, (got, need) in custom_progress(db, kid, since, completions, quizzes).items():
        if got >= need and f"c{cid}" not in have:
            new.append(_award(db, kid.id, f"c{cid}", "", now))
    return new


def sync_weekly(db: Session, kids: list[models.Kid], since: datetime) -> list[models.KidBadge]:
    """Award Champion / Reader of the Week for every finished week since `since`.

    A week is settled once it has ended; each (badge, week) is decided only
    once (a GlobalSetting remembers the last settled week, so a week nobody
    won isn't re-checked forever).
    """
    new = []
    settled = notify.get_setting(db, "badges_weekly_settled")
    week = achievements.start_of_week(achievements.to_local_date(since))
    this_week = achievements.start_of_week()
    history = {k.id: _history(db, k.id)[0] for k in kids}
    minus = {k.id: _deductions(db, k.id) for k in kids}
    off = {s.key for s in _settings(db).values() if not s.is_active}
    while week < this_week:
        if not settled or week.isoformat() > settled:
            start, end = achievements.week_bounds(week)
            for key, quiz_only in (("champion_of_week", False), ("reader_of_week", True)):
                if key in off:
                    continue
                totals = {
                    k.id: achievements.week_points(history[k.id], start, end, since, quiz_only=True)
                    if quiz_only else achievements.week_score(history[k.id], minus[k.id], start, end)
                    for k in kids
                }
                for kid_id in achievements.weekly_winners(totals):
                    exists = db.execute(select(models.KidBadge.id).where(
                        models.KidBadge.kid_id == kid_id, models.KidBadge.badge_key == key,
                        models.KidBadge.period == week.isoformat(),
                    )).first()
                    if not exists:
                        new.append(_award(db, kid_id, key, week.isoformat(), end))
            notify.set_setting(db, "badges_weekly_settled", week.isoformat())
        week += timedelta(days=7)
    return new


def sync_all(db: Session) -> list[models.KidBadge]:
    """Award everything that's due, for every kid. Commits."""
    since = badges_since(db)
    kids = db.execute(select(models.Kid).order_by(models.Kid.id)).scalars().all()
    new: list[models.KidBadge] = []
    for kid in kids:
        new += sync_kid(db, kid, since)
    new += sync_weekly(db, kids, since)
    db.commit()
    return new


def badge_board(db: Session, kid: models.Kid) -> list[dict]:
    """Every badge for the kid page: earned (date, reward) or still locked,
    with `progress` (have, need) while it's being worked on."""
    rows = db.execute(select(models.KidBadge).where(models.KidBadge.kid_id == kid.id)).scalars().all()
    progress: dict[str, tuple[int, int]] = {}
    completions, redemptions, quizzes = _history(db, kid.id)
    since = badges_since(db)
    achievements.badge_earn_times(completions, redemptions, quizzes, since, progress, _badge_deductions(db, kid.id),
                                  catches=_catches(db, kid.id))
    for cid, p in custom_progress(db, kid, since, completions, quizzes).items():
        progress[f"c{cid}"] = p
    settings = _settings(db)
    specs = [spec_for(db, b["key"], settings) for b in achievements.BADGES]
    specs += [custom_spec(b) for b in db.execute(select(models.CustomBadge).order_by(models.CustomBadge.id)).scalars()]
    board = []
    for spec in specs:
        mine = sorted((r for r in rows if r.badge_key == spec["key"]), key=lambda r: r.earned_at)
        # turned-off badges and other kids' own badges are hidden, unless this kid already earned them
        if not mine and (not spec["active"] or spec["kid_id"] not in (None, kid.id)):
            continue
        need = progress.get(spec["key"])
        board.append({
            **spec,
            "weekly": spec.get("weekly", False),
            "repeat": spec.get("repeat", False),
            "earned": bool(mine),
            "earned_at": mine[-1].earned_at if mine else None,
            "count": len(mine),
            "progress": None if mine or (need and need[1] <= 1) else need,
        })
    return board
