"""Analysis → suggested rules (prd/17): metrics, templates, ranking, API.

Every metric is pinned against a **synthetic store with hand-computed events**
(no fixture generator, no randomness), so a change in a threshold, a median or
an attribution rule fails with the exact number that moved. Each metric test
also asserts the suggestion the metric emits: a metric nobody can turn into a
"change this" rule is not the product.

The API half runs the real ASGI app against a temp tenant directory, like
``test_tenants``: no running server, no ``data/``.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations


import asyncio
import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from analysis import advice, ballcourt, rules
from analysis.vocabulary import SENTINEL_WAIT_DEFINITION
from ingest.store import connect, ensure_schema, write_events, write_objects, write_run
from server import app as app_module
from tests.support import court_fixture

REPO = "ENG/platform"
T0 = datetime(2026, 1, 5, 9, 0)
AS_OF = datetime(2026, 3, 1, 12, 0)


# --------------------------------------------------------------------------- #
# a synthetic store with hand-written events/objects
# --------------------------------------------------------------------------- #
class Fixture:
    """Build a store from explicit PRs, events, threads and people."""

    def __init__(self, as_of: datetime = AS_OF):
        self.as_of = as_of
        self.events: list[dict] = []
        self.objects: list[dict] = []
        self.relations: list[tuple[str, str, str]] = []
        self.opened: dict[int, datetime] = {}
        self._count = 0

    # -- PRs and events ----------------------------------------------------- #
    def pr(self, number: int, author: str, opened: datetime = T0,
           state: str = "open", closed: datetime | None = None,
           tickets: tuple[str, ...] = ("ENG-1",),
           attributes: dict | None = None) -> "Fixture":
        self.opened[number] = opened
        self.objects.append({
            "object_type": "PR",
            "object_id": f"PR:{REPO}#{number}",
            "repo": REPO,
            "pr_id": number,
            "ticket_keys": list(tickets),
            "actor": author,
            "state": state,
            "created_at": opened,
            "closed_at": closed,
            "head_commit": "a" * 40,
            "message_class": None,
            "attributes": dict(attributes or {}),
        })
        self.event(number, "pr_opened", author, 0)
        return self

    def commit(self, number: int) -> "Fixture":
        """One COMMIT object on the PR (the store's size signal for commits)."""
        self._count += 1
        sha = hashlib.sha1(f"{REPO}#{number}:{self._count}".encode()).hexdigest()
        self.objects.append({
            "object_type": "COMMIT",
            "object_id": f"COMMIT:{sha}",
            "repo": REPO,
            "pr_id": number,
            "ticket_keys": [],
            "actor": None,
            "state": None,
            "created_at": self.opened[number],
            "closed_at": None,
            "head_commit": sha,
            "message_class": "feature",
            "attributes": {},
        })
        return self

    def event(self, number: int, activity: str, actor: str, hours: float,
              people: tuple[str, ...] = (), thread: str | None = None,
              **attributes) -> "Fixture":
        self._count += 1
        ts = self.opened[number] + timedelta(hours=hours)
        key = f"{REPO}#{number}:{self._count}"
        self.events.append({
            "event_key": key,
            "ts": ts,
            "activity": activity,
            "actor": actor,
            "repo": REPO,
            "pr_id": number,
            "attributes": attributes,
            "classifier_version": "deterministic-v1",
            "content_hash": hashlib.blake2b(key.encode(), digest_size=8).hexdigest(),
            "as_of": self.as_of,
        })
        for person in people:
            self.relations.append((key, "PERSON", f"PERSON:{person}"))
        if thread is not None:
            self.relations.append((key, "THREAD", thread))
        return self

    def review_comment(self, number: int, actor: str, hours: float,
                       kind: str = "review", **attributes) -> "Fixture":
        """A comment event linked to a THREAD labelled ``kind`` (prd/81).

        Only a ``review`` thread makes a ``comment_added`` a first review; a
        caller that wants an unlabelled comment uses :meth:`event` directly.
        """
        self._count += 1
        thread_id = f"THREAD:{REPO}#{number}:c{self._count}"
        self.event(number, "comment_added", actor, hours, thread=thread_id,
                   **attributes)
        self.objects.append({
            "object_type": "THREAD",
            "object_id": thread_id,
            "repo": REPO,
            "pr_id": number,
            "ticket_keys": [],
            "actor": None,
            "state": "resolved",
            "created_at": self.opened[number] + timedelta(hours=hours),
            "closed_at": None,
            "head_commit": None,
            "message_class": None,
            "attributes": {
                "severity": "suggestion",
                "anchor_class": "general",
                "comment_kind": kind,
            },
        })
        return self

    # -- objects ------------------------------------------------------------ #
    def thread(self, number: int, index: int, comment_type: str | None = None,
               outcome: str | None = None, created: datetime | None = None,
               state: str = "resolved",
               classifier_version: str | None = None) -> "Fixture":
        attributes = {"severity": "suggestion", "anchor_class": "general"}
        if comment_type:
            attributes["comment_type"] = comment_type
            attributes["thread_outcome"] = outcome or "unresolved"
            # prd/70 F-10: which classifier produced the label (mock-v1 vs a
            # model tag); absent on a pre-versioning store.
            if classifier_version:
                attributes["classifier_version"] = classifier_version
        self.objects.append({
            "object_type": "THREAD",
            "object_id": f"THREAD:{REPO}#{number}:{index}",
            "repo": REPO,
            "pr_id": number,
            "ticket_keys": [],
            "actor": None,
            "state": state,
            "created_at": created or self.opened[number],
            "closed_at": None,
            "head_commit": None,
            "message_class": None,
            "attributes": attributes,
        })
        return self

    def person(self, pseudonym: str, kind: str = "human") -> "Fixture":
        self.objects.append({
            "object_type": "PERSON",
            "object_id": f"PERSON:{pseudonym}",
            "repo": None,
            "pr_id": None,
            "ticket_keys": [],
            "actor": pseudonym,
            "state": None,
            "created_at": None,
            "closed_at": None,
            "head_commit": None,
            "message_class": None,
            "attributes": {"actor_kind": kind},
        })
        return self

    # -- materialise -------------------------------------------------------- #
    def write(self, path: Path) -> Path:
        con = connect(path)
        try:
            ensure_schema(con)
            write_events(con, self.events, self.relations)
            write_objects(con, self.objects)
            write_run(con, {
                "run_id": "fixture-rules",
                "source": "fixture",
                "as_of": self.as_of,
                "source_watermark": self.as_of,
                "classifier_version": "deterministic-v1",
                "prs_seen": len(self.opened),
                "prs_kept": len(self.opened),
                "prs_dropped": 0,
                "events_written": len(self.events),
                "events_skipped": 0,
            })
        finally:
            con.close()
        return path


class StoreCase(unittest.TestCase):
    """One temp store per test; helpers to load it the way the API does."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root / "store.duckdb"

    def tearDown(self):
        self.tmp.cleanup()


def by_id(payload: dict, suggestion_id: str) -> dict | None:
    return next((s for s in payload["suggestions"] if s["id"] == suggestion_id), None)


# --------------------------------------------------------------------------- #
# 1. time_to_first_review
# --------------------------------------------------------------------------- #
class TimeToFirstReviewTests(StoreCase):
    def fixture(self) -> Fixture:
        fx = Fixture()
        fx.pr(1, "AaAa")
        fx.review_comment(1, "RrRr", 10)
        fx.pr(2, "AaAa")
        fx.event(2, "pr_approved", "RrRr", 40)
        fx.pr(3, "AaAa")
        # the author's own comment is not a review action
        fx.event(3, "comment_added", "AaAa", 5, severity="suggestion")
        fx.review_comment(3, "SsSs", 100)
        fx.pr(4, "AaAa")
        fx.event(4, "pr_pushed", "AaAa", 12, push_class="content")
        return fx


class FirstReviewIsHumanTests(StoreCase):
    """prd/81: the metric counts a human review remark, never a bot comment."""

    BOT = "CaGi41"

    def fixture(self) -> Fixture:
        fx = Fixture()
        fx.person(self.BOT, "bot")
        # 1: a bot comments; no human ever reviews
        fx.pr(1, "AaAa")
        fx.event(1, "comment_added", self.BOT, 1)
        # 2: a bot comments first, a human reviews 30 h after open
        fx.pr(2, "AaAa")
        fx.event(2, "comment_added", self.BOT, 1)
        fx.review_comment(2, "RrRr", 30)
        # 3: only the author's own review-labelled comment
        fx.pr(3, "AaAa")
        fx.review_comment(3, "AaAa", 2)
        # 4: admin / bot-request / CI notices, then a review at 9 h
        fx.pr(4, "AaAa")
        fx.review_comment(4, "RrRr", 3, kind="admin")
        fx.review_comment(4, "RrRr", 5, kind="bot_request")
        fx.review_comment(4, "RrRr", 7, kind="ci_notice")
        fx.review_comment(4, "RrRr", 9)
        # 5: a human approval with no thread is a review
        fx.pr(5, "AaAa")
        fx.event(5, "pr_approved", "SsSs", 12)
        # 6: an unlabelled comment, then a labelled review at 20 h
        fx.pr(6, "AaAa")
        fx.event(6, "comment_added", "RrRr", 4)   # no THREAD link
        fx.review_comment(6, "RrRr", 20)
        return fx


# --------------------------------------------------------------------------- #
# 2. cycle_time / time_to_merge
# --------------------------------------------------------------------------- #
class CycleTimeTests(StoreCase):
    def fixture(self) -> Fixture:
        fx = Fixture()
        for number, hours in enumerate((30, 60, 100, 240), start=1):
            fx.pr(number, "AaAa", state="merged",
                  closed=T0 + timedelta(hours=hours))
            fx.event(number, "pr_approved", "RrRr", hours - 2)
            fx.event(number, "pr_merged", "RrRr", hours)
        return fx


# --------------------------------------------------------------------------- #
# 3. reviewer_responsiveness
# --------------------------------------------------------------------------- #
class ResponseTimeTests(StoreCase):
    """prd/42 M1: added as reviewer → first response, and the sentinel gate."""

    def fixture(self) -> Fixture:
        fx = Fixture()
        # PR 1: two reviewers added; CaOs answers after 10 h, FrMo (sentinel)
        # after 40 h. Every PR waits ~2.5 h for a peer and ~20 h for the gate.
        fx.pr(1, "AaAa", state="merged", closed=T0 + timedelta(hours=60))
        fx.event(1, "reviewer_changed", "AaAa", 0, change="added",
                 people=("FrMo", "CaOs"))
        fx.event(1, "comment_added", "CaOs", 8, severity="suggestion")
        fx.event(1, "pr_approved", "CaOs", 10)
        fx.event(1, "pr_approved", "FrMo", 40, sentinel=True)
        fx.event(1, "pr_merged", "FrMo", 60)
        # PR 2: the sentinel is asked and never answers; a peer answers in 4 h.
        # The PR is still open: a merged/declined PR was never the sentinel's
        # turn (prd/46 §2), so it must not inflate "never answered".
        fx.pr(2, "BbBb", state="open")
        fx.event(2, "reviewer_changed", "BbBb", 0, change="added",
                 people=("FrMo", "XxXx"))
        fx.event(2, "pr_approved", "XxXx", 4)
        return fx


class ResponsivenessTests(StoreCase):
    def fixture(self) -> Fixture:
        fx = Fixture()
        # XxXx: 100 h review ball, 5 h author ball -> flagged
        fx.pr(1, "AaAa", state="merged", closed=T0 + timedelta(hours=120))
        fx.event(1, "pr_needs_work", "XxXx", 10)
        fx.event(1, "pr_pushed", "AaAa", 15, push_class="content")
        fx.event(1, "pr_approved", "XxXx", 115)
        fx.event(1, "pr_merged", "XxXx", 120)
        # YyYy: 10 h review ball, 10 h author ball -> not flagged
        fx.pr(2, "BbBb")
        fx.event(2, "pr_needs_work", "YyYy", 10)
        fx.event(2, "pr_pushed", "BbBb", 20, push_class="content")
        fx.event(2, "pr_approved", "YyYy", 30)
        # ZzZz: 35 h median review ball, 10 h author ball -> flagged
        fx.pr(3, "CcCc")
        fx.event(3, "pr_needs_work", "ZzZz", 10)
        fx.event(3, "pr_pushed", "CcCc", 20, push_class="content")
        fx.event(3, "pr_approved", "ZzZz", 80)
        # XxXx and ZzZz author their own PRs: the contrast needs both sides
        fx.pr(4, "XxXx")
        fx.event(4, "pr_needs_work", "YyYy", 10)
        fx.event(4, "pr_pushed", "XxXx", 15, push_class="content")
        fx.event(4, "pr_approved", "YyYy", 20)
        fx.pr(5, "ZzZz")
        fx.event(5, "pr_needs_work", "YyYy", 10)
        fx.event(5, "pr_pushed", "ZzZz", 20, push_class="content")
        fx.event(5, "pr_approved", "YyYy", 30)
        return fx


# --------------------------------------------------------------------------- #
# 4. rework_loops
# --------------------------------------------------------------------------- #
class ReworkLoopTests(StoreCase):
    """prd/40 + concepts.md §6: one definition of a review round.

    Every PR has a first review first, because a push before anyone has looked
    is setup, not rework. The three old over-counts are pinned here: the
    pre-first-review push, the pure rebase that lost nothing, and the
    push-induced unapproval (the same round as its push).
    """

    def fixture(self) -> Fixture:
        fx = Fixture()
        fx.pr(1, "AaAa", state="merged", closed=T0 + timedelta(hours=100))
        fx.review_comment(1, "RrRr", 5)  # first review
        fx.event(1, "pr_pushed", "AaAa", 10, push_class="content")
        fx.event(1, "pr_pushed", "AaAa", 20, push_class="content")
        fx.event(1, "pr_unapproved", "RrRr", 30, cause="push")   # not a second round
        fx.event(1, "pr_approved", "RrRr", 50)
        fx.event(1, "pr_merged", "RrRr", 100)
        fx.pr(2, "AaAa")
        fx.review_comment(2, "RrRr", 5)
        fx.event(2, "pr_pushed", "AaAa", 10, push_class="pure_rebase")  # head move
        fx.event(2, "pr_pushed", "AaAa", 20, push_class="rebase_conflict")
        fx.pr(3, "AaAa")
        fx.pr(4, "AaAa")
        fx.review_comment(4, "RrRr", 5)
        for hours in (10, 20, 30, 40):
            fx.event(4, "pr_pushed", "AaAa", hours, push_class="content")
        return fx


# --------------------------------------------------------------------------- #
# 5. rebase_waste
# --------------------------------------------------------------------------- #
class RebaseWasteTests(StoreCase):
    def fixture(self) -> Fixture:
        fx = Fixture()
        fx.pr(1, "AaAa")
        fx.event(1, "pr_pushed", "AaAa", 10, push_class="pure_rebase")
        fx.event(1, "pr_unapproved", "RrRr", 20, cause="push")
        fx.pr(2, "AaAa")
        fx.event(2, "pr_pushed", "AaAa", 10, push_class="content")
        fx.event(2, "pr_unapproved", "RrRr", 20, cause="push")
        fx.pr(3, "AaAa")
        fx.event(3, "pr_pushed", "AaAa", 10, push_class="pure_rebase")
        fx.event(3, "pr_unapproved", "RrRr", 20, cause="manual")
        return fx


# --------------------------------------------------------------------------- #
# 6. comment_tax
# --------------------------------------------------------------------------- #
class CommentTaxTests(StoreCase):
    def fixture(self) -> Fixture:
        fx = Fixture()
        fx.pr(1, "AaAa", state="merged", closed=T0 + timedelta(hours=60))
        fx.review_comment(1, "RrRr", 10)
        fx.event(1, "pr_pushed", "AaAa", 30, push_class="content")
        fx.event(1, "pr_approved", "RrRr", 50)
        fx.event(1, "pr_merged", "RrRr", 60)
        for index in range(2):
            fx.thread(1, index, "nit", "rejected")
        fx.thread(1, 2, "out_of_scope", "walked_back")
        for index in range(3, 6):
            fx.thread(1, index, "nit", "acted_on")
        for index in range(6, 10):
            fx.thread(1, index, "question", "unresolved")
        return fx


# --------------------------------------------------------------------------- #
# 7. conformance
# --------------------------------------------------------------------------- #
class ConformanceTests(StoreCase):
    def fixture(self) -> Fixture:
        fx = Fixture()
        # merged with no approval at all
        fx.pr(1, "AaAa", state="merged", closed=T0 + timedelta(hours=48))
        fx.event(1, "pr_merged", "AaAa", 48)
        # four rounds, then approved (a round needs a first review)
        fx.pr(2, "AaAa", state="merged", closed=T0 + timedelta(hours=200))
        fx.review_comment(2, "RrRr", 5)
        for hours in (10, 20, 30, 40):
            fx.event(2, "pr_pushed", "AaAa", hours, push_class="content")
        fx.event(2, "pr_approved", "RrRr", 50)
        fx.event(2, "pr_merged", "RrRr", 200)
        return fx


# --------------------------------------------------------------------------- #
# 8. sentinel_queue
# --------------------------------------------------------------------------- #
class SentinelQueueTests(StoreCase):
    def fixture(self, sentinel: bool = True) -> Fixture:
        fx = Fixture()
        fx.pr(1, "AaAa", state="merged", closed=T0 + timedelta(hours=102))
        fx.event(1, "comment_added", "RrRr", 100, severity="suggestion",
                 **({"sentinel": True} if sentinel else {}))
        fx.event(1, "pr_approved", "RrRr", 101,
                 **({"sentinel": True} if sentinel else {}))
        fx.event(1, "pr_merged", "RrRr", 102)
        return fx


# --------------------------------------------------------------------------- #
# 8b. the prd/37 rules: stale PRs and the sentinel tail
# --------------------------------------------------------------------------- #
class StaleAndSentinelTailTests(StoreCase):
    def fixture(self) -> Fixture:
        fx = Fixture()
        # PR 1: open since T0 (55 calendar days) — far past 5 business days
        fx.pr(1, "AaAa", tickets=("ENG-1",))
        # PR 2: open for 10 h — healthy, not stale
        fx.pr(2, "AaAa", opened=AS_OF - timedelta(hours=10), tickets=("ENG-2",))
        # PR 3: the peer answered, then the sentinel was the only holder for
        # ~98 h — the sole-holder tail the rule names
        fx.pr(3, "AaAa", opened=AS_OF - timedelta(hours=100), tickets=("ENG-3",))
        # the sentinel asked for a change, the author answered it, and the
        # sentinel has not re-reviewed since: the sentinel is the only holder
        fx.event(3, "pr_needs_work", "FrMo", 1, sentinel=True)
        fx.event(3, "comment_added", "AaAa", 2, severity="suggestion")
        return fx


# --------------------------------------------------------------------------- #
# 8c. at-stake additivity and impact-sorted drill-downs (prd/37 §2/§3)
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# prd/43 §5: one PR, one set of numbers
# --------------------------------------------------------------------------- #
class OnePrOneSetOfNumbersTests(StoreCase):
    """The list inspector and the drawer must not disagree about one PR."""

    def fixture(self) -> Fixture:
        fx = Fixture()
        # PR 1: three commits, all dated at the open instant — the old
        # per-interval sum counted none of them (`start < c <= end`), so the
        # list said "commits in log 0" while the ticket drawer said 3.
        fx.pr(1, "AaAa")
        for _ in range(3):
            fx.commit(1)
        fx.event(1, "reviewer_changed", "AaAa", 0, change="added",
                 people=("RrRr", "FrMo"))
        fx.event(1, "comment_added", "RrRr", 5, severity="suggestion")
        fx.event(1, "pr_approved", "RrRr", 20)
        return fx


# --------------------------------------------------------------------------- #
# prd/43 §1: Rules ↔ Policy-lab cross-check
# --------------------------------------------------------------------------- #
def _compare(percent, *, better, delivered=None, delivered_better=None,
             within_noise=False, verdict_tone=None):
    return {
        "cycle_median_hours": {
            "percent": percent,
            "direction": "down" if percent < 0 else "up",
            "better": better,
        },
        "throughput_work_per_day": {
            "percent": delivered,
            "direction": "up" if (delivered or 0) > 0 else "down",
            "better": delivered_better,
        },
        "within_noise": within_noise,
        "verdict": "a verdict",
        "verdict_tone": verdict_tone,
    }


class PolicyLabCrossCheckTests(unittest.TestCase):
    """The two advice surfaces must agree, in both directions (prd/43 §1)."""

    def report(self):
        return advice.report({
            "refine": _compare(82.0, better=False),
            "sentinel2": _compare(-3.0, better=True, within_noise=True),
            "size3": _compare(289.0, better=False),
            "sla4": _compare(-9.0, better=True, delivered=-8.4,
                             delivered_better=False),
            "roundcap2": _compare(-13.0, better=True, delivered=4.7,
                                  delivered_better=True),
        })

    def test_a_contradicted_rule_says_not_a_measured_win(self):
        report = self.report()
        suggestions = [
            {"id": "jira-waiting-time",   # refine before start
             "evidence": {"segment_key": "created_ready"}},
            {"id": "sentinel-tail"},       # a second sentinel
            {"id": "pr-size"},             # smaller PRs
            {"id": "round-cap"},           # the cap the lab supports
        ]
        advice.attach(suggestions, report)
        refine = suggestions[0]["policy_lab"]
        self.assertEqual(refine["label"], "refine before start")
        self.assertTrue(refine["contradiction"])
        self.assertFalse(refine["supports"])
        # the PRD's exact phrasing, with the caveat that explains the gap
        self.assertTrue(refine["note"].startswith(
            "the policy lab models this at +82 % cycle — not a measured win"
        ))
        self.assertIn("cannot see the ticket-level wait", refine["note"])
        sentinel = suggestions[1]["policy_lab"]
        self.assertIn("no clear effect", sentinel["note"])
        self.assertIn("−3 % cycle", sentinel["note"])
        self.assertTrue(sentinel["contradiction"])   # no effect ≠ a measured win
        size = suggestions[2]["policy_lab"]
        self.assertIn("+289 % cycle", size["note"])
        self.assertIn("not a measured win", size["note"])
        capped = suggestions[3]["policy_lab"]
        self.assertTrue(capped["supports"])
        self.assertFalse(capped["contradiction"])
        self.assertIn("−13 % cycle", capped["note"])

    def test_the_refinement_note_does_not_ride_a_review_rounds_card(self):
        """prd/46 §3: the same rule id measures whichever segment is largest."""
        suggestions = [
            {"id": "jira-waiting-time",
             "evidence": {"segment_key": "review_rounds"}},
            {"id": "jira-waiting-time",
             "evidence": {"segment_key": "created_ready"}},
        ]
        advice.attach(suggestions, self.report())
        self.assertNotIn("policy_lab", suggestions[0])
        self.assertTrue(suggestions[1]["policy_lab"]["contradiction"])
        self.assertIn("+82 % cycle", suggestions[1]["policy_lab"]["note"])
        # prd/55 §2: the note names the metric it models, so the card can show
        # why the refinement result is attached there and not elsewhere.
        self.assertEqual(
            suggestions[1]["policy_lab"]["applies_to"],
            "the created → ready segment",
        )


    def test_the_best_scenario_is_the_one_the_lab_supports(self):
        report = self.report()
        self.assertTrue(report["available"])
        self.assertEqual(report["best"]["id"], "roundcap2")
        self.assertEqual(report["best"]["label"], "cap review at 2 rounds")
        self.assertEqual(
            report["note"],
            "the lab's best scenario is cap review at 2 rounds — −13 % cycle",
        )


class AtStakeTests(unittest.TestCase):


    def test_the_drill_down_is_impact_sorted(self):
        rows = [
            {"id": "platform#1", "hours": 3.0, "affected": False},
            {"id": "platform#2", "hours": 90.0, "affected": True},
            {"id": "platform#3", "hours": 30.0, "affected": True},
        ]
        ordered = rules._drill_order(rows)
        # worst wait first, never by key — prd/37 §3
        self.assertEqual([row["id"] for row in ordered],
                         ["platform#2", "platform#3", "platform#1"])


# --------------------------------------------------------------------------- #
# 9. pr_size
# --------------------------------------------------------------------------- #
class PrSizeTests(StoreCase):
    def commits_fixture(self) -> Fixture:
        """Diff size absent: the metric falls back to commit count."""
        fx = Fixture()
        for number, commits, first_review in (
            (1, 12, 60), (2, 12, 50),      # large: slow first review
            (3, 2, 5), (4, 3, 8), (5, 1, 10),
        ):
            fx.pr(number, "AaAa")
            for _ in range(commits):
                fx.commit(number)
            fx.review_comment(number, "RrRr", first_review)
        return fx

    def lines_fixture(self) -> Fixture:
        """Diff size present on the PR object: the line cap drives the split."""
        fx = Fixture()
        for number, (added, removed), first_review in (
            (1, (300, 200), 40), (2, (450, 0), 50),   # 500 and 450 lines: large
            (3, (50, 0), 5), (4, (100, 0), 10),
        ):
            fx.pr(number, "AaAa", attributes={
                "lines_added": added, "lines_removed": removed,
            })
            fx.commit(number)
            fx.review_comment(number, "RrRr", first_review)
        return fx


    # -- prd/39: the caps are the tenant's calibration -------------------- #

    def test_size_caps_are_clamped_and_defaulted(self):
        self.assertEqual(
            rules.size_caps({"commits": 0, "lines": 10_000_000}),
            {"commits": 1, "lines": 10_000},
        )
        self.assertEqual(
            rules.size_caps({"commits": "nope"}),
            {"commits": 10, "lines": 400},
        )
        # a bool is not a cap (True would otherwise read as 1)
        self.assertEqual(rules.size_caps({"commits": True})["commits"], 10)


# --------------------------------------------------------------------------- #
# the evidence drill-down (prd/26 P5)
# --------------------------------------------------------------------------- #
class DrillDownTests(StoreCase):
    """Each suggestion must open into the *items* behind its number.

    A metric that ranks "16 PRs past 3 rounds" but cannot say which 16 leaves the
    reader at a dead end; these tests pin the per-item rows the Rules page
    expands, the flags that mark the affected ones, and the ticket keys each row
    links.
    """

    def fixture(self) -> Fixture:
        fx = Fixture()
        # PR 1: first review in 10 h, merged at 20 h — healthy
        fx.pr(1, "AaAa", state="merged", closed=T0 + timedelta(hours=20),
              tickets=("ENG-1",))
        fx.review_comment(1, "RrRr", 10)
        fx.event(1, "pr_approved", "RrRr", 15)
        fx.event(1, "pr_merged", "RrRr", 20)
        # PR 2: first review in 100 h, merged at 120 h — over target
        fx.pr(2, "AaAa", state="merged", closed=T0 + timedelta(hours=120),
              tickets=("ENG-2",))
        fx.review_comment(2, "RrRr", 100)
        fx.event(2, "pr_approved", "RrRr", 110)
        fx.event(2, "pr_merged", "RrRr", 120)
        # PR 3: open, never reviewed — the missing-review row
        fx.pr(3, "AaAa", tickets=("ENG-3",))
        return fx


# --------------------------------------------------------------------------- #
# the ranked list itself
# --------------------------------------------------------------------------- #
class RankingTests(StoreCase):
    def fixture(self) -> Fixture:
        fx = Fixture()
        # a slow reviewer with fast own PRs
        fx.pr(1, "AaAa", state="merged", closed=T0 + timedelta(hours=300))
        fx.event(1, "pr_needs_work", "XxXx", 10)
        fx.event(1, "pr_pushed", "AaAa", 20, push_class="content")
        fx.event(1, "pr_approved", "XxXx", 280)
        fx.event(1, "pr_merged", "XxXx", 300)
        # a rebase that lost an approval
        fx.pr(2, "AaAa")
        fx.event(2, "pr_pushed", "AaAa", 10, push_class="pure_rebase")
        fx.event(2, "pr_unapproved", "RrRr", 20, cause="push")
        # an unapproved merge
        fx.pr(3, "AaAa", state="merged", closed=T0 + timedelta(hours=50))
        fx.event(3, "pr_merged", "AaAa", 50)
        return fx


# --------------------------------------------------------------------------- #
# the API (real ASGI app, temp tenant directory)
# --------------------------------------------------------------------------- #
class Reply:
    def __init__(self, status: int, headers: dict[str, str], body: bytes):
        self.status = status
        self.headers = headers
        self.body = body

    def json(self):
        return json.loads(self.body.decode())


async def _call_asgi(app, path: str, query: str) -> Reply:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    return Reply(start["status"], headers, body)


def get(path: str, **query: object) -> Reply:
    return asyncio.run(_call_asgi(app_module.app, path, urlencode(query)))


class InsightsApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        cls.store = cls._fixture().write(cls.dir / "del.duckdb")
        cls.env = [
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "LOG", False),
        ]
        for patch in cls.env:
            patch.start()

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.env):
            patch.stop()
        cls.tmp.cleanup()

    @staticmethod
    def _fixture() -> Fixture:
        fx = Fixture()
        # slow reviewer (person rule), long cycle, and a rebase waste
        fx.pr(1, "AaAa", state="merged", closed=T0 + timedelta(hours=300),
              attributes={"lines_added": 10, "lines_removed": 5})
        fx.event(1, "pr_needs_work", "XxXx", 10)
        fx.event(1, "pr_pushed", "AaAa", 20, push_class="content")
        fx.event(1, "pr_approved", "XxXx", 280)
        fx.event(1, "pr_merged", "XxXx", 300)
        fx.pr(2, "AaAa")
        fx.event(2, "pr_pushed", "AaAa", 10, push_class="pure_rebase")
        fx.event(2, "pr_unapproved", "RrRr", 20, cause="push")
        fx.thread(2, 1, "nit", "rejected")
        fx.thread(2, 2, "nit", "rejected")
        fx.thread(2, 3, "nit", "rejected")
        fx.thread(2, 4, "nit", "acted_on")
        # XxXx authors a fast PR of their own: the responsiveness contrast needs it
        fx.pr(3, "XxXx")
        fx.event(3, "pr_needs_work", "YyYy", 10)
        fx.event(3, "pr_pushed", "XxXx", 15, push_class="content")
        fx.event(3, "pr_approved", "YyYy", 20)
        fx.person("XxXx")
        # prd/39: known commit counts for the PR-size distribution endpoint
        for _ in range(12):
            fx.commit(1)
        for _ in range(2):
            fx.commit(2)
        fx.commit(3)
        return fx

    def setUp(self):
        app_module._analysis_cache = None
        app_module._pr_size_cache.clear()
        app_module._advice_cache.clear()

    def test_insights_carries_the_policy_lab_cross_check(self):
        """prd/43 §1: the Rules payload names the lab's verdict and its best."""
        report = advice.report({
            "size3": _compare(289.0, better=False),
            "roundcap2": _compare(-13.0, better=True),
        })
        # The extension reads the persisted artefact, so this test writes one:
        # the same (store, calendar, window, repo) key `_ensure_policy_lab`
        # computes, with a known report. The body must carry its verdict.
        with app_module._store_inputs("del", self.store) as inputs:
            window = rules.window_for(inputs.court, 3650.0, inputs.jira)
        key = (
            "del", str(self.store), app_module._file_stamp(self.store),
            app_module._calendar_key("del"), window[0], window[1], "",
        )
        app_module._advice_disk_path(key).unlink(missing_ok=True)
        app_module._advice_cache.clear()

        def write(con, tenant, path, court, jira, window, repo=None, adapted=False):
            app_module._write_advice_disk(app_module._advice_disk_path(key), report)
            return report, True

        with mock.patch.object(app_module, "_advice_report", side_effect=write):
            body = get("/api/insights", tenant="del", level="team", days=3650).json()
        self.assertEqual(
            body["policy_lab"]["note"],
            "the lab's best scenario is cap review at 2 rounds — −13 % cycle",
        )
        flow = by_id(body, "flow-efficiency")
        self.assertIsNotNone(flow)
        self.assertTrue(flow["policy_lab"]["contradiction"])
        self.assertIn("+289 % cycle — not a measured win",
                      flow["policy_lab"]["note"])


    def test_the_new_flow_and_survival_metrics_are_exposed(self):
        body = get("/api/insights", tenant="del", level="team", days=3650).json()
        flow = body["metrics"]["flow_efficiency"]
        # PR 1 is 10 h active in 300 h; PR 3 is 5 h active; PR 2 has no work
        self.assertTrue(flow["available"])
        self.assertEqual(flow["n"], 3)
        self.assertIn("aggregate_efficiency", flow)
        # the touch credit can only raise efficiency, never lower it
        self.assertGreaterEqual(flow["median_efficiency"], flow["measured_median_efficiency"])
        self.assertGreater(flow["aggregate_efficiency"], 0.0)
        self.assertEqual(flow["touch_hours_per_touch"], 0.5)
        self.assertIn("review", flow["waiting_breakdown"])
        self.assertEqual(body["targets"]["flow_efficiency"], 0.25)
        # survival: one merged PR, two open ones censored at the snapshot
        fit = body["metrics"]["survival"]
        self.assertEqual(fit["estimator"], "Kaplan–Meier")
        self.assertEqual(fit["n"], 3)
        self.assertEqual(fit["events"], 1)
        self.assertEqual(fit["censored"]["open"], 2)
        # business hours (prd/19): the one merged PR spans 78 working hours
        self.assertEqual(fit["merged_only_median_hours"], 78.0)
        self.assertEqual(body["metrics"]["cycle_time"]["median_hours"], 78.0)
        # one event in three leaves S at 2/3: the median is not reached
        self.assertIsNone(fit["median_hours"])
        self.assertEqual(body["metrics"]["cycle_time"]["survival_median_hours"],
                         fit["median_hours"])
        ids = {s["id"] for s in body["suggestions"]}
        self.assertIn("flow-efficiency", ids)


    # -- prd/39: the PR-size distributions + caps --------------------------- #
    def test_pr_size_endpoint_returns_the_store_distribution(self):
        reply = get("/api/pr-size", tenant="del")
        self.assertEqual(reply.status, 200, reply.body.decode())
        self.assertEqual(reply.headers.get("x-tenant"), "del")
        body = reply.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["tenant"], "del")
        self.assertEqual(body["n"], 3)
        # commits per PR match the COMMIT objects in the store
        rows = connect(self.store, read_only=True).execute(
            "SELECT pr_id, count(*) FROM objects WHERE object_type = 'COMMIT'"
            " GROUP BY pr_id ORDER BY pr_id"
        ).fetchall()
        expected = sorted(int(count) for _pr_id, count in rows)
        self.assertEqual(body["commits"]["values"], expected)
        self.assertEqual(sum(body["commits"]["counts"]), body["n"])
        self.assertIn(body["caps"]["commits"], body["commits"]["edges"])
        # changed lines come from the PR object's lines_added + lines_removed
        self.assertTrue(body["lines"]["available"])
        self.assertEqual(body["lines"]["values"], [15])
        self.assertEqual(body["large_prs"], 1)          # #1: 12 commits > 10
        self.assertEqual(body["over_commits_cap"], 1)
        self.assertEqual(body["defaults"], {"commits": 10, "lines": 400})

    def test_pr_size_caps_rebucket_the_count_without_a_reload(self):
        default = get("/api/pr-size", tenant="del").json()
        self.assertEqual(default["large_prs"], 1)
        tighter = get("/api/pr-size", tenant="del", size_commits=1).json()
        self.assertEqual(tighter["caps"]["commits"], 1)
        self.assertEqual(tighter["large_prs"], 2)       # 12 and 2 commits
        looser = get("/api/pr-size", tenant="del", size_commits=50).json()
        self.assertEqual(looser["large_prs"], 0)
        # the line slider is independent of the commit slider
        lines = get("/api/pr-size", tenant="del", size_commits=50, size_lines=20).json()
        self.assertEqual(lines["caps"]["lines"], 20)
        self.assertEqual(lines["large_prs"], 0)         # 15 changed lines
        self.assertEqual(
            get("/api/pr-size", tenant="del", size_commits=1, size_lines=20).json()["large_prs"],
            2,
        )

    def test_the_size_rule_uses_the_requested_caps(self):
        body = get("/api/insights", tenant="del", days=3650, size_commits=1).json()
        self.assertEqual(body["targets"]["size_commit_cap"], 1)
        self.assertEqual(body["targets"]["size_default_commit_cap"], 10)
        self.assertEqual(body["metrics"]["pr_size"]["commits_cap"], 1)
        self.assertEqual(body["metrics"]["pr_size"]["caps"]["commits"], 1)
        self.assertEqual(body["metrics"]["pr_size"]["large_prs"], 2)

    def test_pr_size_rejects_bad_caps_and_unknown_params(self):
        for query in ({"size_commits": 0}, {"size_lines": -5},
                      {"size_commits": "many"}, {"metric": "pr_size"}):
            with self.subTest(query=query):
                reply = get("/api/pr-size", tenant="del", **query)
                self.assertEqual(reply.status, 400, reply.body.decode())
                self.assertIn("valid", reply.json())

    def test_pr_size_is_cached_per_store_and_caps(self):
        real = app_module.insights_rules.pr_size_distribution
        with mock.patch.object(
            app_module.insights_rules, "pr_size_distribution", side_effect=real
        ) as distribution:
            first = get("/api/pr-size", tenant="del")
            second = get("/api/pr-size", tenant="del")
            self.assertEqual(first.body, second.body)
            self.assertEqual(distribution.call_count, 1)      # one build, not two
            # a different calibration is a different answer, not a cache hit
            third = get("/api/pr-size", tenant="del", size_commits=5)
            self.assertEqual(third.status, 200)
            self.assertEqual(distribution.call_count, 2)

    def test_pr_size_is_tenant_scoped(self):
        reply = get("/api/pr-size", tenant="nope")
        self.assertEqual(reply.status, 404)
        self.assertEqual(reply.json()["valid"], ["del"])

    def test_an_unknown_tenant_is_a_clean_404(self):
        reply = get("/api/insights", tenant="nope")
        self.assertEqual(reply.status, 404)
        self.assertEqual(reply.json()["valid"], ["del"])

    def test_a_bad_level_lists_the_valid_ones(self):
        reply = get("/api/insights", tenant="del", level="queue")
        self.assertEqual(reply.status, 400)
        self.assertIn("team", reply.json()["error"])
        self.assertIn("level", reply.json()["valid"])

    def test_an_unknown_parameter_is_rejected(self):
        reply = get("/api/insights", tenant="del", metric="rebase")
        self.assertEqual(reply.status, 400)
        self.assertIn("metric", reply.json()["error"])

    def test_the_endpoint_carries_the_thread_label_disclosure(self):
        """prd/70 F-10: the Rules API says which classifier labelled the threads.

        The page reads this block next to the comment-tax / questions numbers,
        so the endpoint (not only the analysis function) must carry it — and the
        metric's own block must be the same disclosure, not a second opinion.
        """
        body = get("/api/insights", tenant="del").json()
        labels = body["thread_labels"]
        self.assertTrue(labels["available"])
        self.assertEqual(labels["total"], 4)
        self.assertEqual(labels["kind"], "unknown")   # the fixture records no version
        self.assertIn("labels:", labels["note"])
        self.assertEqual(body["metrics"]["comment_tax"]["classifier"], labels)
        self.assertEqual(len(body["metrics"]["comment_tax"]["rows"]), 4)
        self.assertEqual(body["metrics"]["comment_tax"]["rows_total"], 4)


# --------------------------------------------------------------------------- #
# prd/70 F-10: the thread labels disclose their classifier
# --------------------------------------------------------------------------- #
class ThreadLabelDisclosureTests(StoreCase):
    """The Rules page printed "N classified threads" as if a model had read them.

    Every label in the live ``demo-tlla`` store came from the deterministic
    ``mock-v1`` placeholder classifier (11,885 threads). The payload must say so
    — and name a real model tag when a relabel imported one — instead of letting
    the page imply a model read.
    """


    def test_a_partial_relabel_reports_both_sides(self):
        labels = rules.thread_label_disclosure({"mock-v1": 900, "ollama-v1": 100})
        self.assertEqual(labels["kind"], "mixed")
        self.assertIsNone(labels["version"])          # no single version to name
        self.assertTrue(labels["mock"])
        self.assertEqual(labels["versions"],
                         {"mock-v1": 900, "ollama-v1": 100})
        self.assertIn("mock-v1", labels["note"])
        self.assertIn("ollama-v1", labels["note"])
        self.assertIn("relabel is pending", labels["note"])

    def test_no_classified_threads_is_stated_not_guessed(self):
        labels = rules.thread_label_disclosure({})
        self.assertFalse(labels["available"])
        self.assertEqual(labels["total"], 0)
        self.assertIn("no classified threads", labels["note"])


# --------------------------------------------------------------------------- #
# prd/70 F-11: the payload ships the rows the page renders, not all of them
# --------------------------------------------------------------------------- #


if __name__ == "__main__":
    unittest.main()
