"""The Jira probe must speak while it works, and never walk a whole project.

On a real Cloud project the old probe performed ``list(client.search(...))`` just
to print an issue count: minutes of silence on a big project, and no output at
all until the end. It now:

* prints each step as it completes (``flush=True``);
* asks the API for a count (exact on DC, approximate on Cloud) instead of paging;
* samples at most :data:`PROBE_SAMPLE` issues for the issue-type breakdown.

    python3 -m unittest tests.test_jira_probe -v
"""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from collections import Counter
from pathlib import Path

from ingest.config import Config
from ingest.jira_fields import client_from_config, inspect
from ingest.jira import JiraClient
from ingest.jira_cloud import CloudJiraClient
from ingest.scrape_cli import PROBE_SAMPLE, _jira_probe

REGEX = r"\b[A-Z]+-\d+\b"
SHAPE = r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$"


class _ProbeClient:
    """A client with ``total`` issues but a lazy search generator."""

    requests = 0
    requests_by_kind = Counter()

    def __init__(self, total: int = 12345, rows: int = 1000):
        self.total = total
        self.rows = rows
        self.consumed = 0
        self.counted_jql = ""

    def check(self):
        return {"version": "9.17.5"}

    def field_ids(self):
        return {"Epic Link": "customfield_10100", "Team": "customfield_10111"}

    def scrum_board(self, project):
        return 7

    def sprints(self, board):
        return [{"id": 1, "state": "closed", "name": "S1"}]

    def count(self, jql):
        self.counted_jql = jql
        return self.total

    def search(self, jql, fields="key,updated"):
        for index in range(self.rows):
            self.consumed += 1
            yield {
                "key": f"PROJ-{index}",
                "fields": {"issuetype": {"name": "Bug" if index % 2 else "Story"}},
            }


def _cfg() -> Config:
    return Config(
        db_path=Path("/tmp/x.duckdb"),
        identity_path=Path("/tmp/x.json"),
        ticket_regex=REGEX,
        key_shape=SHAPE,
        repos=[],
        ticket_projects=("PROJ",),
        jira_projects=("PROJ",),
    )


def _run(client, *, as_json: bool = False,
         projects: tuple[str, ...] | None = None) -> tuple[str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = _jira_probe(
            _cfg(), transport=None, as_json=as_json, client=client,
            projects=projects,
        )
    if as_json:
        assert code == 0
    return out.getvalue(), err.getvalue()


class TeamFieldInspectionTests(unittest.TestCase):
    """The inspector is how an operator finds the team field; a wrong answer
    narrows a team-scoped scrape to nothing, silently.
    """

    def client(self, fields: list[dict], *, cloud: bool = False, issue: dict | None = None):
        class Stub:
            requests = 0
            requests_by_kind = Counter()

            def __init__(self):
                self.__class__.__name__ = "CloudJiraClient" if cloud else "JiraClient"

            def fields(self):
                return fields

            def issue(self, key, *, changelog=True, fields=None):
                return issue or {"key": key, "fields": {}}

        return Stub()

    def select_team(self):
        return {"id": "customfield_10200", "name": "Team", "custom": True,
                "schema": {"type": "option", "custom": "select"}}

    def atlassian_team(self, ident="Team Alpha"):
        return ({"id": "customfield_10111", "name": "Platform Team", "custom": True,
                 "schema": {"type": "any",
                            "custom": "com.atlassian.teams:rm-teams-custom-field-team"}},
                {"id": "customfield_10111",
                 "value": {"id": "00000000-0000-4000-8000-000000000001" if ident else "",
                           "name": ident}})

    def test_a_plain_select_called_team_is_queried_as_a_custom_field(self):
        # Cloud + a select field named "Team": the Cloud Teams JQL form
        # ("Team[Team]") is only for the Atlassian Teams schema. Using it here
        # produces a query the site rejects -- or worse, one that matches nothing.
        report = inspect(self.client([self.select_team()], cloud=True))
        self.assertFalse(report["hint"]["cloud_team"])
        self.assertNotIn("[Team]", report["hint"]["jql"])
        self.assertIn("cf[10200]", report["hint"]["jql"])

    def test_the_atlassian_team_field_uses_the_team_id_and_the_cloud_form(self):
        field, value = self.atlassian_team()
        issue = {"key": "PROJ-1", "fields": {"customfield_10111": value["value"]}}
        report = inspect(self.client([field], cloud=True, issue=issue), "PROJ-1")
        hint = report["hint"]
        self.assertTrue(hint["cloud_team"])
        self.assertEqual(hint["team_id"], "00000000-0000-4000-8000-000000000001")
        # the id is what the field compares, so it is what the JQL carries
        self.assertIn('"Platform Team[Team]"', hint["jql"])
        self.assertIn(hint["team_id"], hint["jql"])
        self.assertEqual(hint["teams"], f'MEGASPEED_JIRA_TEAMS="{hint["team_id"]}"')

    def test_a_populated_team_beats_a_teams_schema_field_with_no_value(self):
        # both are "team" fields; only one is filled on this ticket. The hint
        # must name the one that carries a value.
        empty = {"id": "customfield_10111", "name": "Platform Team", "custom": True,
                 "schema": {"type": "any",
                            "custom": "com.atlassian.teams:rm-teams-custom-field-team"}}
        filled = {"id": "customfield_10200", "name": "Team", "custom": True,
                  "schema": {"type": "option", "custom": "select"}}
        issue = {"key": "PROJ-1", "fields": {"customfield_10200": {"value": "Alpha"}}}
        report = inspect(self.client([empty, filled], issue=issue), "PROJ-1")
        self.assertEqual(report["hint"]["field"], "customfield_10200")

    def test_the_schema_ranks_two_unfilled_team_fields(self):
        # catalogue mode: nothing is populated, so the Teams schema decides.
        select = {"id": "customfield_10200", "name": "Team", "custom": True,
                  "schema": {"type": "option", "custom": "select"}}
        teams = {"id": "customfield_10111", "name": "Platform Team", "custom": True,
                 "schema": {"type": "any",
                            "custom": "com.atlassian.teams:rm-teams-custom-field-team"}}
        report = inspect(self.client([select, teams]), catalogue=True)
        self.assertEqual(report["team_candidates"][0]["id"], "customfield_10111")

    def test_a_long_value_is_truncated_at_the_documented_limit(self):
        from ingest.jira_fields import VALUE_LIMIT, _compact

        self.assertEqual(VALUE_LIMIT, 200, "the table row width is a contract")
        text = _compact("x" * (VALUE_LIMIT + 100))
        self.assertEqual(len(text), 200)
        self.assertTrue(text.endswith("\u2026"))
        # short values are shown whole, with no ellipsis
        self.assertEqual(_compact("short"), "short")

    def test_the_report_lists_null_fields_last(self):
        # a ticket's screen has many empty fields; the populated ones must lead
        # otherwise the operator scrolls past the answer.
        issue = {"key": "PROJ-1", "fields": {"customfield_10200": {"value": "Alpha"},
                                             "customfield_10300": None}}
        report = inspect(self.client([self.select_team()], issue=issue), "PROJ-1")
        rows = report["fields"]
        self.assertEqual([row["id"] for row in rows], ["customfield_10200",
                                                       "customfield_10300"])

    def test_a_team_value_shows_the_name_not_only_the_id(self):
        from ingest.jira_fields import _team_value

        name, ident = _team_value({"name": "Platform Team Alpha", "value": "xyz",
                                   "id": "00000000-0000-4000-8000-000000000001"})
        self.assertEqual(name, "Platform Team Alpha")
        self.assertEqual(ident, "00000000-0000-4000-8000-000000000001")


def _auth_cfg(**kwargs) -> Config:
    return Config(db_path=Path("/tmp/x.duckdb"), identity_path=Path("/tmp/x.json"),
                  ticket_regex=REGEX, key_shape=SHAPE, repos=[], **kwargs)


class AuthWiringTests(unittest.TestCase):
    """Which credential lands in which slot -- an operator-facing 401 otherwise."""

    def test_a_dc_token_is_a_bearer_token(self):
        cfg = _auth_cfg(jira_base_url="https://jira.example.invalid",
                        jira_auth_token="dc-pat")
        transport = client_from_config(cfg, cloud=False).transport
        self.assertEqual(transport.token, "dc-pat")
        self.assertEqual(transport.password, "")
        self.assertEqual(transport._headers()["Authorization"], "Bearer dc-pat")

    def test_a_dc_user_and_password_are_basic_auth(self):
        cfg = _auth_cfg(jira_base_url="https://jira.example.invalid",
                        jira_auth_user="jdoe", jira_auth_password="s3cret")
        transport = client_from_config(cfg, cloud=False).transport
        self.assertEqual(transport.token, "")
        self.assertEqual(transport.user, "jdoe")
        self.assertEqual(transport.password, "s3cret")
        header = transport._headers()["Authorization"]
        self.assertTrue(header.startswith("Basic "), header)

    def test_a_cloud_pat_is_a_bearer_token_and_a_cloud_token_pair_is_basic(self):
        pat = client_from_config(
            _auth_cfg(jira_cloud_base_url="https://x.atlassian.net", jira_cloud_token="pat"),
            cloud=True,
        ).transport
        self.assertEqual(pat.token, "pat")
        self.assertEqual(pat._headers()["Authorization"], "Bearer pat")
        pair = client_from_config(
            _auth_cfg(jira_cloud_base_url="https://x.atlassian.net",
                      jira_cloud_user="me@example.invalid",
                      jira_cloud_api_token="api-token"),
            cloud=True,
        ).transport
        self.assertEqual(pair.token, "")
        self.assertTrue(pair._headers()["Authorization"].startswith("Basic "))


class ProbeTests(unittest.TestCase):
    def test_it_prints_before_and_after_the_issue_work(self):
        client = _ProbeClient()
        out, _err = _run(client)
        self.assertIn("jira 9.17.5", out)
        self.assertIn("PROJ: reading board and sprints", out)
        self.assertIn("board          PROJ: 7 · 1 sprint(s)", out)
        self.assertIn("issues         PROJ: 12,345", out)
        self.assertIn("first 200", out)

    def test_it_samples_instead_of_walking_every_issue(self):
        client = _ProbeClient(total=12345, rows=5000)
        out, _err = _run(client)
        # one extra row tells us whether the sample covered the whole project
        self.assertEqual(client.consumed, PROBE_SAMPLE + 1)
        self.assertIn(f"first {PROBE_SAMPLE}", out)

    def test_an_unknown_total_reports_at_least_the_sample(self):
        client = _ProbeClient(total=None, rows=5000)
        out, _err = _run(client)
        self.assertIn(f"≥{PROBE_SAMPLE}", out)

    def test_json_keeps_stdout_machine_readable(self):
        client = _ProbeClient()
        out, err = _run(client, as_json=True)
        report = json.loads(out)          # no progress text in the JSON
        self.assertEqual(report["issues"]["PROJ"]["total"], 12345)
        self.assertEqual(report["issues"]["PROJ"]["sample"], PROBE_SAMPLE)
        self.assertIn("reading board", err)   # progress goes to stderr

    def test_the_cli_project_overrides_the_configured_list(self):
        # `--project PROJ --probe` must probe PROJ, not whatever the env says.
        client = _ProbeClient()
        out, _err = _run(client, projects=("PROJ",))
        self.assertIn("projects       PROJ", out)
        self.assertIn("issues         PROJ:", out)


class _CountTransport:
    def __init__(self, get_payload=None, post_payload=None):
        self.get_payload = get_payload or {}
        self.post_payload = post_payload or {}
        self.posted: list[tuple[str, dict]] = []

    def get(self, path, params=None):
        return self.get_payload

    def post(self, path, body=None):
        self.posted.append((path, body or {}))
        return self.post_payload


class CountTests(unittest.TestCase):
    def test_dc_uses_the_search_total(self):
        client = JiraClient(_CountTransport(get_payload={"total": 123}))
        self.assertEqual(client.count("issuetype in (Story)"), 123)

    def test_cloud_uses_approximate_count(self):
        transport = _CountTransport(post_payload={"count": 99})
        client = CloudJiraClient(transport)
        self.assertEqual(client.count("issuetype in (Story)"), 99)
        self.assertEqual(transport.posted[0][0], "/rest/api/3/search/approximate-count")
        self.assertEqual(transport.posted[0][1]["jql"], "issuetype in (Story)")
        self.assertEqual(client.requests, 1)

    def test_cloud_falls_back_to_the_legacy_total(self):
        transport = _CountTransport(get_payload={"total": 42})
        client = CloudJiraClient(transport)
        # approximate-count returns {} -> the legacy search's total is used
        self.assertEqual(client.count("x"), 42)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
