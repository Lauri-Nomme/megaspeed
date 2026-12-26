"""A deterministic large store: several repos, sprints, vacations, verifications.

The suite's other fixtures are two PRs and five stories; every block-level
assertion for the engine was made on that. This one is the parity fixture
docs/port-review.md §6.6 asks for: ~700 PRs across four repositories over a
year, with review rounds, CI builds, blockers and their withdrawals, pushes that
lose approvals, pure rebases, sentinel verifications, declined and still-open
PRs, sprints with carry-over, story status walks through in_review and
in_verification, worklogs, review threads with closed labels, PR sizes and a
tenant calendar with vacations, an override and a one-off holiday.

It is **code, not a binary**: one seed in, the same store out, so CI can rebuild
it and a diff is a real regression. Nothing here is random at run time
(`random.Random(seed)`, no clock), and it writes through `ingest.store`'s own
writers, so the store is the shape the product reads.

    from tests.support.large_store_fixture import build_large_store
    store = build_large_store(dir / "large.duckdb")
    tenant_calendar(dir, "large")     # the vacations/override/holiday half
"""

from __future__ import annotations

import hashlib
import random
from datetime import datetime, timedelta
from pathlib import Path

from tests.support.store_fixture import Fixture

#: Four repositories with different cadences: the multi-repo scope is the point
#: (per-repo courts, a repo-scoped window and the `?repo=` refusal all read it).
REPOS = ("DEL/web", "DEL/api", "DEL/infra", "DEL/mobile")

#: Two bots (a build service and a review bot) and one sentinel: the three
#: identities the rules exclude or treat specially.
BOTS = ("BbBb", "CcCc")
SENTINEL = "SsSs"

#: Human pseudonyms. Authors and reviewers overlap on purpose, so a person's
#: queue is not one role's queue.
PEOPLE = (
    "AaAa", "DdDd", "EeEe", "FfFf", "GgGg", "HhHh", "IiIi", "JjJj",
    "KkKk", "LlLl", "MmMm", "NnNn", "OoOo", "PpPp", "QqQq", "RrRr",
    "TtTt", "UuUu", "VvVv", "WwWw", "XxXx", "YyYy", "ZzZz", "ŠšŠš",
)

#: One local day's worth of a working week: Monday 2025-01-06 09:00.
START = datetime(2025, 1, 6, 9, 0)
SPRINT_DAYS = 14
SPRINTS = 26
AS_OF = START + timedelta(days=SPRINT_DAYS * SPRINTS + 2, hours=3)

COMMENT_TYPES = ("blocker", "suggestion", "question", "nit")
OUTCOMES = ("acted_on", "rejected", "walked_back", "unresolved")


def _digest(text: str) -> str:
    return hashlib.blake2b(text.encode(), digest_size=8).hexdigest()


class LargeFixture(Fixture):
    """The store writer, with the fixed vocabulary the analysis reads."""

    def __init__(self, prs: int = 720, stories: int = 400, seed: int = 20261226):
        super().__init__(keys=(), as_of=AS_OF)
        self.prs = prs
        self.stories = stories
        self.rng = random.Random(seed)
        self.keys: list[str] = []
        self._pr_number = 100

    # -- objects ----------------------------------------------------------- #
    def person(self, name: str, *, bot: bool = False) -> None:
        """A person object; the sentinel role rides its events, not the object."""
        self.object(
            "PERSON", f"PERSON:{name}", actor=name,
            attributes={"actor_kind": "bot" if bot else "human"},
        )

    def epic(self, key: str) -> None:
        self.object(
            "EPIC", f"EPIC:{key}", ticket_keys=[key], actor="AaAa", state="open",
            created_at=START, attributes={"summary_class": "feature"},
        )

    def sprint(self, number: int) -> tuple[datetime, datetime]:
        start = START + timedelta(days=SPRINT_DAYS * (number - 1))
        end = start + timedelta(days=SPRINT_DAYS)
        state = "closed" if end <= AS_OF else ("active" if start <= AS_OF else "future")
        self.object(
            "SPRINT", f"SPRINT:DEL#{number}", state=state, created_at=start,
            closed_at=end if state == "closed" else None,
            attributes={
                "id": number,
                "sprint_no": number,
                "end_date": end.date().isoformat(),
                "goal_class": self.rng.choice(("feature", "fix", "refactor")),
            },
        )
        return start, end

    def story(self, index: int) -> tuple[str, datetime, datetime | None]:
        """One story: created, pointed, sprinted, walked through the stages."""
        key = f"DEL-{1000 + index}"
        self.keys.append(key)
        rng = self.rng
        created = START + timedelta(hours=rng.randrange(0, SPRINT_DAYS * SPRINTS * 24))
        points = rng.choice((1, 2, 3, 3, 5, 5, 8))
        points = None if rng.random() < 0.08 else points
        self.object(
            "STORY", f"STORY:{key}", ticket_keys=[key],
            actor=rng.choice(PEOPLE), state="open", created_at=created,
            attributes={
                "summary_class": rng.choice(("feature", "fix", "refactor", "chore")),
                "epic_key": f"DEL-{900 + index % 6}",
                "owner_kind": rng.choice(("team", "person")),
                "target_start": created.date().isoformat(),
                "target_end": (created + timedelta(days=28)).date().isoformat(),
                **({"points": points} if points is not None else {}),
            },
        )
        self.event(key, created, "created", actor=rng.choice(PEOPLE))
        if points is not None:
            self.event(key, created + timedelta(hours=3), "pointed", points=points)
        sprint_number = min(
            SPRINTS, max(1, int((created - START).days // SPRINT_DAYS) + 1))
        added = created + timedelta(hours=rng.randrange(2, 20))
        self.event(
            key, added, "sprint_added",
            objects=[f"STORY:{key}", f"SPRINT:DEL#{sprint_number}"],
            sprint_id=sprint_number,
        )
        # an assignment, then the workflow walk: in_progress -> in_review ->
        # in_verification -> done. A share stops at review or verification (the
        # aging stages read exactly those), a few move sprint once.
        self.event(key, added + timedelta(hours=2), "assigned",
                   assignee=rng.choice(PEOPLE))
        stage = added + timedelta(hours=rng.randrange(4, 30))
        self.event(key, stage, "status_changed",
                   **{"from_status": "backlog", "to_status": "in_progress"})
        if rng.random() < 0.12:
            # carry-over: the story moves to the next sprint and back
            self.event(key, stage + timedelta(hours=6), "sprint_removed",
                       objects=[f"STORY:{key}", f"SPRINT:DEL#{sprint_number}"],
                       sprint_id=sprint_number)
            nxt = min(SPRINTS, sprint_number + 1)
            self.event(key, stage + timedelta(hours=8), "sprint_added",
                       objects=[f"STORY:{key}", f"SPRINT:DEL#{nxt}"],
                       sprint_id=nxt)
        roll = rng.random()
        closed: datetime | None = None
        if roll < 0.72:
            self.event(key, stage + timedelta(hours=20), "status_changed",
                       **{"from_status": "in_progress", "to_status": "in_review"})
            self.event(key, stage + timedelta(hours=34), "status_changed",
                       **{"from_status": "in_review", "to_status": "in_verification"})
            closed = stage + timedelta(hours=rng.randrange(40, 200))
            self.event(key, closed, "status_changed",
                       **{"from_status": "in_verification", "to_status": "done"})
        elif roll < 0.88:
            self.event(key, stage + timedelta(hours=20), "status_changed",
                       **{"from_status": "in_progress", "to_status": "in_review"})
        if closed is not None and rng.random() < 0.7:
            # logged work: the cross-check reads the story's own log, and the
            # log delay is bucketed by the ingest (a closed vocabulary)
            spent = rng.choice((1800, 3600, 5400, 7200, 10800))
            logged = closed - timedelta(hours=rng.randrange(1, 6))
            self.event(
                key, logged, "worklogged", time_spent_seconds=spent,
                log_delay_seconds=rng.choice((0, 3600, 86400, 604800)),
                log_delay_bucket=rng.choice(
                    ("same_day", "next_day", "within_week", "late")),
            )
        if closed is not None:
            for record in self.objects:
                if record["object_id"] == f"STORY:{key}":
                    record["state"] = "done"
                    record["closed_at"] = closed
        return key, created, closed

    def pr(self, tickets: tuple[str, ...]) -> None:
        rng = self.rng
        repo = rng.choice(REPOS)
        number = self._pr_number
        self._pr_number += rng.randrange(1, 4)
        author = rng.choice(PEOPLE)
        reviewers = rng.sample(
            [person for person in PEOPLE if person != author],
            rng.choice((1, 1, 2, 2, 3)),
        )
        opened = START + timedelta(hours=rng.randrange(0, SPRINT_DAYS * SPRINTS * 24))
        review_hours = rng.choice((3, 6, 12, 24, 30, 48, 96, 240))
        closed = opened + timedelta(hours=review_hours, minutes=rng.randrange(0, 59))
        outcome = rng.choices(
            ("merged", "declined", "open"), weights=(82, 4, 14))[0]  # noqa: E501
        lines_added = rng.randrange(1, 900)
        lines_removed = rng.randrange(0, 400)
        ref = _digest(f"{repo}#{number}")
        self.object(
            "PR", f"PR:{repo}#{number}", repo=repo, pr_id=number,
            ticket_keys=list(tickets), actor=author,
            state="open" if outcome == "open" else outcome,
            created_at=opened, closed_at=None if outcome == "open" else closed,
            head_commit=_digest(f"head{repo}#{number}") * 2,
            attributes={
                "lines_added": lines_added,
                "lines_removed": lines_removed,
                "source_ref": ref,
                "target_ref": ref if rng.random() < 0.25 else "",
            },
        )
        objects = [f"PR:{repo}#{number}"]
        people = [f"PERSON:{person}" for person in reviewers]

        def pr_event(hours: float, activity: str, actor: str,
                     extra_objects: tuple[str, ...] = (), **attributes) -> str:
            when = opened + timedelta(hours=hours)
            self._count += 1
            key = f"{repo}#{number}:{self._count}"
            self.events.append({
                "event_key": key,
                "ts": when,
                "activity": activity,
                "actor": actor,
                "repo": repo,
                "pr_id": number,
                "attributes": attributes,
                "classifier_version": "deterministic-v2",
                "content_hash": _digest(key),
                "as_of": AS_OF,
            })
            for object_id in objects + list(extra_objects):
                self.relations.append(
                    (key, object_id.split(":", 1)[0], object_id))
            return key

        pr_event(0, "pr_opened", author)
        # the roster: one event per added reviewer, linking the PERSON it is about
        for position, person in enumerate(reviewers):
            pr_event(
                0.2 + position * 0.05, "reviewer_changed", author,
                (f"PERSON:{person}",), change="added",
            )
        # a build in flight, then its result; a failed build once in a while
        pr_event(0.3, "build_status", BOTS[0], result="in_progress")
        first_review = 1.0
        if rng.random() < 0.18:
            pr_event(0.9, "build_status", BOTS[0], result="failed")
            pr_event(1.4, "pr_pushed", author, push_class="content",
                     push_index=1)
            pr_event(1.6, "build_status", BOTS[0], result="success")
            first_review = 2.0
        else:
            pr_event(1.5, "build_status", BOTS[0], result="success")

        # review rounds: a verdict, maybe a blocker thread, maybe a push that
        # withdraws approvals
        rounds = rng.choice((0, 1, 1, 2, 2, 3))
        clock = first_review + rng.random()
        for round_index in range(rounds):
            reviewer = reviewers[round_index % len(reviewers)]
            if rng.random() < 0.55:
                pr_event(clock, "pr_approved", reviewer)
            else:
                pr_event(clock, "pr_needs_work", reviewer)
            clock += rng.choice((2, 5, 9, 20))
            if rng.random() < 0.35:
                comment_type = rng.choice(COMMENT_TYPES)
                severity = "mandatory" if comment_type == "blocker" else "suggestion"
                thread_id = f"THREAD:{repo}#{number}:{round_index}"
                outcome = rng.choice(OUTCOMES)
                kind = "review"
                self.object(
                    "THREAD", thread_id, repo=repo, pr_id=number,
                    state="resolved" if outcome != "unresolved" else "open",
                    created_at=opened + timedelta(hours=clock),
                    closed_at=(opened + timedelta(hours=clock + 2)
                               if outcome != "unresolved" else None),
                    attributes={
                        "comment_type": comment_type,
                        "thread_outcome": outcome,
                        "comment_kind": kind,
                        "severity": severity,
                        "anchor_class": rng.choice(("line", "file", "general")),
                        "classifier_version": "mock-v1",
                    },
                )
                pr_event(clock, "comment_added", reviewer, (thread_id,),
                         severity=severity)
                if outcome == "walked_back":
                    pr_event(clock + 1, "comment_added", reviewer, (thread_id,))
            clock += rng.choice((1, 3, 6))
            if rng.random() < 0.4:
                push_class = rng.choice(("content", "pure_rebase", "rebase_conflict"))
                approvals_lost = push_class != "pure_rebase" and rng.random() < 0.5
                pr_event(
                    clock, "pr_pushed", author,
                    push_class=push_class, push_index=round_index + 2,
                    **({"approvals_lost": True} if approvals_lost else {}),
                )
                if approvals_lost:
                    pr_event(clock + 0.2, "pr_unapproved", reviewer, cause="push")
                clock += rng.choice((2, 6, 12))
            if clock > review_hours - 1:
                break
        if rng.random() < 0.12:
            pr_event(max(clock, review_hours - 2), "rebased", author,
                     push_class="pure_rebase")

        # the sentinel's verification: its pending clock opens after the peers
        if rng.random() < 0.35:
            pr_event(
                min(clock, review_hours - 0.5), "pr_approved", SENTINEL,
                sentinel=True,
            )
        if outcome == "merged":
            pr_event(review_hours, "pr_merged", reviewers[0])
        elif outcome == "declined":
            pr_event(review_hours, "pr_declined", reviewers[0])

        # the commits a PR carries, one object per push: the interval commit
        # counts and the size blocks read them
        commits = rng.choice((1, 1, 2, 3, 5, 8))
        for index in range(commits):
            commit = _digest(f"commit{repo}#{number}#{index}") * 2
            self.object(
                "COMMIT", f"COMMIT:{commit}", repo=repo, pr_id=number,
                created_at=opened + timedelta(hours=index * 3),
                message_class=rng.choice(("feature", "fix", "wip", "merge")),
            )

    def build(self) -> "LargeFixture":
        for name in PEOPLE:
            self.person(name)
        for name in BOTS:
            self.person(name, bot=True)
        self.person(SENTINEL)
        for index in range(6):
            self.epic(f"DEL-{900 + index}")
        for number in range(1, SPRINTS + 1):
            self.sprint(number)
        used_keys: list[str] = []
        for index in range(self.stories):
            key, _created, _closed = self.story(index)
            used_keys.append(key)
        for _ in range(self.prs):
            count = self.rng.choice((1, 1, 2))
            tickets = tuple(self.rng.sample(used_keys, count))
            self.pr(tickets)
        return self

    def run(self, run_id: str = "large-fixture") -> dict:
        run = super().run(run_id)
        prs = sum(1 for record in self.objects if record["object_type"] == "PR")
        run.update(
            prs_seen=prs, prs_kept=prs, prs_dropped=0,
            issues_seen=len(self.keys), issues_kept=len(self.keys),
            issues_skipped=0, events_skipped=0,
        )
        return run


def build_large_store(path: Path, *, prs: int = 720, stories: int = 400,
                      seed: int = 20261226) -> Path:
    """Write the deterministic large store and return its path."""
    fixture = LargeFixture(prs=prs, stories=stories, seed=seed).build()
    return fixture.write(path)


def tenant_calendar(directory: Path, tenant: str) -> Path:
    """The tenant half of the calendar: vacations, an override, a one-off day.

    Written beside the store, so both engines layer it the same way
    (`<data dir>/<tenant>/calendar.yaml`). The vacation spans are the
    person-hours half of the comparison: a reviewer away must not be charged.
    """
    path = Path(directory) / tenant / "calendar.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        """# The large parity fixture's tenant calendar (test data, checked in as code).
timezone: Europe/Tallinn

working_hours:
  default: "09:00–17:00"

overrides:
  DdDd: "12:00–20:00"

holidays:
  - {date: 2025-12-30, type: full, name: company day off}

vacations:
  AaAa:
    - {start: 2025-07-07, end: 2025-07-18}
  RrRr:
    - {start: 2025-03-03, end: 2025-03-14}
    - {start: 2025-11-03, end: 2025-11-07}
  TtTt:
    - {start: 2025-08-11, end: 2025-08-22}
""",
        encoding="utf-8",
    )
    return path
