"""Document rights from Microsoft 365 item permissions.

The permissions of a drive item (``GET /drives/{id}/items/{id}/permissions``)
list every grant that lets someone read it, inherited ones included: the site's
SharePoint groups, Entra groups, single persons and sharing links. They are
reduced here to what the payload can express — persons and identity provider
groups — and, like the Nextcloud rights provider, the reduction fails closed:

- Persons are named by their e-mail address (user principal name), lower
  case. That is what the identity provider must use as the user name, or the
  consumer must compare it with.
- Entra groups are named by their object id and SharePoint groups as
  ``sharepoint:<name>``; ``group_map`` translates both into identity provider
  groups. A document that any unmapped group may read is readable by nobody,
  and the run says which group to map.
- Grants that name nobody in particular (anonymous and organisation-wide
  links, "everyone" claims, guests without an address) grant nothing in
  search and are reported.

A person or group that is dropped only ever narrows the rights; nothing here
widens them.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

# SharePoint names Entra groups in claims: c:0o.c|federateddirectoryclaimprovider|<id>
# for a Microsoft 365 group (with _o for its owners) and c:0t.c|tenant|<id> for a
# security group.
_GROUP_CLAIM = re.compile(
    r"\|(?:federateddirectoryclaimprovider|tenant)\|([0-9a-fA-F-]{36}(?:_o)?)$"
)
_EVERYONE_CLAIM = re.compile(r"^c:0(\(\.s\|true|-\.f\|rolemanager\|spo-grid-all-users)")

SHAREPOINT_GROUP_PREFIX = "sharepoint:"


@dataclass
class RawGrant:
    """The grants of one item, before ``group_map`` is applied."""

    users: list[str] = field(default_factory=list)
    groups: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, list[str]]:
        return {
            "users": sorted(set(self.users)),
            "groups": sorted(set(self.groups)),
            "notes": sorted(set(self.notes)),
        }


def _mail_of(identity: Mapping[str, Any]) -> str:
    email = identity.get("email")
    if isinstance(email, str) and "@" in email:
        return email.strip().lower()
    login = identity.get("loginName")
    if isinstance(login, str) and "@" in login:
        return login.rsplit("|", 1)[-1].strip().lower()
    return ""


def _identity_grants(identity_set: Mapping[str, Any], grant: RawGrant) -> None:
    group = identity_set.get("group")
    if isinstance(group, Mapping) and isinstance(group.get("id"), str):
        grant.groups.append(group["id"].lower())
        return
    site_group = identity_set.get("siteGroup")
    if isinstance(site_group, Mapping):
        name = site_group.get("displayName") or site_group.get("loginName") or ""
        if name:
            grant.groups.append(SHAREPOINT_GROUP_PREFIX + str(name))
        return
    for key in ("siteUser", "user"):
        person = identity_set.get(key)
        if not isinstance(person, Mapping):
            continue
        login = str(person.get("loginName") or "")
        claim = _GROUP_CLAIM.search(login)
        if claim is not None:
            grant.groups.append(claim.group(1).lower())
            return
        if _EVERYONE_CLAIM.match(login):
            grant.notes.append(f"'{person.get('displayName') or login}' grants nothing in search")
            return
        mail = _mail_of(person)
        if mail:
            grant.users.append(mail)
            return
    for key in ("siteUser", "user"):
        person = identity_set.get(key)
        if isinstance(person, Mapping):
            grant.notes.append(
                f"person '{person.get('displayName') or person.get('id') or '?'}' has no "
                "e-mail address and is not granted"
            )
            return
    # An application grant (the reading app itself, for example) names no reader.


def parse_permissions(permissions: Iterable[Mapping[str, Any]]) -> RawGrant:
    """Who may read an item, from the value list of its permissions."""
    grant = RawGrant()
    for permission in permissions:
        if not permission.get("roles"):
            continue
        link = permission.get("link")
        if isinstance(link, Mapping):
            scope = link.get("scope")
            if scope in ("anonymous", "organization"):
                grant.notes.append(f"{scope} sharing link grants nothing in search")
                continue
            # A link for specific people grants exactly them.
            for identity_set in permission.get("grantedToIdentitiesV2") or []:
                if isinstance(identity_set, Mapping):
                    _identity_grants(identity_set, grant)
            granted = permission.get("grantedToV2")
            if isinstance(granted, Mapping):
                _identity_grants(granted, grant)
            continue
        granted = permission.get("grantedToV2")
        if isinstance(granted, Mapping):
            _identity_grants(granted, grant)
        for identity_set in permission.get("grantedToIdentitiesV2") or []:
            if isinstance(identity_set, Mapping):
                _identity_grants(identity_set, grant)
    return grant


@dataclass
class MappedRights:
    """The access fields of every document, and what the mapping could not express."""

    access: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    unmapped_groups: list[str] = field(default_factory=list)


def map_rights(
    raw_by_key: Mapping[str, Mapping[str, Any] | None],
    group_map: Mapping[str, str],
) -> MappedRights:
    """Translate the raw grants of each document with ``group_map``.

    ``raw_by_key`` maps a document key to the stored :class:`RawGrant` dict, or
    None when its permissions were never read (readable by nobody). Entra
    object ids compare case-insensitively, SharePoint group names exactly.
    """
    lowered = {
        key if key.startswith(SHAREPOINT_GROUP_PREFIX) else key.lower(): value
        for key, value in group_map.items()
    }
    result = MappedRights()
    unmapped_count: dict[str, int] = {}
    notes: dict[str, int] = {}
    unread = 0
    for key, raw in raw_by_key.items():
        if raw is None:
            unread += 1
            result.access[key] = {"acl_users": [], "acl_groups": []}
            continue
        groups = [str(group) for group in raw.get("groups", [])]
        missing = sorted({group for group in groups if group not in lowered})
        for note in raw.get("notes", []):
            notes[str(note)] = notes.get(str(note), 0) + 1
        if missing:
            for group in missing:
                unmapped_count[group] = unmapped_count.get(group, 0) + 1
            result.access[key] = {"acl_users": [], "acl_groups": []}
            continue
        result.access[key] = {
            "acl_users": sorted({str(user) for user in raw.get("users", [])}),
            "acl_groups": sorted({lowered[group] for group in groups}),
        }
    for group in sorted(unmapped_count):
        result.warnings.append(
            f"group '{group}' may read {unmapped_count[group]} document(s) but is not in "
            "group_map; they are readable by nobody until it is mapped"
        )
    for note in sorted(notes):
        result.warnings.append(f"{note} ({notes[note]} document(s))")
    if unread:
        result.warnings.append(
            f"the permissions of {unread} document(s) were never read; they are readable by "
            "nobody"
        )
    result.unmapped_groups = sorted(unmapped_count)
    return result
