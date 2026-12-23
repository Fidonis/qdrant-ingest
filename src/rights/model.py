"""Derived document rights: who may read which folder, as a run computed it.

A rights provider reads the permissions of the source system and turns them
into the same shape ``acl_rules`` has: rights for the source root and rules per
folder (or file), where the rule with the longest matching prefix applies. The
fields written to Qdrant and their hash are exactly those of static rules, so
the existing ``rights_sha`` path rewrites changed rights without re-embedding.

The derivation fails closed. Whatever cannot be expressed as persons and
groups of the identity provider narrows the rights instead of widening them,
and is reported as a run warning.
"""

import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

READ = 1  # Nextcloud's read permission bit, for shares and group folders alike

SHARE_USER = 0
SHARE_GROUP = 1
_SHARE_KINDS = {
    3: "public link",
    4: "e-mail",
    6: "federated",
    7: "team",
    10: "talk room",
    12: "deck",
    15: "science mesh",
}


@dataclass(frozen=True)
class Grant:
    """Persons and groups, as the identity provider names them."""

    users: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()

    @classmethod
    def of(cls, users: Iterable[str], groups: Iterable[str]) -> "Grant":
        return cls(tuple(sorted(set(users))), tuple(sorted(set(groups))))

    def as_dict(self) -> dict[str, list[str]]:
        return {"users": list(self.users), "groups": list(self.groups)}


NOBODY = Grant()


@dataclass(frozen=True)
class GroupFolder:
    """A Nextcloud group folder as the admin API lists it."""

    mount_point: str
    # Nextcloud group -> permission bits of the folder for that group.
    groups: Mapping[str, int]
    acl: bool = False
    # With advanced permissions, start every mapping without any permission.
    acl_default_no_permission: bool = False
    # Teams (circles) with access; they have no identity provider counterpart.
    circles: tuple[str, ...] = ()
    # False when advanced permissions are on but their rules were not readable.
    acl_readable: bool = True


@dataclass(frozen=True)
class AclEntry:
    """One advanced-permission rule of a group folder path."""

    mapping_type: str  # user, group, circle
    mapping_id: str
    mask: int
    permissions: int


@dataclass(frozen=True)
class Share:
    path: str  # relative to the reading user's files
    share_type: int
    share_with: str
    permissions: int


@dataclass
class DerivedRights:
    """The rights of one job's files, as one run derived them."""

    root: Grant
    rules: dict[str, Grant] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    # Every Nextcloud group that grants reading somewhere below the root, and
    # those of them group_map does not translate.
    nextcloud_groups: list[str] = field(default_factory=list)
    unmapped_groups: list[str] = field(default_factory=list)

    def grant_for(self, rel_path: str) -> Grant:
        path = unicodedata.normalize("NFC", rel_path)
        best, best_len = self.root, -1
        for prefix, grant in self.rules.items():
            if (path == prefix or path.startswith(prefix + "/")) and len(prefix) > best_len:
                best, best_len = grant, len(prefix)
        return best

    def access_payload(self, acl_tags: list[str], rel_path: str) -> dict[str, list[str]]:
        """The access fields of a file, in the form ``TargetConfig.access_payload`` has.

        Both lists are always written, empty included: a provider job has
        rights, and an empty list means nobody.
        """
        payload: dict[str, list[str]] = {}
        if acl_tags:
            payload["acl_tags"] = list(acl_tags)
        grant = self.grant_for(rel_path)
        payload["acl_users"] = list(grant.users)
        payload["acl_groups"] = list(grant.groups)
        return payload

    def as_dict(self) -> dict[str, Any]:
        return {
            "root": self.root.as_dict(),
            "folders": [
                {"prefix": prefix, **self.rules[prefix].as_dict()} for prefix in sorted(self.rules)
            ],
            "warnings": list(self.warnings),
            "nextcloud_groups": list(self.nextcloud_groups),
            "unmapped_groups": list(self.unmapped_groups),
        }


def _norm(path: str) -> str:
    return unicodedata.normalize("NFC", path.strip("/"))


def _is_at_or_below(path: str, ancestor: str) -> bool:
    return ancestor == "" or path == ancestor or path.startswith(ancestor + "/")


def _chain(start: str, end: str) -> list[str]:
    """``start`` and every folder from it down to ``end`` (which lies below it)."""
    levels = [start]
    rest = end[len(start) :].strip("/") if start else end
    current = start
    for segment in rest.split("/") if rest else []:
        current = f"{current}/{segment}" if current else segment
        levels.append(current)
    return levels


class _Warnings:
    def __init__(self) -> None:
        self.items: list[str] = []

    def add(self, message: str) -> None:
        if message not in self.items:
            self.items.append(message)


def _folder_groups(
    folder: GroupFolder, path: str, acl_rules: Mapping[str, list[AclEntry]], warn: _Warnings
) -> set[str]:
    """Nextcloud groups that may read ``path`` inside ``folder``.

    Advanced permissions are evaluated per level, as Nextcloud does: the rules
    of one level are merged with allow winning, and a level applies on top of
    its parent. A level that denies reading to any mapping keeps only the
    groups it explicitly allows: a person may belong to the denied mapping and
    to an inherited group at once, and the payload cannot tell. That is
    narrower than Nextcloud in some cases, never wider.
    """
    entitled = {group for group, perms in folder.groups.items() if perms & READ}
    for circle in folder.circles:
        warn.add(
            f"group folder '{folder.mount_point}': team '{circle}' has no identity "
            "provider group and is not granted"
        )
    if not folder.acl:
        return entitled
    if not folder.acl_readable:
        warn.add(
            f"group folder '{folder.mount_point}' uses advanced permissions that the "
            "service user may not read (it needs to manage them); the folder is "
            "readable by nobody"
        )
        return set()
    readable = set() if folder.acl_default_no_permission else set(entitled)
    for level in _chain(_norm(folder.mount_point), path):
        entries = [entry for entry in acl_rules.get(level, []) if entry.mask & READ]
        if not entries:
            continue
        allowed = {
            entry.mapping_id
            for entry in entries
            if entry.permissions & READ and entry.mapping_type == "group"
        } & entitled
        denies = [entry for entry in entries if not entry.permissions & READ]
        if denies:
            dropped = readable - allowed - {
                entry.mapping_id for entry in denies if entry.mapping_type == "group"
            }
            if dropped:
                warn.add(
                    f"'{level}' denies reading to "
                    + ", ".join(sorted(f"{e.mapping_type} '{e.mapping_id}'" for e in denies))
                    + "; the groups "
                    + ", ".join(sorted(dropped))
                    + " lose it there too, since their members may be among them"
                )
            readable = allowed
        else:
            readable |= allowed
        for entry in entries:
            if entry.permissions & READ and entry.mapping_type != "group":
                warn.add(
                    f"'{level}' allows reading to {entry.mapping_type} "
                    f"'{entry.mapping_id}', which is not granted"
                )
    return readable


def derive_rights(
    *,
    root: str,
    folders: Iterable[GroupFolder],
    acl_rules: Mapping[str, list[AclEntry]],
    shares: Iterable[Share],
    group_map: Mapping[str, str],
    base: Grant,
) -> DerivedRights:
    """Rights per folder below ``root``, every path relative to the user's files.

    - Inside a group folder, the groups the folder grants reading to, narrowed
      by its advanced permissions. Outside one, ``base`` (the job-wide
      ``acl_users``/``acl_groups``; empty means nobody).
    - Plus the persons and groups a user or group share grants reading to, on
      the path or a folder above it. Other shares (links, e-mail, federated,
      teams) grant nothing here.
    - Nextcloud groups are translated with ``group_map``. A path whose rights
      involve a group missing from it is readable by nobody.
    """
    root = _norm(root)
    folder_list = [folder for folder in folders]
    mounts = {_norm(folder.mount_point): folder for folder in folder_list}
    share_list = [
        Share(_norm(share.path), share.share_type, share.share_with, share.permissions)
        for share in shares
    ]
    rules_by_path = {_norm(path): entries for path, entries in acl_rules.items()}
    warn = _Warnings()
    seen_groups: set[str] = set()

    for share in share_list:
        kind = _SHARE_KINDS.get(share.share_type)
        if kind is not None and _is_at_or_below(share.path, root):
            warn.add(f"{kind} share of '{share.path}' grants nothing in search")

    interesting = {root}
    interesting |= {path for path in mounts if _is_at_or_below(path, root)}
    interesting |= {path for path in rules_by_path if _is_at_or_below(path, root)}
    interesting |= {share.path for share in share_list if _is_at_or_below(share.path, root)}

    def grant_at(path: str) -> Grant:
        # Group folders can be mounted inside one another; the innermost one holds
        # the path and is evaluated on its own.
        mount = max(
            (mount for mount in mounts if mount and _is_at_or_below(path, mount)),
            key=len,
            default=None,
        )
        folder = mounts[mount] if mount is not None else None
        users: set[str] = set()
        nc_groups: set[str] = set()
        idp_groups: set[str] = set()
        if folder is not None:
            nc_groups |= _folder_groups(folder, path, rules_by_path, warn)
        else:
            users |= set(base.users)
            idp_groups |= set(base.groups)
        for share in share_list:
            if not share.permissions & READ or not _is_at_or_below(path, share.path):
                continue
            # A mounted group folder is a storage of its own: a share of a folder
            # above its mount point does not carry its contents.
            if mount is not None and not _is_at_or_below(share.path, mount):
                continue
            if share.share_type == SHARE_USER:
                users.add(share.share_with)
            elif share.share_type == SHARE_GROUP:
                nc_groups.add(share.share_with)
        seen_groups.update(nc_groups)
        unmapped = sorted(group for group in nc_groups if group not in group_map)
        if unmapped:
            warn.add(
                f"'{path or '/'}' is readable by the unmapped Nextcloud group(s) "
                + ", ".join(unmapped)
                + "; it is readable by nobody until they are mapped"
            )
            return NOBODY
        return Grant.of(users, idp_groups | {group_map[group] for group in nc_groups})

    result = DerivedRights(root=grant_at(root))
    for path in sorted(interesting - {root}):
        relative = path[len(root) :].strip("/") if root else path
        result.rules[relative] = grant_at(path)
    result.warnings = warn.items
    result.nextcloud_groups = sorted(seen_groups)
    result.unmapped_groups = sorted(group for group in seen_groups if group not in group_map)
    return result
