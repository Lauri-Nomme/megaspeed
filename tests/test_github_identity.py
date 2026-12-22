"""prd/104 §8.1: a GitHub actor is keyed by its immutable id, never its login.

The failure this pins is not cosmetic: keyed the DC way, every GitHub user whose
record carries no display name and no email collapses into one identity
(``bb:unknown``), and keyed by login, the cross-source linker refuses to link it
at all because it only links across sources.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ingest.pseudonym import (
    GITHUB,
    IdentityTable,
    _identity_tokens,
    _user_tokens,
    github_actor_key,
)


class GithubKeyTests(unittest.TestCase):
    def test_the_key_is_the_numeric_id_and_survives_a_rename(self):
        self.assertEqual(github_actor_key({"id": 1042, "login": "AaAa"}), "gh:1042")
        self.assertEqual(github_actor_key({"id": 1042, "login": "AaAa-renamed"}), "gh:1042")

    def test_two_users_without_a_display_name_are_two_people(self):
        with tempfile.TemporaryDirectory() as tmp:
            table = IdentityTable(Path(tmp) / "identity.json")
            first = table.pseudonym_github({"id": 1, "login": "AaAa"})
            second = table.pseudonym_github({"id": 2, "login": "BbBb"})
            self.assertNotEqual(first, second)
            # and the same user is stable
            self.assertEqual(table.pseudonym_github({"id": 1, "login": "AaAa"}), first)

    def test_the_pseudonym_is_derived_from_the_login(self):
        with tempfile.TemporaryDirectory() as tmp:
            table = IdentityTable(Path(tmp) / "identity.json")
            self.assertEqual(table.pseudonym_github({"id": 7, "login": "AaAa"}), "AaAa")

    def test_a_commit_email_links_a_github_actor_to_an_existing_person(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "identity.json"
            path.write_text(json.dumps({"actors": {
                "bb:aa.bb": {
                    "pseudonym": "AaBb", "given": "Aa", "surname": "Bb",
                    "display": "Aa Bb", "email": "aa.bb@demo.invalid",
                },
            }}))
            table = IdentityTable(path)
            # No exact key yet, but the commit author email is the same address.
            pseudonym = table.pseudonym_github(
                {"id": 9, "login": "aa-bb", "email": "aa.bb@demo.invalid"}
            )
            self.assertEqual(pseudonym, "AaBb")
            self.assertEqual(table.entries["gh:9"]["linked_to"], "bb:aa.bb")

    def test_a_numeric_token_never_matches(self):
        entry = {"pseudonym": "CcDd", "display": "Cc Dd", "email": ""}
        tokens = _identity_tokens("gh:1042", entry)
        self.assertNotIn("1042", tokens)
        self.assertNotIn("1042", _user_tokens({"id": 1042, "login": ""}))
        self.assertEqual(GITHUB, "gh")


if __name__ == "__main__":
    unittest.main()
