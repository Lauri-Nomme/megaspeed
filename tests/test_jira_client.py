"""The Jira REST client, against the fixture transport (no network).

What the scrape relies on and what these tests pin: custom-field discovery (the
ids are installation-specific), the status -> category map, Jira/Agile paging,
sprint membership, the Greenhopper Sprint field's many shapes, and the
"inline worklog page is truncated -> fetch the worklog endpoint" path.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import unittest

from ingest import jira_fixtures
from ingest.jira import (
    FIELD_EPIC_LINK,
    FIELD_SPRINT,
    FIELD_STORY_POINTS,
    ISSUE_FIELDS,
    LIST_PAGE_LIMIT,
    JiraClient,
    JiraError,
    JiraPageError,
    request_kind,
    sprint_id,
    sprint_state,
    user_of,
)
from ingest.transport import FixtureJiraTransport


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.fixture = jira_fixtures.generate()
        self.transport = FixtureJiraTransport(self.fixture)

    def test_field_discovery_and_status_categories(self):
        client = JiraClient(self.transport, page_limit=5, min_interval=0)
        fields = client.field_ids()
        self.assertEqual(fields[FIELD_EPIC_LINK], "customfield_10100")
        self.assertEqual(fields[FIELD_SPRINT], "customfield_10104")
        self.assertEqual(fields[FIELD_STORY_POINTS], "customfield_10106")
        self.assertEqual(client.status_categories()["10002"], "done")
        self.assertEqual(client.requests_by_kind["fields"], 1)
        self.assertEqual(client.requests_by_kind["statuses"], 1)

    def test_paging_walks_every_page(self):
        client = JiraClient(self.transport, page_limit=2, min_interval=0, list_page_limit=2)
        rows = list(client.search("project = PROJ"))
        self.assertEqual(len(rows), len(self.fixture["issues"]))
        self.assertGreater(client.requests_by_kind["search"], 1)

    def test_search_projects_only_the_requested_fields(self):
        client = JiraClient(self.transport, page_limit=50, min_interval=0)
        rows = list(client.search("project = PROJ", fields="key,updated"))
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(set(row["fields"]), {"updated"})

    def test_jql_scope_is_honoured_by_the_fixture(self):
        client = JiraClient(self.transport, page_limit=50, min_interval=0)
        keys = [row["key"] for row in client.search("key in (PROJ-101,PROJ-102)")]
        self.assertEqual(sorted(keys), ["PROJ-101", "PROJ-102"])
        keys = [row["key"] for row in client.search("project = NOPE")]
        self.assertEqual(keys, [])

    def test_sprint_membership_and_board(self):
        client = JiraClient(self.transport, page_limit=50, min_interval=0)
        board = client.scrum_board("PROJ")
        self.assertEqual(board, 1)
        sprints = {int(s["id"]): s for s in client.sprints(board)}
        self.assertEqual(sorted(sprints), [1, 2, 3])
        self.assertEqual(sprints[3]["state"], "active")
        self.assertEqual(
            sorted(client.sprint_issue_keys(1)), ["PROJ-101", "PROJ-102", "PROJ-103", "PROJ-104"]
        )

    def test_a_truncated_inline_worklog_page_is_completed(self):
        class Truncating:
            def __init__(self, full):
                self.full = full
                self.calls: list[str] = []

            def get(self, path, params=None):
                self.calls.append(path)
                if path.endswith("/worklog"):
                    return {
                        "startAt": 0,
                        "maxResults": 100,
                        "total": len(self.full),
                        "worklogs": self.full,
                    }
                raise AssertionError(path)

        full = [{"id": str(n)} for n in range(25)]
        transport = Truncating(full)
        client = JiraClient(transport, min_interval=0)
        issue = {"key": "DEL-1", "fields": {"worklog": {"total": 25, "worklogs": full[:20]}}}
        self.assertEqual(len(client.complete_worklogs(issue)), 25)
        self.assertEqual(transport.calls, ["/rest/api/2/issue/DEL-1/worklog"])

    def test_a_complete_inline_page_costs_no_extra_request(self):
        client = JiraClient(self.transport, page_limit=50, min_interval=0)
        issue = client.issue("PROJ-101")
        before = client.requests
        logs = client.complete_worklogs(issue)
        self.assertEqual(client.requests, before)
        self.assertEqual(len(logs), 2)

    def test_an_unknown_issue_is_an_error_not_an_empty_issue(self):
        client = JiraClient(self.transport, page_limit=50, min_interval=0)
        with self.assertRaises(JiraError):
            client.issue("PROJ-999")

    def test_request_kinds(self):
        self.assertEqual(request_kind("/rest/api/2/field"), "fields")
        self.assertEqual(request_kind("/rest/api/2/status"), "statuses")
        self.assertEqual(request_kind("/rest/api/2/search"), "search")
        self.assertEqual(request_kind("/rest/api/2/issue/DEL-1"), "issue")
        self.assertEqual(request_kind("/rest/api/2/issue/DEL-1/worklog"), "worklog")
        self.assertEqual(request_kind("/rest/agile/1.0/board"), "boards")
        self.assertEqual(request_kind("/rest/agile/1.0/board/1/sprint"), "sprints")
        self.assertEqual(request_kind("/rest/agile/1.0/sprint/1/issue"), "sprint-issues")


class RecordingTransport:
    """The fixture transport, plus the (path, params) of every request."""

    def __init__(self, bundle: dict):
        self.inner = FixtureJiraTransport(bundle)
        self.calls: list[tuple[str, dict]] = []

    def get(self, path: str, params: dict | None = None) -> dict:
        self.calls.append((path, dict(params or {})))
        return self.inner.get(path, params)

    def params_for(self, suffix: str) -> list[dict]:
        return [params for path, params in self.calls if path.endswith(suffix)]


class RequestShapeTests(unittest.TestCase):
    """What the client ASKS FOR, not only what it does with the answer.

    The fixture transport answers payloads, so a mutation that changes a query
    parameter -- the page size, the field projection, the sprint state filter --
    is invisible unless the request itself is asserted. Each mutation below was
    a survivor for exactly that reason (J01, J07, J09 and friends).
    """

    def setUp(self):
        self.fixture = jira_fixtures.generate()
        self.transport = RecordingTransport(self.fixture)

    def test_the_issue_list_is_paged_at_the_largest_size_dc_allows(self):
        client = JiraClient(self.transport, page_limit=50, min_interval=0)
        list(client.search("project = PROJ"))
        (page,) = self.transport.params_for("/search")
        # the list page size is the DC maximum, and it is not the per-issue
        # page_limit: the list is cheap per row, the issue fetch is not.
        self.assertEqual(page["maxResults"], 100)
        self.assertEqual(LIST_PAGE_LIMIT, 100)

    def test_the_page_offset_advances_by_the_rows_returned(self):
        client = JiraClient(self.transport, page_limit=50, min_interval=0,
                            list_page_limit=2)
        rows = list(client.search("project = PROJ"))
        self.assertEqual(len(rows), len(self.fixture["issues"]))
        starts = [page["startAt"] for page in self.transport.params_for("/search")]
        self.assertEqual(starts, list(range(0, len(self.fixture["issues"]), 2)))

    def test_the_issue_list_asks_for_the_watermark_column(self):
        client = JiraClient(self.transport, page_limit=50, min_interval=0)
        list(client.search("project = PROJ"))
        for params in self.transport.params_for("/search"):
            self.assertEqual(params["fields"], "key,updated",
                             "the walk reads 'updated' to advance the cursor")
            self.assertEqual(params["validateQuery"], "false")

    def test_the_issue_fetch_asks_for_the_changelog_and_the_projection(self):
        client = JiraClient(self.transport, page_limit=50, min_interval=0)
        client.issue("PROJ-101", fields="summary,updated")
        (params,) = self.transport.params_for("/issue/PROJ-101")
        self.assertEqual(params["expand"], "changelog")
        self.assertEqual(params["fields"], "summary,updated")

    def test_the_sprint_list_asks_for_every_state(self):
        client = JiraClient(self.transport, page_limit=50, min_interval=0)
        sprints = client.sprints(1)
        # a closed sprint must come back: dropping 'closed' from the request
        # silently removes every SPRINT object that has already finished.
        self.assertIn("closed", {sprint["state"] for sprint in sprints})
        (params,) = self.transport.params_for("/sprint")
        self.assertEqual(set(params["state"].split(",")), {"future", "active", "closed"})

    def test_the_fixture_honours_the_state_filter(self):
        # the transport, not only the client: a narrowed request must narrow
        # the answer, or the test above proves nothing.
        payload = self.transport.get(
            "/rest/agile/1.0/board/1/sprint", {"state": "active", "maxResults": 50}
        )
        self.assertEqual([s["state"] for s in payload["values"]], ["active"])

    def test_a_short_page_is_consumed_by_its_actual_size(self):
        """The walk trusts the rows a page returned, not the size it asked for.

        A page shorter than maxResults (a shifting index, a server that caps
        lower than it says) must not skip rows: startAt advances by what came
        back, so the next request resumes exactly where this one ended.
        """
        class Short:
            def __init__(self):
                self.pages = [
                    {"startAt": 0, "maxResults": 100, "total": 7,
                     "issues": [{"key": f"PROJ-{n}"} for n in range(3)]},
                    {"startAt": 3, "maxResults": 100, "total": 7,
                     "issues": [{"key": f"PROJ-{n}"} for n in range(3, 7)]},
                ]
                self.starts = []

            def get(self, path, params=None):
                self.starts.append(int((params or {}).get("startAt", 0)))
                return self.pages.pop(0)

        transport = Short()
        client = JiraClient(transport, min_interval=0, list_page_limit=100)
        rows = [row["key"] for row in client.search("project = PROJ")]
        self.assertEqual(rows, [f"PROJ-{n}" for n in range(7)])
        self.assertEqual(transport.starts, [0, 3])

    def test_the_walk_stops_on_islast_without_a_total(self):
        """DC pages agile collections with isLast; a page may carry no total."""

        class Agile:
            def __init__(self):
                self.pages = [
                    {"startAt": 0, "maxResults": 2, "isLast": False,
                     "values": [{"id": 1}, {"id": 2}]},
                    {"startAt": 2, "maxResults": 2, "isLast": True,
                     "values": [{"id": 3}]},
                ]

            def get(self, path, params=None):
                return self.pages.pop(0)

        client = JiraClient(Agile(), page_limit=2, min_interval=0)
        self.assertEqual([row["id"] for row in client.boards("PROJ")], [1, 2, 3])

    def test_an_empty_page_before_the_total_is_an_error_not_the_end(self):
        """DC has no isLast: an empty page with rows still owed is truncation."""

        class Truncated:
            def __init__(self):
                self.pages = [
                    {"startAt": 0, "maxResults": 2, "total": 6,
                     "issues": [{"key": "PROJ-1"}, {"key": "PROJ-2"}]},
                    {"startAt": 2, "maxResults": 2, "total": 6, "issues": []},
                ]

            def get(self, path, params=None):
                return self.pages.pop(0)

        client = JiraClient(Truncated(), page_limit=2, min_interval=0)
        rows = []
        with self.assertRaises(JiraPageError) as ctx:
            for row in client.search("project = PROJ"):
                rows.append(row["key"])
        self.assertEqual(rows, ["PROJ-1", "PROJ-2"])   # what was read is kept
        self.assertIn("startAt=2", str(ctx.exception))
        self.assertIn("total=6", str(ctx.exception))

    def test_the_walk_stops_on_an_empty_page(self):
        """No total, no isLast: the empty page is what ends the walk."""

        class Empty:
            def __init__(self):
                self.pages = [
                    {"startAt": 0, "maxResults": 2, "values": [{"id": 1}]},
                    {"startAt": 1, "maxResults": 2, "values": []},
                ]

            def get(self, path, params=None):
                return self.pages.pop(0)

        client = JiraClient(Empty(), page_limit=2, min_interval=0)
        self.assertEqual([row["id"] for row in client.boards("PROJ")], [1])

    def test_the_issue_projection_names_every_field_the_reducer_reads(self):
        # The projection is a contract, not a preference: a field the reducer
        # reads must be named here, exactly once, or it is silently missing on
        # one site and present on another.
        self.assertEqual(len(ISSUE_FIELDS), len(set(ISSUE_FIELDS)),
                         "a field listed twice means another one was dropped")
        for required in ("issuetype", "created", "updated", "resolution",
                         "resolutiondate", "assignee", "reporter", "worklog",
                         "duedate", "issuelinks"):
            self.assertIn(required, ISSUE_FIELDS)

    def test_the_changelog_endpoint_pages_the_whole_history(self):
        # expand=changelog gives one page; this is the rest of it.
        client = JiraClient(self.transport, page_limit=2, min_interval=0)
        histories = client.changelog("PROJ-101")
        self.assertGreater(len(histories), 2, "the fixture has several histories")
        self.assertEqual([str(h["id"]) for h in histories],
                         [str(h["id"]) for h in
                          next(i for i in self.fixture["issues"]
                               if i["key"] == "PROJ-101")["changelog"]["histories"]])
        self.assertGreater(client.requests_by_kind["changelog"], 1)
        self.assertEqual(request_kind("/rest/api/2/issue/DEL-1/changelog"), "changelog")

    def test_count_reads_the_total_dc_reports(self):
        client = JiraClient(self.transport, page_limit=50, min_interval=0)
        self.assertEqual(client.count("project = PROJ"), len(self.fixture["issues"]))
        # a JQL that matches nothing is 0, not "unknown": the probe must be able
        # to say "this scope is empty" before the two-hour walk starts.
        self.assertEqual(client.count("project = NOPE"), 0)


class SprintFieldTests(unittest.TestCase):
    def test_the_sprint_field_is_parsed_in_every_shape(self):
        blob = (
            "com.atlassian.greenhopper.service.sprint.Sprint@1[id=7,"
            "name=DEL Sprint 7,state=ACTIVE]"
        )
        self.assertEqual(sprint_id([blob]), 7)
        self.assertEqual(sprint_id({"id": 8}), 8)
        self.assertEqual(sprint_id(9), 9)
        self.assertEqual(sprint_id("10"), 10)
        self.assertIsNone(sprint_id(None))
        self.assertIsNone(sprint_id("DEL Sprint 1"))
        self.assertIsNone(sprint_id(True))

    def test_a_multi_digit_sprint_id_keeps_all_its_digits(self):
        # the team's real sprints are in the hundreds ("Sprint 352"): a parser
        # that keeps one digit silently reports sprint 3.
        blob = (
            "com.atlassian.greenhopper.service.sprint.Sprint@1[id=352,"
            "name=DEMO Sprint 352,state=ACTIVE]"
        )
        self.assertEqual(sprint_id(blob), 352)
        self.assertEqual(sprint_id([blob]), 352)

    def test_a_dc_user_keys_on_name_and_keeps_account_id(self):
        # DC payloads carry both; 'name' is the login the identity map is keyed
        # on, so precedence matters.
        record = user_of({"name": "jdoe", "accountId": "557058:abc123",
                          "displayName": "J Doe"})
        self.assertEqual(record["name"], "jdoe")
        self.assertEqual(user_of({"accountId": "557058:abc123"})["name"],
                         "557058:abc123")

    def test_sprint_state_is_closed(self):
        self.assertEqual(sprint_state("ACTIVE"), "active")
        self.assertEqual(sprint_state("closed"), "closed")
        self.assertEqual(sprint_state("future"), "future")
        self.assertEqual(sprint_state("running"), "future")


if __name__ == "__main__":
    unittest.main()
