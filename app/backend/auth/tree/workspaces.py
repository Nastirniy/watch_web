"""Workspaces: the nodes a user may open and work in with their own permissions (pure over AuthContext: no database,
no FastAPI; the route adds names and paging).

A node is openable (can_open) when it is a node of the request's tree (an id the tree does not know is never
openable, whatever the grants at the root say) and:
  - the root: the user holds a tree grant at the root;
  - a post: post.view is in effect at it;
  - a group: scope_group.view is covered there, or the group holds an openable post or an openable group below it
    (a folder: a brigade administrator without scope_group.view still sees the brigade).
An archived node is openable only with its archive permission in effect there (post.archive at the post,
scope_group.archive covered at the group); a grant on an archived node grants nothing (AuthContext). The workspace
never widens or narrows anything: every check of a request still runs as without it.
"""
from dataclasses import dataclass
from typing import Dict, FrozenSet, Iterable, List, Optional, Set

from app.backend.auth.context import AuthContext
from app.backend.auth.tree.scope import PLAIN_GROUP, ROOT, Node, home_node
from app.backend.enums.general import Permissions


@dataclass(frozen=True)
class WorkspaceNode:
    """One openable node in a list. permissions: the tree permissions in effect there (a post: permissions_at_post
    without the system ones; a group: the root's plus group_permissions; the list never carries the root). has_children: some child of it is openable (an
    archived child counts only when the list includes archived ones)."""
    node: Node
    group_kind: Optional[str]
    is_archived: bool
    is_home: bool
    has_children: bool
    permissions: FrozenSet[str]


def _tree_root_grant(auth: AuthContext) -> bool:
    return any(grant.node == ROOT and grant.kind == "tree" and grant.permissions for grant in auth.grants)


def _post_direct(auth: AuthContext, post_id: int) -> bool:
    """A known post with post.view in effect, and post.archive too when it is archived"""
    if post_id not in auth.tree.post_group:
        return False
    if not auth.has_at_post(Permissions.POST_VIEW, post_id):
        return False
    return post_id not in auth.tree.archived_posts or auth.has_at_post(Permissions.POST_ARCHIVE, post_id)


def _archive_ok(auth: AuthContext, node: Node) -> bool:
    """Not archived, or scope_group.archive covered at the node"""
    return not auth.tree.is_archived(node) or auth.covers(Permissions.SCOPE_GROUP_ARCHIVE, node)


def _group_direct(auth: AuthContext, group_id: int) -> bool:
    node = Node.group(group_id)
    return group_id in auth.tree.group_parent and auth.covers(Permissions.SCOPE_GROUP_VIEW, node) \
        and _archive_ok(auth, node)


def _folders(auth: AuthContext, starts: Iterable[Node]) -> FrozenSet[int]:
    """The groups above the starts (archived ones only where scope_group.archive covers them)"""
    tree = auth.tree
    folders: Set[int] = set()
    for start in starts:
        for above in tree.ancestors(start):
            if above.kind == "group" and above.entity_id in tree.group_parent and _archive_ok(auth, above):
                folders.add(above.entity_id)
    return frozenset(folders)


@dataclass(frozen=True)
class _Reach:
    """Every openable post and group of the tree, computed once per request (cached on the AuthContext)"""
    posts: FrozenSet[int]
    direct_groups: FrozenSet[int]
    groups: FrozenSet[int]      # direct groups and the folders above an openable node


def _reach(auth: AuthContext) -> _Reach:
    cached = auth.workspace_sets
    if not cached:
        tree = auth.tree
        posts = frozenset(post_id for post_id in tree.post_group if _post_direct(auth, post_id))
        direct = frozenset(group_id for group_id in tree.group_parent if _group_direct(auth, group_id))
        starts = [Node.post(post_id) for post_id in posts] + [Node.group(group_id) for group_id in direct]
        cached["posts"] = posts
        cached["direct_groups"] = direct
        cached["groups"] = direct | _folders(auth, starts)
    return _Reach(cached["posts"], cached["direct_groups"], cached["groups"])


def can_open(auth: AuthContext, node: Node) -> bool:
    """The one rule: may the user open the node as a workspace. A post or a group is a lookup in the reach of the
    caller's grants, computed once per request and the same whatever the node, so an unknown id, an archived one
    and a live foreign one cost the same work (no timing tells them apart)."""
    if node.kind == "root":
        return _tree_root_grant(auth)
    reach = _reach(auth)
    if node.kind == "post":
        return node.entity_id in reach.posts
    return node.entity_id in reach.groups


def has_switcher(auth: AuthContext) -> bool:
    """The user has a choice of workspace: a tree grant at the root, or more than one node with a permission of
    their own (a post with post.view in effect, a group with scope_group.view covered; a folder group that only
    leads to an openable post is not a second choice). The web decides what to show."""
    if _tree_root_grant(auth):
        return True
    reach = _reach(auth)
    return len(reach.posts) + len(reach.direct_groups) > 1


def workspace_children(auth: AuthContext, parent: Optional[Node], *, kind: Optional[str],
                       include_archived: bool) -> List[WorkspaceNode]:
    """The openable children of parent (None or the root: the top), groups first, then posts, each by id; kind
    "group" or "post" keeps one sort of them. Archived children only with include_archived (and then only those
    can_open lets through). A post has no children."""
    tree = auth.tree
    top = parent is None or parent.kind == "root"
    if parent is not None and parent.kind == "post":
        return []
    parent_id = parent.entity_id if parent is not None and not top else None

    def under(parent_of: Optional[int]) -> bool:
        if top:
            return parent_of is None or parent_of not in tree.group_parent
        return parent_of == parent_id

    reach = _reach(auth)

    def listed(node: Node, openable: bool) -> bool:
        return openable and (include_archived or not tree.is_archived(node))

    # the groups a listed node leads to: a folder over archived nodes only is not listed without include_archived
    listed_posts = [post_id for post_id in reach.posts if listed(Node.post(post_id), True)]
    listed_direct = [group_id for group_id in reach.direct_groups if listed(Node.group(group_id), True)]
    if include_archived:
        shown_groups = reach.groups
    else:
        folders = _folders(auth, [Node.post(post_id) for post_id in listed_posts]
                           + [Node.group(group_id) for group_id in listed_direct])
        shown_groups = frozenset(group_id for group_id in folders if not tree.is_archived(Node.group(group_id)))
    shown_posts = frozenset(listed_posts)

    # which groups have a listed child, for has_children
    with_children: Dict[Optional[int], bool] = {}
    for group_id in shown_groups:
        with_children[tree.group_parent.get(group_id)] = True
    for post_id in listed_posts:
        with_children[tree.post_group.get(post_id)] = True

    home = home_node(auth.user.post_id, auth.user.home_group_id)
    group_held = auth.group_permissions()
    system_held = auth.system_permissions      # not node-bound: never a hint of one node
    nodes: List[WorkspaceNode] = []
    if kind in (None, "group"):
        for group_id in sorted(tree.group_parent):
            node = Node.group(group_id)
            if under(tree.group_parent[group_id]) and group_id in shown_groups:
                nodes.append(WorkspaceNode(
                    node=node, group_kind=tree.group_kind.get(group_id, PLAIN_GROUP),
                    is_archived=tree.is_archived(node), is_home=node == home,
                    has_children=with_children.get(group_id, False),
                    permissions=auth.root_permissions | group_held.get(group_id, frozenset())))
    if kind in (None, "post"):
        for post_id in sorted(tree.post_group):
            node = Node.post(post_id)
            if under(tree.post_group[post_id]) and post_id in shown_posts:
                nodes.append(WorkspaceNode(
                    node=node, group_kind=None, is_archived=tree.is_archived(node), is_home=node == home,
                    has_children=False, permissions=auth.permissions_at_post(post_id) - system_held))
    return nodes
