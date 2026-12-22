"""One identity map for both sources (prd/03 "Identity resolution").

A Jira assignee and a git author are the same human, and downstream must see one
pseudonym for them (prd/02). The table keys Bitbucket actors by ``bb:<slug>`` and
Jira actors by ``jira:<username>``; the first Jira sighting of a person links to
the existing Bitbucket entry when the records obviously describe the same human,
and an ambiguous match allocates a fresh pseudonym rather than merging two
people.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ingest.pseudonym import (
    JIRA,
    IdentityTable,
    actor_key,
    base_pseudonym,
    jira_actor_key,
)

LAURI_BB = {
    "name": "lauri.nomme",
    "displayName": "Lauri Nomme",
    "emailAddress": "lauri.nomme@example.invalid",
}
LAURI_JIRA = {
    "name": "lauri.nomme",
    "key": "JIRAUSER10102",
    "displayName": "Lauri Nomme",
    "emailAddress": "lauri.nomme@example.invalid",
}
CAROL_JIRA = {
    "name": "carol",
    "key": "JIRAUSER10103",
    "displayName": "Carol Osei",
    "emailAddress": "carol.osei@delivery.example",
}


class KeyTests(unittest.TestCase):
    def test_keys_are_namespaced_per_source(self):
        self.assertEqual(actor_key(LAURI_BB), "bb:lauri.nomme")
        self.assertEqual(jira_actor_key(LAURI_JIRA), "jira:lauri.nomme")
        # the installation-local numeric key is never used: it would break
        # pseudonym continuity across a re-seeded lab
        self.assertNotIn("JIRAUSER", jira_actor_key(LAURI_JIRA))

    def test_a_record_with_only_an_internal_key_keeps_its_own_identity(self):
        """Two nameless accounts must not become one person.

        A Cloud record without ``accountId``, or a Tempo/stub author, can arrive
        with no name, no e-mail and no display name. Keying all of those as
        ``jira:unknown`` merges them -- the same shape as the ``bb:unknown``
        collapse prd/104 fixed by keying on the immutable id. The installation's
        own user key is the last resort that keeps them apart.
        """
        one = jira_actor_key({"key": "JIRAUSER10102"})
        two = jira_actor_key({"key": "JIRAUSER10103"})
        self.assertEqual(one, "jira:JIRAUSER10102")
        self.assertNotEqual(one, two)
        # a named record still keys on the username: the internal key is last
        self.assertEqual(jira_actor_key(LAURI_JIRA), "jira:lauri.nomme")

    def test_a_record_with_nothing_at_all_is_the_documented_unknown(self):
        # nothing distinguishes two such records; the reducer counts the merge
        # (unidentified_actors) instead of pretending they are different people.
        self.assertEqual(
            jira_actor_key({"name": "", "displayName": "", "emailAddress": "", "key": ""}),
            "jira:unknown",
        )

    def test_email_local_part_is_the_fallback(self):
        self.assertEqual(actor_key({"emailAddress": "a.b@corp.invalid"}), "bb:a.b")
        self.assertEqual(jira_actor_key({"emailAddress": "a.b@corp.invalid"}), "jira:a.b")


class LinkingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "identity.json"
        self.table = IdentityTable(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_base_scheme_is_unchanged(self):
        self.assertEqual(base_pseudonym("lauri", "nomme"), "LaNo")
        self.assertEqual(self.table.pseudonym(LAURI_BB), "LaNo")

    def test_jira_actor_links_to_the_bitbucket_identity(self):
        bitbucket = self.table.pseudonym(LAURI_BB)
        jira = self.table.pseudonym(LAURI_JIRA, source=JIRA)
        self.assertEqual(jira, bitbucket)
        self.assertEqual(self.table.pseudonym_jira(LAURI_JIRA), "LaNo")
        entry = self.table.entries["jira:lauri.nomme"]
        self.assertEqual(entry["linked_to"], "bb:lauri.nomme")
        self.assertEqual(entry["pseudonym"], "LaNo")

    def test_link_survives_a_reload(self):
        self.table.pseudonym(LAURI_BB)
        self.table.pseudonym(LAURI_JIRA, source=JIRA)
        self.table.save()
        reloaded = IdentityTable(self.path)
        self.assertEqual(reloaded.pseudonym_jira(LAURI_JIRA), "LaNo")
        self.assertEqual(reloaded.pseudonym(LAURI_BB), "LaNo")
        # and saving again is a no-op: the link was already recorded
        reloaded.save()
        self.assertFalse(reloaded.dirty)

    def test_link_by_email_local_part(self):
        self.table.pseudonym(LAURI_BB)
        jira = {
            "name": "lnomme",  # a different username, same e-mail
            "displayName": "Lauri N",
            "emailAddress": "lauri.nomme@example.invalid",
        }
        self.assertEqual(self.table.pseudonym(jira, source=JIRA), "LaNo")

    def test_link_by_display_name(self):
        self.table.pseudonym(LAURI_BB)
        jira = {"name": "ln", "displayName": "Lauri Nomme", "emailAddress": ""}
        self.assertEqual(self.table.pseudonym(jira, source=JIRA), "LaNo")

    def test_link_is_name_order_and_comma_insensitive(self):
        # Bitbucket users.json renders "Surname, Given"; Jira renders
        # "Given Surname". With no shared username/e-mail, the name alone must
        # still link -- otherwise the human gets two pseudonyms.
        jira = {"name": "x1", "displayName": "Lauri Nomme", "emailAddress": ""}
        self.table.pseudonym(jira, source=JIRA)
        bitbucket = {
            "name": "x2",
            "displayName": "Nomme, Lauri",
            "emailAddress": "",
        }
        self.assertEqual(self.table.pseudonym(bitbucket), "LaNo")

    def test_two_nameless_but_keyed_accounts_get_two_pseudonyms(self):
        first = self.table.pseudonym({"key": "JIRAUSER10102"}, source=JIRA)
        other = self.table.pseudonym({"key": "JIRAUSER10103"}, source=JIRA)
        self.assertEqual(self.table.pseudonym({"key": "JIRAUSER10102"}, source=JIRA), first)
        self.assertNotEqual(first, other)
        self.assertEqual(
            {key for key in self.table.entries if key.startswith("jira:")},
            {"jira:JIRAUSER10102", "jira:JIRAUSER10103"},
        )

    def test_an_unknown_jira_actor_gets_its_own_pseudonym(self):
        self.table.pseudonym(LAURI_BB)
        self.assertEqual(self.table.pseudonym(CAROL_JIRA, source=JIRA), "CaOs")
        # ... and is not a Bitbucket entry
        self.assertNotIn("bb:carol", self.table.entries)
        self.assertEqual(
            {key for key in self.table.entries if key.startswith("jira:")},
            {"jira:carol"},
        )

    def test_an_ambiguous_match_allocates_instead_of_merging(self):
        # Two Bitbucket people share a display name; a Jira account that only
        # matches on that name must not be silently attached to either.
        self.table.pseudonym({"name": "a.one", "displayName": "Alex Kim"})
        self.table.pseudonym({"name": "b.two", "displayName": "Alex Kim"})
        pseudonym = self.table.pseudonym(
            {"name": "alex.kim", "displayName": "Alex Kim"}, source=JIRA
        )
        self.assertEqual(pseudonym, "AlKi3")
        self.assertNotIn("linked_to", self.table.entries["jira:alex.kim"])

    def test_jira_first_then_bitbucket_still_links(self):
        # The order of the two scrapes must not matter for the result.
        jira_first = self.table.pseudonym(CAROL_JIRA, source=JIRA)
        self.assertEqual(jira_first, "CaOs")
        bitbucket = self.table.pseudonym(
            {"name": "carol", "displayName": "Carol Osei", "emailAddress": ""}
        )
        self.assertEqual(bitbucket, "CaOs")

    def test_identity_file_never_contains_anything_but_the_mapping(self):
        self.table.pseudonym(LAURI_BB)
        self.table.pseudonym(CAROL_JIRA, source=JIRA)
        self.table.save()
        payload = json.loads(self.path.read_text())
        self.assertEqual(set(payload), {"_comment", "actors"})
        self.assertIn("RAW ZONE ONLY", payload["_comment"])


class DriftTests(unittest.TestCase):
    """One human stays one person when the source renumbers the account.

    Jira Cloud's ``accountId`` is immutable, but a DC -> Cloud migration
    replaces the DC username with a new opaque id. The store cannot link two
    accounts of the same source (that is exactly how two humans would merge),
    so the split stands -- and is recorded, not silent.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "identity.json"
        self.table = IdentityTable(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_renumbered_account_is_recorded_as_an_alias(self):
        before = self.table.pseudonym_jira(LAURI_JIRA)
        after = self.table.pseudonym_jira({
            "accountId": "5b10ac8d82e05b22cc7d4ef5",
            "displayName": "Lauri Nomme",
            "emailAddress": "lauri.nomme@example.invalid",
        })
        self.assertNotEqual(before, after)
        self.assertEqual(self.table.aliases(), [(after, before)])
        # durable: the split is still nameable on the next run
        self.table.save()
        self.assertEqual(IdentityTable(self.path).aliases(), [(after, before)])

    def test_a_changed_display_name_and_e_mail_keep_the_same_identity(self):
        before = self.table.pseudonym_jira(LAURI_JIRA)
        self.assertEqual(
            self.table.pseudonym_jira({
                "name": "lauri.nomme", "displayName": "Lauri Smith",
                "emailAddress": "lauri.smith@example.invalid",
            }),
            before,
        )
        self.assertEqual(self.table.aliases(), [])

    def test_a_shared_mailbox_never_merges_a_third_account(self):
        holder = self.table.pseudonym({
            "name": "ops.mailbox", "displayName": "Ops Mailbox",
            "emailAddress": "ops@corp.invalid",
        })
        first = self.table.pseudonym_jira({
            "name": "alice", "displayName": "Alice One",
            "emailAddress": "ops@corp.invalid",
        })
        # one-to-one: the address is still evidence, so the link holds
        self.assertEqual(first, holder)
        second = self.table.pseudonym_jira({
            "name": "bob", "displayName": "Bob Two",
            "emailAddress": "ops@corp.invalid",
        })
        self.assertNotEqual(second, holder)
        self.assertNotEqual(second, first)
        # two accounts behind one mailbox: the address claims nothing
        self.assertEqual(self.table.aliases(), [])


if __name__ == "__main__":
    unittest.main()
