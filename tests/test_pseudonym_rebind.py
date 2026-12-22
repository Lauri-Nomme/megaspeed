"""``ingest pseudonym-rebind``: one human, one pseudonym (prd/104 §5).

The GitHub key is ``gh:{user.id}``; the pseudonym is the identity map's. This
command is the only place the two meet, and its job is to *not guess*: three
signals in order (exact e-mail, e-mail local part against a key token, a
normalised display name that exactly one entry carries), ambiguity reported and
never matched, ``--apply`` additive and idempotent, existing mappings untouched.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from ingest.__main__ import main as ingest_main
from ingest.rebind import (
    RebindError,
    canonical_key,
    match_user,
    name_token,
    rebind,
)


def _identity() -> dict:
    """The raw-zone map: one entry per known identity, keyed by source."""
    return {
        "_comment": "RAW ZONE ONLY. Maps identities to pseudonyms. Never served.",
        "actors": {
            "bb:octo.cat": {
                "pseudonym": "OcCa", "given": "Octo", "surname": "Cat",
                "display": "Octo Cat", "email": "octo.cat@corp.example",
            },
            "jira:lnomme": {
                "pseudonym": "LaNo", "given": "Lauri", "surname": "Nomme",
                "display": "Nomme, Lauri", "email": "",
            },
            "bb:sam.same": {
                "pseudonym": "SaSa", "given": "Sam", "surname": "Same",
                "display": "Sam Same", "email": "",
            },
            "jira:sam.same": {
                "pseudonym": "SaSa", "given": "Sam", "surname": "Same",
                "display": "Sam Same", "email": "",
            },
            "bb:twin.one": {
                "pseudonym": "TwOn", "given": "Twin", "surname": "One",
                "display": "Kim Twin", "email": "",
            },
            "bb:twin.two": {
                "pseudonym": "TwTw", "given": "Twin", "surname": "Two",
                "display": "Kim Twin", "email": "",
            },
        },
    }


class RebindCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.identity = self.root / "identity.json"
        self.users = self.root / "users.json"
        self.identity.write_text(json.dumps(_identity(), indent=2, sort_keys=True) + "\n")
        self.write_users([])

    def tearDown(self):
        self.tmp.cleanup()

    def write_users(self, users: list[dict]) -> None:
        self.users.write_text(json.dumps(users, indent=2) + "\n")

    def run_rebind(self, **kwargs) -> dict:
        return rebind(
            identity_path=self.identity,
            users_path=self.users,
            **kwargs,
        )

    def entries(self) -> dict:
        return json.loads(self.identity.read_text())["actors"]

    def buckets(self, report: dict) -> tuple[list[str], list[str], list[str]]:
        return (
            [row["login"] for row in report["matched"]],
            [row["login"] for row in report["ambiguous"]],
            [row["login"] for row in report["new"]],
        )


class SignalTests(RebindCase):
    def test_an_exact_email_matches_case_insensitively(self):
        self.write_users([{
            "id": 4711, "login": "octocat", "name": "Octo Cat",
            "emails": ["OCTO.CAT@corp.example"],
        }])
        report = self.run_rebind()
        self.assertEqual(self.buckets(report), (["octocat"], [], []))
        row = report["matched"][0]
        self.assertEqual((row["pseudonym"], row["signal"], row["key"]),
                         ("OcCa", "email", "bb:octo.cat"))

    def test_the_email_local_part_matches_a_key_token(self):
        self.write_users([{
            "id": 4712, "login": "lnomme", "emails": ["lnomme@corp.example"],
        }])
        report = self.run_rebind()
        row = report["matched"][0]
        self.assertEqual((row["pseudonym"], row["signal"], row["key"]),
                         ("LaNo", "key-local-part", "jira:lnomme"))

    def test_the_email_signal_wins_over_the_local_part(self):
        # octo.cat@corp matches bb:octo.cat by e-mail *and* by local part; the
        # order is what makes the report say why.
        self.write_users([{
            "id": 4713, "login": "octocat", "emails": ["octo.cat@corp.example"],
        }])
        self.assertEqual(self.run_rebind()["matched"][0]["signal"], "email")

    def test_a_unique_normalised_display_name_matches_across_name_order(self):
        self.write_users([{"id": 4714, "login": "lauri", "name": "Lauri Nomme"}])
        report = self.run_rebind()
        row = report["matched"][0]
        self.assertEqual((row["pseudonym"], row["signal"]), ("LaNo", "display-name"))

    def test_several_entries_with_one_pseudonym_are_not_ambiguous(self):
        self.write_users([{"id": 4715, "login": "samsame", "name": "Sam Same"}])
        report = self.run_rebind()
        row = report["matched"][0]
        self.assertEqual(row["pseudonym"], "SaSa")
        self.assertEqual(sorted(row["keys"]), ["bb:sam.same", "jira:sam.same"])
        self.assertEqual(report["ambiguous"], [])

    def test_two_pseudonyms_for_one_name_are_ambiguous_and_not_matched(self):
        self.write_users([{"id": 4716, "login": "kimtwin", "name": "Kim Twin"}])
        report = self.run_rebind()
        self.assertEqual(self.buckets(report), ([], ["kimtwin"], []))
        candidates = report["ambiguous"][0]["candidates"]
        self.assertEqual(len(candidates), 2)
        self.assertTrue(any("TwOn" in candidate for candidate in candidates))
        self.assertTrue(any("TwTw" in candidate for candidate in candidates))

    def test_a_noreply_address_is_never_a_link(self):
        self.write_users([{
            "id": 4717, "login": "shadow",
            "emails": ["4717+shadow@users.noreply.github.com"],
        }])
        report = self.run_rebind()
        self.assertEqual(self.buckets(report), ([], [], ["shadow"]))
        self.assertIn("noreply", report["new"][0]["reason"])

    def test_a_user_with_nothing_to_match_on_is_new(self):
        self.write_users([{"id": 4718, "login": "stranger"}])
        report = self.run_rebind()
        self.assertEqual(self.buckets(report), ([], [], ["stranger"]))
        self.assertIn("no e-mail", report["new"][0]["reason"])

    def test_a_bot_is_never_bound_to_a_person(self):
        self.write_users([
            {"id": 4719, "login": "renovate[bot]", "name": "Octo Cat",
             "emails": ["octo.cat@corp.example"]},
            {"id": 4720, "login": "ci-robot", "type": "Bot", "name": "Octo Cat"},
        ])
        report = self.run_rebind()
        self.assertEqual([row["login"] for row in report["bots"]],
                         ["renovate[bot]", "ci-robot"])
        self.assertEqual(report["matched"], [])


class ApplyTests(RebindCase):
    def setUp(self):
        super().setUp()
        self.write_users([
            {"id": 4711, "login": "octocat", "name": "Octo Cat",
             "emails": ["octo.cat@corp.example"]},
            {"id": 4714, "login": "lauri", "name": "Lauri Nomme"},
        ])

    def test_a_dry_run_writes_nothing(self):
        before = self.identity.read_bytes()
        report = self.run_rebind()
        self.assertEqual(report["counts"]["matched"], 2)
        self.assertEqual(report["written"], [])
        self.assertEqual(self.identity.read_bytes(), before)

    def test_apply_writes_gh_entries_pointing_at_the_pseudonym(self):
        report = self.run_rebind(apply=True)
        self.assertEqual(len(report["written"]), 2)
        entries = self.entries()
        self.assertEqual(entries["gh:4711"], {
            "pseudonym": "OcCa", "given": "Octo", "surname": "Cat",
            "display": "Octo Cat", "email": "octo.cat@corp.example",
            "linked_to": "bb:octo.cat",
        })
        self.assertEqual(entries["gh:4714"]["pseudonym"], "LaNo")
        self.assertEqual(entries["gh:4714"]["linked_to"], "jira:lnomme")
        # the pseudonym's own entry is untouched
        self.assertEqual(entries["bb:octo.cat"], _identity()["actors"]["bb:octo.cat"])

    def test_the_map_keeps_its_comment_and_existing_entries(self):
        self.run_rebind(apply=True)
        payload = json.loads(self.identity.read_text())
        self.assertEqual(payload["_comment"], _identity()["_comment"])
        for key, entry in _identity()["actors"].items():
            self.assertEqual(payload["actors"][key], entry)

    def test_applying_twice_is_idempotent(self):
        self.run_rebind(apply=True)
        after_first = self.identity.read_bytes()
        second = self.run_rebind(apply=True)
        self.assertEqual(second["written"], [])
        self.assertEqual(second["counts"]["written"], 0)
        self.assertEqual([row["login"] for row in second["existing"]],
                         ["octocat", "lauri"])
        self.assertEqual(self.identity.read_bytes(), after_first)

    def test_an_existing_mapping_is_never_rewritten(self):
        payload = json.loads(self.identity.read_text())
        payload["actors"]["gh:4711"] = {
            "pseudonym": "XxYy", "given": "Old", "surname": "Mapping",
            "display": "", "email": "", "linked_to": "bb:legacy",
        }
        self.identity.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        before = self.identity.read_bytes()

        report = self.run_rebind(apply=True)
        self.assertEqual([row["login"] for row in report["existing"]], ["octocat"])
        row = report["existing"][0]
        self.assertEqual(row["pseudonym"], "XxYy")
        self.assertTrue(row["mismatch"])
        self.assertEqual(self.entries()["gh:4711"], payload["actors"]["gh:4711"])
        self.assertEqual(len(report["written"]), 1, "only the unbound user is written")
        self.assertNotEqual(self.identity.read_bytes(), before)

    def test_a_second_run_writes_no_file(self):
        self.run_rebind(apply=True)
        stamp = self.identity.stat().st_mtime_ns
        self.run_rebind(apply=True)
        self.assertEqual(self.identity.stat().st_mtime_ns, stamp)

    def test_linked_to_follows_a_chain_to_the_carrier(self):
        payload = json.loads(self.identity.read_text())
        payload["actors"]["bb:octo.alias"] = {
            "pseudonym": "OcCa", "given": "Octo", "surname": "Cat",
            "display": "Octo Cat", "email": "", "linked_to": "bb:octo.cat",
        }
        self.identity.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        self.write_users([{
            "id": 4800, "login": "octo.alias", "emails": ["octo.alias@corp.example"],
        }])
        self.run_rebind(apply=True)
        entry = self.entries()["gh:4800"]
        self.assertEqual(entry["pseudonym"], "OcCa")
        self.assertEqual(entry["linked_to"], "bb:octo.cat")

    def test_a_match_that_is_not_a_pseudonym_is_not_written(self):
        # The identity map's value is a pseudonym, not a name: writing a
        # display name in its place would put a person's own name into every
        # row that resolves through the map (and fail the store's contract).
        payload = json.loads(self.identity.read_text())
        payload["actors"]["bb:octo.cat"]["pseudonym"] = "Octo Cat"
        self.identity.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        report = self.run_rebind(apply=True)
        self.assertEqual([row["id"] for row in report["written"]], ["4714"])
        self.assertNotIn("gh:4711", self.entries())
        self.assertIn("not a pseudonym shape", " ".join(report["notes"]))


class ReportTests(RebindCase):
    def test_the_markdown_report_holds_the_three_tables(self):
        self.write_users([
            {"id": 4711, "login": "octocat", "emails": ["octo.cat@corp.example"]},
            {"id": 4716, "login": "kimtwin", "name": "Kim Twin"},
            {"id": 4718, "login": "stranger", "name": "Nobody Atall"},
        ])
        out = self.root / "rebind.md"
        report = self.run_rebind(report_path=out)
        self.assertEqual(report["report_written"], str(out))
        text = out.read_text()
        self.assertIn("# pseudonym-rebind", text)
        self.assertIn("## matched", text)
        self.assertIn("## ambiguous (reported, never matched)", text)
        self.assertIn("## new (no match)", text)
        self.assertIn("| 4711", text)
        self.assertIn("kimtwin", text)
        self.assertIn("stranger", text)

    def test_a_dry_run_report_still_names_the_mode(self):
        self.write_users([{"id": 4711, "login": "octocat",
                           "emails": ["octo.cat@corp.example"]}])
        out = self.root / "dry.md"
        self.run_rebind(report_path=out)
        self.assertIn("dry run, nothing written", out.read_text())


class MatchUnitTests(unittest.TestCase):
    """``match_user`` on its own: the signals without the file plumbing."""

    def test_added_digits_are_not_normalised_away(self):
        # ``normalise`` folds case and punctuation, not the number in a login:
        # "aaaa42" is a different person from "aaaa", and a match here is the
        # one thing this command must not do.
        entries = {"bb:aaaa": {"pseudonym": "AaAa", "display": "AaAa", "email": ""}}
        self.assertFalse(
            match_user(entries, {"id": 2, "login": "aaaa42", "name": "AaAa42"})["matched"]
        )
        self.assertTrue(
            match_user(entries, {"id": 3, "login": "aaaa", "name": "AaAa"})["matched"]
        )

    def test_the_name_token_is_words_not_numbers(self):
        # Order-independence is the point; a number in the string is not a word
        # and must not become one half of a name match.
        self.assertEqual(name_token("Nomme, Lauri"), "lauri nomme")
        self.assertEqual(name_token("Nomme, 42"), "nomme")

    def test_a_value_that_is_not_an_address_is_not_an_email(self):
        # ``entry_emails`` feeds the e-mail signal, so what it lets in is what
        # can link a human. A placeholder ("n/a", "-") is not an address and
        # must never be one half of an equality.
        entries = {"bb:placeholder": {"pseudonym": "AaAa", "email": "n/a",
                                     "display": "N A"}}
        result = match_user(entries, {"id": 9, "login": "placeholder",
                                      "emails": ["n/a"]})
        self.assertFalse(result["matched"], result)

    def test_a_linked_to_chain_is_followed_to_its_carrier(self):
        entries = {
            "a": {"pseudonym": "AaAa", "linked_to": "b"},
            "b": {"pseudonym": "AaAa", "linked_to": "c"},
            "c": {"pseudonym": "AaAa"},
        }
        self.assertEqual(canonical_key(entries, "a"), "c")
        self.assertEqual(canonical_key(entries, "c"), "c")

    def test_a_linked_to_cycle_stops_instead_of_looping(self):
        # A hand-edited map can point two entries at each other. The rule is
        # "the entry the chain reaches before it closes", not "whichever entry
        # the loop happens to end on".
        entries = {
            "a": {"pseudonym": "AaAa", "linked_to": "b"},
            "b": {"pseudonym": "AaAa", "linked_to": "c"},
            "c": {"pseudonym": "AaAa", "linked_to": "a"},
        }
        self.assertEqual(canonical_key(entries, "a"), "c")

    def test_no_signal_is_no_match(self):
        entries = _identity()["actors"]
        result = match_user(entries, {"id": 1, "login": "ghost", "name": "Ghost Person"})
        self.assertFalse(result["matched"])
        self.assertIn("reason", result)

    def test_a_user_without_an_id_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            identity = root / "identity.json"
            identity.write_text(json.dumps(_identity()))
            users = root / "users.json"
            users.write_text(json.dumps([{"login": "no-id"}]))
            with self.assertRaises(RebindError):
                rebind(identity_path=identity, users_path=users)

    def test_a_missing_identity_map_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            users = root / "users.json"
            users.write_text("[]")
            with self.assertRaises(RebindError):
                rebind(identity_path=root / "nope.json", users_path=users)


class CliTests(RebindCase):
    def test_cli_routes_pseudonym_rebind(self):
        self.write_users([
            {"id": 4711, "login": "octocat", "emails": ["octo.cat@corp.example"]},
            {"id": 4716, "login": "kimtwin", "name": "Kim Twin"},
        ])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ingest_main([
                "pseudonym-rebind", "--identity", str(self.identity),
                "--users", str(self.users),
            ])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("matched 1 · ambiguous 1", text)
        self.assertIn("nothing written", text)
        self.assertNotIn("gh:4711", self.identity.read_text())

    def test_cli_apply_exits_0_and_writes(self):
        self.write_users([{"id": 4711, "login": "octocat",
                           "emails": ["octo.cat@corp.example"]}])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ingest_main([
                "pseudonym-rebind", "--identity", str(self.identity),
                "--users", str(self.users), "--apply",
                "--report", str(self.root / "r.md"),
            ])
        self.assertEqual(code, 0)
        self.assertIn("gh:4711", self.identity.read_text())
        self.assertIn("1 gh: entr", out.getvalue())
        self.assertTrue((self.root / "r.md").is_file())


if __name__ == "__main__":
    unittest.main()


class AmbiguityTests(RebindCase):
    """Two shapes a file can hold that are *not* a match (prd/104 §5).

    Both used to be applied silently: a duplicate ``id`` made the second user
    vanish (first wins), and two ids sharing an address were bound to one
    pseudonym, which makes two people's reviews read as one person's.
    """

    def test_two_github_ids_sharing_an_email_are_ambiguous_not_bound(self):
        identity = _identity()
        identity["actors"]["bb:kim"] = {
            "pseudonym": "KiKi", "display": "Kim Shared", "email": "kim@corp.example",
        }
        self.identity.write_text(json.dumps(identity, indent=2) + "\n")
        self.write_users([
            {"id": 9001, "login": "kim.a", "emails": ["kim@corp.example"]},
            {"id": 9002, "login": "kim.b", "emails": ["kim@corp.example"]},
        ])
        report = self.run_rebind(apply=True)
        self.assertEqual(report["counts"]["matched"], 0)
        self.assertEqual(report["counts"]["ambiguous"], 2)
        self.assertEqual(sorted(row["id"] for row in report["ambiguous"]), ["9001", "9002"])
        for row in report["ambiguous"]:
            self.assertIn("one pseudonym", row["reason"])
            self.assertEqual(len(row["candidates"]), 2)
        self.assertNotIn("gh:9001", self.entries())
        self.assertNotIn("gh:9002", self.entries())

    def test_a_duplicate_id_is_ambiguous_instead_of_first_wins(self):
        self.write_users([
            {"id": 4711, "login": "octocat", "emails": ["octo.cat@corp.example"]},
            {"id": "4711", "login": "imposter", "emails": ["octo.cat@corp.example"]},
        ])
        report = self.run_rebind(apply=True)
        self.assertEqual(report["counts"]["matched"], 0)
        self.assertEqual(report["counts"]["ambiguous"], 2)
        self.assertEqual({row["reason"] for row in report["ambiguous"]},
                         {"duplicate id 4711 in the users file"})
        self.assertNotIn("gh:4711", self.entries())

    def test_one_unambiguous_user_beside_an_ambiguous_pair_is_still_written(self):
        self.write_users([
            {"id": 4711, "login": "octocat", "emails": ["octo.cat@corp.example"]},
            {"id": 5001, "login": "lovelace", "name": "Lauri Nomme",
             "emails": ["lauri@corp.example"]},
            {"id": 5002, "login": "same.sam", "name": "Sam Same"},
            {"id": 5003, "login": "sam.same", "name": "Sam Same"},
        ])
        report = self.run_rebind(apply=True)
        # Octocat and Lovelace match one entry each; the two "Sam Same" users
        # resolve to one pseudonym (a shared display name) and are reported.
        self.assertEqual(
            [row["login"] for row in report["matched"]], ["octocat", "lovelace"]
        )
        self.assertEqual(sorted(row["login"] for row in report["ambiguous"]),
                         ["sam.same", "same.sam"])
        self.assertIn("gh:5001", self.entries())
        self.assertNotIn("gh:5002", self.entries())
