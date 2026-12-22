"""Actor pseudonyms.

Contract: downstream sees ``LaNo`` and nothing else. The mapping
(slug/email/display name -> pseudonym) lives *only* in the raw-zone identity
table, which the server never opens and git never carries.

Scheme (prd/02): first two letters of the given name + first two of the
surname, capitalised. Collisions get a deterministic numeric suffix, allocated
in first-seen order and persisted, so a person's pseudonym is stable forever.

Two sources, one table (prd/03 "Identity resolution"): a Bitbucket actor is keyed
by ``bb:<slug>`` and a Jira actor by ``jira:<username>``, and the first time one
source sees an actor the other source already knows, the two records are
*linked* when they obviously describe the same human (same e-mail address, same
e-mail local part / username as the Bitbucket slug, or the same display name).
That is what makes "the same person" consistent across a Jira assignee and a git
author. Linking only ever crosses sources, and an ambiguous match allocates a
fresh pseudonym instead of guessing.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

_SPLIT = re.compile(r"[\s._\-/@+,]+")
_NON_ALPHA = re.compile(r"[^A-Za-z]")

GIVEN_NAME, SURNAME, DISPLAY, EMAIL = "given", "surname", "display", "email"

BITBUCKET = "bb"
JIRA = "jira"
#: prd/104: a forge whose user record has neither a display name nor an email,
#: only an immutable numeric id. Keying it as a Bitbucket actor made every such
#: user the single identity ``bb:unknown``.
GITHUB = "gh"


class IdentityError(SystemExit):
    '''The identity map exists but cannot be read: refuse rather than reset.

    A torn map is not an empty one. Loading it as empty re-allocates every
    pseudonym: the same human appears under a second name forever, and two
    same-named people can swap, because allocation is first-seen order.
    Nothing downstream can tell that from a person who renamed themselves, so
    the damage is silent and permanent -- the one thing the raw zone must not
    do. ``SystemExit`` because this is an operator condition, not a crash: the
    message names the file and the two ways forward, like ``prs.json``'s.
    '''


def base_pseudonym(given: str, surname: str) -> str:
    a = _NON_ALPHA.sub("", given)[:2].capitalize() or "Xx"
    b = _NON_ALPHA.sub("", surname)[:2].capitalize() or "Xx"
    return a + b


def split_name(user: dict) -> tuple[str, str]:
    """Best-effort name split from a user record (Bitbucket or Jira).

    ``displayName`` first, then the slug/username, then the email local part.
    Single token names are duplicated (``lauri`` -> ``LaLa``) rather than
    guessed.

    A **comma** is the directory convention ``"Surname, Given"`` (the same
    person Bitbucket renders as ``"Nomme, Lauri"`` and Jira as
    ``"Lauri Nomme"``). The comma is flipped before splitting, otherwise the
    pseudonym is reversed (``NoLa`` instead of ``LaNo``) and one human becomes
    two identities -- which the analysis then counts twice.
    """
    for candidate in (
        user.get("displayName"),
        user.get("name"),
        user.get("login"),          # prd/104: a GitHub actor has only this
        str(user.get("emailAddress") or user.get("email") or "").split("@")[0],
    ):
        raw = str(candidate or "").strip()
        if not raw:
            continue
        if "," in raw:
            surname_part, _, given_part = raw.partition(",")
            given = [t for t in _SPLIT.split(given_part) if t]
            surname = [t for t in _SPLIT.split(surname_part) if t]
            if given and surname:
                return given[0], surname[-1]
        tokens = [t for t in _SPLIT.split(raw) if t]
        if len(tokens) >= 2:
            return tokens[0], tokens[-1]
        if len(tokens) == 1:
            return tokens[0], tokens[0]
    return "unknown", "actor"


def actor_key(user: dict) -> str:
    """Stable raw-zone identity key for a Bitbucket actor.

    Slug first, then the email local part (DC slugs are usually the local part),
    then the display name. This keeps "lauri.nomme", "lauri.nomme@corp" and a
    slug-less commit author pointing at one identity.
    """
    slug = str(user.get("name") or "").strip()
    email = str(user.get("emailAddress") or "").strip().lower()
    if slug:
        return f"{BITBUCKET}:" + slug
    if email:
        return f"{BITBUCKET}:" + email.split("@", 1)[0]
    return f"{BITBUCKET}:" + (str(user.get("displayName") or "").strip() or "unknown")


def github_actor_key(user: dict) -> str:
    """Stable raw-zone identity key for a GitHub-shaped actor: ``gh:<id>``.

    The numeric id is immutable and survives a rename; the login is a display
    name that can change (and an enterprise may prefix it), so it is never the
    key. The login is kept as ``name`` on the entry so the rest of the pipeline
    (which needs *some* handle for ``classify_actor``) keeps working.
    """
    ident = user.get("id")
    login = str(user.get("login") or user.get("name") or "").strip()
    if ident not in (None, ""):
        return f"{GITHUB}:{ident}"
    if login:
        return f"{GITHUB}:{login.lower()}"
    return f"{GITHUB}:unknown"


def jira_actor_key(user: dict) -> str:
    """Stable raw-zone identity key for a Jira actor.

    The username (``name`` in DC, ``accountId`` in Cloud) first, then the e-mail
    local part, then the display name, and only then the internal ``key``
    (``JIRAUSER10102``). The internal key is a poor primary identity -- it is an
    installation-local number, so a re-seeded lab renumbers it -- which is why it
    sits last. It is still far better than the alternative: a record with no
    name, no e-mail and no display name used to fall through to ``jira:unknown``,
    collapsing every such account into one person (the same shape as the
    ``bb:unknown`` merge prd/104 fixed by keying on the immutable id).
    """
    username = str(user.get("name") or user.get("accountId") or "").strip()
    email = str(user.get("emailAddress") or "").strip().lower()
    if username:
        return f"{JIRA}:" + username
    if email:
        return f"{JIRA}:" + email.split("@", 1)[0]
    display = str(user.get("displayName") or "").strip()
    if display:
        return f"{JIRA}:" + display
    key = str(user.get("key") or "").strip()
    if key:
        return f"{JIRA}:" + key
    return f"{JIRA}:unknown"


def _normalise(value: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _identity_tokens(key: str, entry: dict) -> set[str]:
    """Everything that can identify an existing entry, for cross-source linking.

    The key's own token (``bb:lauri.nomme`` -> ``lauri.nomme``), the e-mail
    address and its local part, and the normalised display name.
    """
    tokens = {key.partition(":")[2].strip().lower()}
    email = str(entry.get("email") or "").strip().lower()
    if email:
        tokens.add(email)
        tokens.add(email.split("@", 1)[0])
    display = _normalise(entry.get("display"))
    if display:
        tokens.add(display)
    name = _name_token(entry.get("display"))
    if name:
        tokens.add(name)
    # A bare number identifies nothing (prd/104): ``gh:1042``'s key token would
    # otherwise intersect any legacy numeric token and silently merge two people.
    return {token for token in tokens if token and not token.isdigit()}


def _name_token(value: object) -> str:
    """Order-independent name token: ``"Nomme, Lauri"`` == ``"Lauri Nomme"``.

    Cross-source linking used the normalised display string, so a comma-form
    name from Bitbucket ("nommelauri") never matched the same human in Jira
    ("laurinomme") and one person became two pseudonyms.
    """
    tokens = sorted(
        token.lower() for token in _SPLIT.split(str(value or "")) if token.isalpha()
    )
    return " ".join(tokens)


def _user_tokens(user: dict) -> set[str]:
    """The same tokens, computed for the actor we are resolving.

    A GitHub record carries ``login`` (and only sometimes an explicit ``email``,
    e.g. a commit author); a bare ``id`` is deliberately **not** a token, and
    ``_identity_tokens`` rejects numeric tokens for the same reason: a numeric
    token would match any other numeric key and merge two humans.
    """
    tokens: set[str] = set()
    username = str(
        user.get("name") or user.get("accountId") or user.get("login") or ""
    ).strip().lower()
    if username:
        tokens.add(username)
    email = str(user.get("emailAddress") or user.get("email") or "").strip().lower()
    if email:
        tokens.add(email)
        tokens.add(email.split("@", 1)[0])
    display = _normalise(user.get("displayName") or user.get("name"))
    if display:
        tokens.add(display)
    name = _name_token(user.get("displayName"))
    if name:
        tokens.add(name)
    return {token for token in tokens if token}


class IdentityTable:
    """Raw-zone slug/email -> pseudonym table (a local JSON file)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.entries: dict[str, dict] = {}
        self.used: dict[str, str] = {}
        self.dirty = False
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text())
            except (json.JSONDecodeError, OSError) as exc:
                raise IdentityError(
                    f"[scrape] {self.path} is not readable JSON ({exc}). It is the"
                    " identity map -- the one piece of scrape-side state that"
                    " cannot be rebuilt: a person's pseudonym is only ever"
                    " stable because this file remembers it, and loading a torn"
                    " map as empty silently re-allocates every pseudonym (the"
                    " same human under a new name, two same-named people able to"
                    " swap). Restore it from a backup, or delete it and re-scrape"
                    " with --full if splitting every actor in the store is what"
                    " you want."
                ) from exc
            if not isinstance(data, dict):
                raise IdentityError(
                    f"[scrape] {self.path} is not a JSON object: the identity map"
                    " is {slug: {pseudonym, ...}} under 'actors'."
                )
            entries = data.get("actors", {})
            if not isinstance(entries, dict):
                raise IdentityError(
                    f"[scrape] {self.path}: 'actors' is not an object (it holds"
                    f" {type(entries).__name__}). Restore it rather than letting"
                    " every actor be re-allocated."
                )
            for key, entry in entries.items():
                if not isinstance(entry, dict) or not entry.get("pseudonym"):
                    raise IdentityError(
                        f"[scrape] {self.path}: actors[{key!r}] is not an entry"
                        " with a pseudonym. Restore the file; a re-scrape cannot"
                        " reconstruct it."
                    )
            self.entries = entries
            for key, entry in self.entries.items():
                self.used[entry["pseudonym"]] = key

    # -- resolution ------------------------------------------------------
    def pseudonym(self, user: dict, source: str = BITBUCKET) -> str:
        """Pseudonym for ``user``; ``source`` is ``bb`` (default) or ``jira``.

        The exact actor key always wins. Otherwise the actor is *linked* to an
        identity from the other source when the two records obviously describe
        the same human (prd/03), and a fresh pseudonym is allocated when there
        is no such match. Linking only ever crosses sources, so a single-source
        run behaves exactly as it did before the Jira source existed -- and the
        order in which the two scrapes happen does not matter.
        """
        if source == JIRA:
            key = jira_actor_key(user)
        elif source == GITHUB:
            key = github_actor_key(user)
        else:
            key = actor_key(user)
        existing = self.entries.get(key)
        if existing:
            return existing["pseudonym"]
        linked = self._link(user, key)
        if linked is not None:
            return linked
        alias = self._unique_same_source_email(user, key)
        pseudonym = self._allocate(user, key)
        if alias is not None and alias != pseudonym:
            self.entries[key]["alias_of"] = alias
        return pseudonym

    def pseudonym_jira(self, user: dict) -> str:
        return self.pseudonym(user, source=JIRA)

    def pseudonym_github(self, user: dict) -> str:
        """prd/104: a GitHub actor, keyed ``gh:<id>`` (never the login)."""
        return self.pseudonym(user, source=GITHUB)

    def _ambiguous_emails(self) -> set[str]:
        """E-mail addresses carried by more than one existing raw key."""
        seen: dict[str, int] = {}
        for entry in self.entries.values():
            email = str(entry.get("email") or "").strip().lower()
            if email:
                seen[email] = seen.get(email, 0) + 1
        return {email for email, count in seen.items() if count > 1}

    def _link(self, user: dict, key: str) -> str | None:
        """Link ``key`` to exactly one existing identity from the other source."""
        wanted = _user_tokens(user)
        if not wanted:
            return None
        # An address carried by two raw keys is a shared mailbox, not a person:
        # it identifies neither of them. Without this, a second account behind
        # the same mailbox linked to the first one's pseudonym (and to a
        # Bitbucket actor that happened to carry it), silently merging two
        # humans -- the exact merge prd/03's "ambiguous match" rule forbids.
        ambiguous = self._ambiguous_emails()
        if ambiguous:
            local_parts = {email.split("@", 1)[0] for email in ambiguous}
            wanted = {token for token in wanted if token not in ambiguous | local_parts}
            if not wanted:
                return None
        source = key.partition(":")[0]
        matches: dict[str, str] = {}
        for other_key, entry in self.entries.items():
            if other_key.partition(":")[0] == source:
                continue
            if _identity_tokens(other_key, entry) & wanted:
                matches.setdefault(entry["pseudonym"], other_key)
        if len(matches) != 1:
            # No match: a new person. Several matches: ambiguous, so allocate a
            # fresh pseudonym rather than silently merging two humans.
            return None
        pseudonym, other_key = next(iter(matches.items()))
        self.entries[key] = {
            "pseudonym": pseudonym,
            "given": self.entries[other_key].get("given", ""),
            "surname": self.entries[other_key].get("surname", ""),
            "display": user.get("displayName") or "",
            "email": user.get("emailAddress") or "",
            "linked_to": other_key,
        }
        # The canonical key stays the first one seen, so collision suffixes are
        # still allocated against the same person.
        self.used.setdefault(pseudonym, other_key)
        self.dirty = True
        return pseudonym

    def _unique_same_source_email(self, user: dict, key: str) -> str | None:
        """The pseudonym of the one same-source key carrying this e-mail.

        Two Jira accounts that share an address are one human as far as the
        mailbox says, but a same-source link would merge two *accounts*, so the
        split stands. Recording it as ``alias_of`` is what lets the report name
        the split and an operator merge it deliberately (``ingest rekey --map
        NEW=OLD``); without it a migration doubles every person and says
        nothing.
        """
        email = str(user.get("emailAddress") or user.get("email") or "").strip().lower()
        if not email or email in self._ambiguous_emails():
            # A shared mailbox identifies nobody: it must not claim an alias
            # any more than it may link.
            return None
        source = key.partition(":")[0]
        holders = [
            entry["pseudonym"]
            for other_key, entry in self.entries.items()
            if other_key != key
            and other_key.partition(":")[0] == source
            and str(entry.get("email") or "").strip().lower() == email
        ]
        return holders[0] if len(holders) == 1 else None

    def aliases(self) -> list[tuple[str, str]]:
        """``(pseudonym, alias_of)`` -- identities that look like one person."""
        pairs = {
            (entry["pseudonym"], entry["alias_of"])
            for entry in self.entries.values()
            if entry.get("alias_of") and entry["alias_of"] != entry["pseudonym"]
        }
        return sorted(pairs)

    def _allocate(self, user: dict, key: str) -> str:
        given, surname = split_name(user)
        base = base_pseudonym(given, surname)
        pseudonym, n = base, 2
        while pseudonym in self.used and self.used[pseudonym] != key:
            pseudonym = f"{base}{n}"
            n += 1
        self.entries[key] = {
            "pseudonym": pseudonym,
            "given": given,
            "surname": surname,
            "display": user.get("displayName") or "",
            "email": user.get("emailAddress") or "",
        }
        self.used[pseudonym] = key
        self.dirty = True
        return pseudonym

    def save(self) -> None:
        """Write the map atomically (temp in the same dir + ``os.replace``).

        The map is rewritten at every checkpoint, and the scrape now refuses a
        torn one (see :class:`IdentityError`) -- so the write must never leave
        one: a killed run leaves the previous map byte for byte, not a prefix
        of the new one. The same ``tmp-<pid>`` name ``prs.json`` uses, for the
        same reason (two runs must not race on one temp file).
        """
        if not self.dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = (
            json.dumps(
                {
                    "_comment": "RAW ZONE ONLY. Maps Bitbucket + Jira identities to pseudonyms. Never served.",
                    "actors": self.entries,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
        tmp = self.path.with_name(f"{self.path.name}.tmp-{os.getpid()}")
        try:
            tmp.write_text(payload)
            os.replace(tmp, self.path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        self.dirty = False
