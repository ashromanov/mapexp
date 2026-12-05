"""Merge historical duplicate events that describe one incident at one place.

Dry-run by default. Duplicates are only merged when the decision model agrees that the two
events are the same physical incident; a different kind, place or time is never merged.

Run with the ingest worker stopped so no decision is applied while events are folded:

    docker compose --project-name mapexp --env-file /srv/mapexp/.env \
        -f /srv/mapexp/current/compose.production.yml stop --timeout 90 ingest
    docker run --rm -v /srv/mapexp/data:/app/data -e DATABASE_PATH=/app/data/mapexp.sqlite3 \
        -e OPENROUTER_API_KEY -e JEV_MODEL --entrypoint python \
        "$(cat /srv/mapexp/current/.image)" python /app/tools/merge_duplicates.py --apply
    docker compose ... up -d ingest

A database backup is written to data/backups before the first merge.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import llm  # noqa: E402
import storage  # noqa: E402
from settings import settings  # noqa: E402


def backup(path: Path) -> Path:
    folder = path.parent / "backups"
    folder.mkdir(exist_ok=True)
    target = folder / f"merge-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.sqlite3"
    source = sqlite3.connect(path)
    copy = sqlite3.connect(target)
    try:
        source.backup(copy)
    finally:
        copy.close()
        source.close()
    return target


def pairs(path: Path, days: int, radius: float, hours: int) -> list[tuple[dict, dict, int]]:
    conn = storage.connect(path)
    rows = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM events WHERE status='active' AND expires_at>? AND latitude IS NOT NULL AND created_at>?",
            (storage.now(), (datetime.now(UTC) - timedelta(days=days)).isoformat()),
        )
    ]
    found = []
    for i in range(len(rows)):
        for j in range(i + 1, len(rows)):
            first, second = rows[i], rows[j]
            if first["kind"] != second["kind"]:
                continue
            distance = storage.haversine_m(
                float(first["latitude"]),
                float(first["longitude"]),
                float(second["latitude"]),
                float(second["longitude"]),
            )
            if distance > radius:
                continue
            earlier, later = sorted(
                (first, second), key=lambda item: item["first_reported_at"]
            )
            gap = datetime.fromisoformat(later["first_reported_at"]) - datetime.fromisoformat(
                earlier["first_reported_at"]
            )
            if gap > timedelta(hours=hours):
                continue
            found.append((earlier, later, round(distance)))
    found.sort(key=lambda item: item[2])
    return found


def first_post(conn, event_id: str):
    return conn.execute(
        "SELECT p.text,p.posted_at,s.name AS source_name FROM event_posts ep "
        "JOIN posts p ON p.id=ep.post_id JOIN sources s ON s.id=p.source_id "
        "WHERE ep.event_id=? AND ep.role<>'comment' ORDER BY p.posted_at LIMIT 1",
        (event_id,),
    ).fetchone()


LOCATION_KINDS = {
    "exact": "address",
    "poi": "poi",
    "street": "street",
    "district": "district",
    "area": "area",
    "city": "city",
    "unknown": "unknown",
}
SEVERITIES = {"info", "warning", "danger", "critical"}


def same_incident(conn, earlier: dict, later: dict) -> tuple[bool, str, float]:
    post = first_post(conn, later["id"])
    if not post:
        return False, "no source post", 0.0
    draft = llm.EventDraft(
        usable=True,
        kind=later["kind"],
        severity=later["severity"] if later["severity"] in SEVERITIES else "info",
        title=(later["title"] or "Без названия")[:140],
        description=(later["description"] or "Описание отсутствует")[:700],
        location_query=later["location_query"],
        location_kind=LOCATION_KINDS.get(later["location_precision"], "unknown"),
        location_evidence=None,
        display_minutes=360,
    )
    answer = llm.jev(
        {
            "city": settings.city_name,
            "source_name": post["source_name"],
            "posted_at": post["posted_at"],
            "source_text": post["text"],
            "draft": draft.model_dump(),
            "candidates": [earlier],
        },
        {
            "incident": llm.choice(
                "Does the draft describe the SAME physical incident as the candidate? "
                "Choose new when they are separate episodes (different crash, different fire, "
                "a jam next to an accident), or when place or time disagree.",
                {
                    earlier["id"]: (
                        f"Событие: {earlier['title']} — "
                        f"{earlier.get('location_label') or 'место не указано'}; "
                        f"впервые сообщено {earlier['first_reported_at']}"
                    ),
                    "new": "Другой случай",
                },
            )
        },
        [],
    )["incident"]
    probability = answer.get("probabilities", {}).get(earlier["id"], 0.0)
    return (
        answer.get("choice") == earlier["id"] and probability >= 0.6,
        answer.get("choice", "?"),
        probability,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="merge instead of listing")
    parser.add_argument("--days", type=int, default=14, help="look-back window")
    parser.add_argument("--radius", type=float, default=250.0, help="max distance, meters")
    parser.add_argument("--hours", type=int, default=8, help="max report gap, hours")
    parser.add_argument("--db", type=Path, default=settings.database)
    args = parser.parse_args()

    path = Path(args.db)
    conn = storage.connect(path)
    candidates = pairs(path, args.days, args.radius, args.hours)
    print(
        f"{len(candidates)} пар-кандидатов: <= {args.radius:.0f} м, один вид, "
        f"разрыв <= {args.hours} ч, окно {args.days} дн.",
        flush=True,
    )
    merged_ids: set[str] = set()
    merged = skipped = 0
    backup_path = None
    for earlier, later, distance in candidates:
        if earlier["id"] in merged_ids or later["id"] in merged_ids:
            continue
        try:
            same, choice, probability = same_incident(conn, earlier, later)
        except Exception as exc:  # noqa: BLE001 - keep going through the list
            print(f"  ! {later['id'][:8]}: {type(exc).__name__}: {str(exc)[:80]}")
            continue
        head = (
            f"{distance:4.0f}м p={probability:.2f} {earlier['title'][:44]!r} <- "
            f"{later['title'][:44]!r}"
        )
        if not same:
            skipped += 1
            print(f"  keep separate {head} (choice={choice})")
            continue
        if not args.apply:
            merged += 1
            print(f"  WOULD MERGE  {head}")
            continue
        if backup_path is None:
            backup_path = backup(path)
            print(f"  backup: {backup_path}")
        result = storage.merge_events(earlier["id"], later["id"], path)
        merged_ids.update({earlier["id"], later["id"]})
        merged += 1
        print(f"  MERGED       {head} posts={result['posts_moved']} decisions={result['decisions_moved']}")
        print("  " + json.dumps(result, ensure_ascii=False))
    mode = "слито" if args.apply else "будет слито"
    print(f"\n{mode}: {merged}, оставлено раздельными: {skipped}, всего пар {len(candidates)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
