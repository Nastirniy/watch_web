"""Workspaces (auth/tree/workspaces.py): which nodes a user may open, the list of children, the switcher. Pure: a
ScopeTree and Grants built by hand, no database."""
from dataclasses import replace
from typing import Optional

from app.backend.auth.context import AuthContext
from app.backend.auth.tree.scope import ROOT, Grant, Node, ScopeTree
from app.backend.auth.tree.workspaces import can_open, has_switcher, workspace_children
from app.backend.enums.general import Permissions
from app.backend.models.user import User

POST_VIEW = Permissions.POST_VIEW.value
POST_ARCHIVE = Permissions.POST_ARCHIVE.value
GROUP_VIEW = Permissions.SCOPE_GROUP_VIEW.value
GROUP_ARCHIVE = Permissions.SCOPE_GROUP_ARCHIVE.value
OBS_VIEW = Permissions.OBSERVATION_VIEW.value

# corps 1 > brigades 2 (posts 10, 11 ... 11 is in 3), 3; corps 4 > brigade 5 > post 12; plain group 6;
# post 14 directly in corps 1; post 13 under the root
TREE = ScopeTree(
    group_parent={1: None, 2: 1, 3: 1, 4: None, 5: 4, 6: None},
    archived_groups=frozenset(),
    post_group={10: 2, 11: 3, 12: 5, 13: None, 14: 1},
    archived_posts=frozenset(),
    group_kind={1: "corps", 2: "brigade", 3: "brigade", 4: "corps", 5: "brigade"},
)


def grant(node: Node, *permissions: str, assignment_id: int = 1) -> Grant:
    return Grant(1, "role", "Role", False, node, frozenset(permissions), assignment_id=assignment_id)


def make_auth(*grants: Grant, tree: ScopeTree = TREE, post_id: Optional[int] = None,
              home_group_id: Optional[int] = None) -> AuthContext:
    return AuthContext(user=User(post_id=post_id, home_group_id=home_group_id), grants=tuple(grants), tree=tree)


def keys(nodes) -> list:
    return [item.node.key for item in nodes]


def test_root_admin_opens_everything_and_the_top_lists_its_children():
    auth = make_auth(grant(ROOT, POST_VIEW, GROUP_VIEW, OBS_VIEW))
    assert can_open(auth, ROOT)
    assert all(can_open(auth, Node.group(g)) for g in TREE.group_parent)
    assert all(can_open(auth, Node.post(p)) for p in TREE.post_group)
    top = workspace_children(auth, None, kind=None, include_archived=False)
    assert keys(top) == ["g:1", "g:4", "g:6", "p:13"]
    assert keys(workspace_children(auth, ROOT, kind=None, include_archived=False)) == keys(top)
    assert [item.group_kind for item in top] == ["corps", "corps", "group", None]
    assert top[0].has_children and not top[2].has_children and not top[3].has_children


def test_unknown_node_is_not_openable_even_for_a_root_administrator():
    auth = make_auth(grant(ROOT, POST_VIEW, GROUP_VIEW))
    assert not can_open(auth, Node.post(999999))
    assert not can_open(auth, Node.group(999999))
    assert not can_open(auth, Node.post(10 ** 30))


def test_root_is_openable_only_with_a_tree_grant_there():
    assert not can_open(make_auth(grant(Node.group(1), POST_VIEW)), ROOT)
    assert not can_open(make_auth(grant(ROOT)), ROOT)
    system = replace(grant(ROOT, "audit.view"), kind="system")
    assert not can_open(make_auth(system), ROOT)
    assert can_open(make_auth(grant(ROOT, OBS_VIEW)), ROOT)


def test_corps_admin_opens_its_corps_brigades_and_posts_not_a_sibling_corps():
    auth = make_auth(grant(Node.group(1), POST_VIEW, GROUP_VIEW))
    for node in (Node.group(1), Node.group(2), Node.group(3), Node.post(10), Node.post(11), Node.post(14)):
        assert can_open(auth, node), node
    for node in (ROOT, Node.group(4), Node.group(5), Node.group(6), Node.post(12), Node.post(13)):
        assert not can_open(auth, node), node
    assert keys(workspace_children(auth, None, kind=None, include_archived=False)) == ["g:1"]
    assert keys(workspace_children(auth, Node.group(1), kind=None, include_archived=False)) == ["g:2", "g:3", "p:14"]
    assert keys(workspace_children(auth, Node.group(1), kind="post", include_archived=False)) == ["p:14"]
    assert keys(workspace_children(auth, Node.group(1), kind="group", include_archived=False)) == ["g:2", "g:3"]
    assert workspace_children(auth, Node.post(14), kind=None, include_archived=False) == []


def test_brigade_admin_without_group_view_sees_the_brigade_as_a_folder():
    auth = make_auth(grant(Node.group(2), POST_VIEW))
    assert can_open(auth, Node.post(10))
    assert can_open(auth, Node.group(2))
    assert can_open(auth, Node.group(1))         # a folder above an openable post
    assert not can_open(auth, Node.group(3))
    assert not can_open(auth, Node.group(4))
    assert keys(workspace_children(auth, None, kind=None, include_archived=False)) == ["g:1"]
    assert keys(workspace_children(auth, Node.group(1), kind=None, include_archived=False)) == ["g:2"]
    assert keys(workspace_children(auth, Node.group(2), kind=None, include_archived=False)) == ["p:10"]
    folder = workspace_children(auth, None, kind=None, include_archived=False)[0]
    assert folder.has_children and folder.permissions == frozenset()


def test_group_view_alone_leads_nowhere_above_a_group_without_posts_but_the_folder_rule_covers_groups():
    auth = make_auth(grant(Node.group(5), GROUP_VIEW))     # a brigade with scope_group.view, no post.view
    assert can_open(auth, Node.group(5))
    assert can_open(auth, Node.group(4))                    # the folder above an openable group
    assert not can_open(auth, Node.post(12))


def test_operator_with_one_post_has_no_switcher():
    auth = make_auth(grant(Node.post(10), POST_VIEW), post_id=10)
    assert [can_open(auth, Node.post(p)) for p in (10, 11, 12, 13)] == [True, False, False, False]
    assert not has_switcher(auth)
    assert not has_switcher(make_auth())


def test_two_posts_or_a_root_grant_give_a_switcher():
    two = make_auth(grant(Node.post(10), POST_VIEW), grant(Node.post(12), POST_VIEW, assignment_id=2))
    assert has_switcher(two)
    assert has_switcher(make_auth(grant(ROOT, OBS_VIEW)))
    assert has_switcher(make_auth(grant(Node.group(1), POST_VIEW)))
    one_group = make_auth(grant(Node.group(6), GROUP_VIEW))
    assert not has_switcher(one_group)


def test_archived_post_is_hidden_unless_included_and_post_archive_is_in_effect():
    tree = replace(TREE, archived_posts=frozenset({10}))
    plain = make_auth(grant(Node.group(2), POST_VIEW), tree=tree)
    assert not can_open(plain, Node.post(10))
    assert keys(workspace_children(plain, Node.group(2), kind=None, include_archived=True)) == []
    with_archive = make_auth(grant(Node.group(2), POST_VIEW, POST_ARCHIVE), tree=tree)
    assert can_open(with_archive, Node.post(10))
    assert keys(workspace_children(with_archive, Node.group(2), kind=None, include_archived=False)) == []
    listed = workspace_children(with_archive, Node.group(2), kind=None, include_archived=True)
    assert keys(listed) == ["p:10"] and listed[0].is_archived


def test_a_grant_on_an_archived_post_opens_nothing():
    tree = replace(TREE, archived_posts=frozenset({10}))
    auth = make_auth(grant(Node.post(10), POST_VIEW, POST_ARCHIVE), tree=tree)
    assert not can_open(auth, Node.post(10))
    assert not can_open(auth, Node.group(2))
    assert workspace_children(auth, Node.group(2), kind=None, include_archived=True) == []
    assert not has_switcher(auth)


def test_a_grant_at_an_archived_group_opens_nothing_below_it():
    tree = replace(TREE, archived_groups=frozenset({2}))
    auth = make_auth(grant(Node.group(2), POST_VIEW, GROUP_VIEW, GROUP_ARCHIVE, POST_ARCHIVE), tree=tree)
    assert not any(can_open(auth, node) for node in (Node.group(2), Node.post(10), Node.group(1)))
    assert workspace_children(auth, None, kind=None, include_archived=True) == []


def test_archived_group_needs_scope_group_archive():
    tree = replace(TREE, archived_groups=frozenset({2}))
    plain = make_auth(grant(Node.group(1), POST_VIEW, GROUP_VIEW), tree=tree)
    assert not can_open(plain, Node.group(2))
    assert can_open(plain, Node.post(10))      # the post itself is not archived: its inherited view applies
    with_archive = make_auth(grant(Node.group(1), POST_VIEW, GROUP_VIEW, GROUP_ARCHIVE), tree=tree)
    assert can_open(with_archive, Node.group(2))
    assert keys(workspace_children(plain, Node.group(1), kind="group", include_archived=True)) == ["g:3"]
    assert keys(workspace_children(with_archive, Node.group(1), kind="group", include_archived=True)) == ["g:2", "g:3"]
    assert keys(workspace_children(with_archive, Node.group(1), kind="group", include_archived=False)) == ["g:3"]


def test_permissions_of_a_post_equal_permissions_at_post_and_of_a_group_the_group_held_set():
    auth = make_auth(grant(ROOT, OBS_VIEW), grant(Node.group(1), POST_VIEW, GROUP_VIEW, assignment_id=2),
                     grant(Node.post(10), POST_ARCHIVE, assignment_id=3))
    by_key = {item.node.key: item for item in workspace_children(auth, Node.group(2), kind=None, include_archived=False)}
    assert by_key["p:10"].permissions == auth.permissions_at_post(10) == {OBS_VIEW, POST_VIEW, GROUP_VIEW, POST_ARCHIVE}
    groups = {item.node.key: item for item in workspace_children(auth, Node.group(1), kind="group",
                                                                  include_archived=False)}
    assert groups["g:2"].permissions == {OBS_VIEW, POST_VIEW, GROUP_VIEW}
    assert groups["g:2"].permissions == auth.root_permissions | auth.group_permissions()[2]


def test_is_home_marks_the_home_post_and_the_home_group():
    grants = (grant(Node.group(1), POST_VIEW, GROUP_VIEW),)
    at_post = workspace_children(make_auth(*grants, post_id=14), Node.group(1), kind=None, include_archived=False)
    assert {item.node.key: item.is_home for item in at_post} == {"g:2": False, "g:3": False, "p:14": True}
    at_group = workspace_children(make_auth(*grants, home_group_id=3), Node.group(1), kind=None, include_archived=False)
    assert {item.node.key: item.is_home for item in at_group} == {"g:2": False, "g:3": True, "p:14": False}
    no_home = workspace_children(make_auth(*grants), Node.group(1), kind=None, include_archived=False)
    assert not any(item.is_home for item in no_home)


def test_children_agree_with_can_open_for_every_parent():
    archived = replace(TREE, archived_posts=frozenset({12}), archived_groups=frozenset({3}))
    cases = [
        make_auth(grant(ROOT, POST_VIEW, GROUP_VIEW), tree=archived),
        make_auth(grant(ROOT, POST_VIEW, GROUP_VIEW, POST_ARCHIVE, GROUP_ARCHIVE), tree=archived),
        make_auth(grant(Node.group(2), POST_VIEW), grant(Node.post(12), POST_VIEW, assignment_id=2), tree=archived),
        make_auth(grant(Node.group(4), GROUP_VIEW, POST_VIEW, POST_ARCHIVE), tree=archived),
    ]
    parents: list = [None, ROOT] + [Node.group(g) for g in TREE.group_parent]
    for auth in cases:
        for include in (False, True):
            listed: set = set()
            for parent in parents:
                children = workspace_children(auth, parent, kind=None, include_archived=include)
                listed |= {item.node for item in children}
                for item in children:
                    assert can_open(auth, item.node)
            everything = [Node.group(g) for g in TREE.group_parent] + [Node.post(p) for p in TREE.post_group]
            for node in everything:
                expected = can_open(auth, node) and (include or not archived.is_archived(node))
                assert (node in listed) == expected, (node, include)


def test_has_children_follows_the_listed_children():
    tree = replace(TREE, archived_posts=frozenset({10}))
    auth = make_auth(grant(Node.group(2), POST_VIEW, POST_ARCHIVE), tree=tree)
    # its only post is archived: the brigade leads to nothing listed, so it is not listed either
    assert workspace_children(auth, Node.group(1), kind=None, include_archived=False) == []
    brigade = workspace_children(auth, Node.group(1), kind=None, include_archived=True)[0]
    assert brigade.has_children


def test_can_open_does_the_same_work_for_every_group_id(monkeypatch):
    """No timing tells an unknown id, an archived one and a live foreign one apart: the reach of the grants is
    computed once (the same walk whatever the node), and every later can_open is a lookup"""
    tree = replace(TREE, archived_groups=frozenset({6}))
    calls = []
    original_covers = AuthContext.covers
    original_at_post = AuthContext.has_at_post

    def covers(self, *args, **kwargs):
        calls.append("covers")
        return original_covers(self, *args, **kwargs)

    def at_post(self, *args, **kwargs):
        calls.append("post")
        return original_at_post(self, *args, **kwargs)

    monkeypatch.setattr(AuthContext, "covers", covers)
    monkeypatch.setattr(AuthContext, "has_at_post", at_post)
    counts = []
    for node in (Node.group(999999), Node.group(6), Node.group(4), Node.group(1), Node.group(2), Node.post(999999),
                 Node.post(10), Node.post(12)):
        auth = make_auth(grant(Node.group(1), POST_VIEW, GROUP_VIEW), tree=tree)
        calls.clear()
        can_open(auth, node)
        counts.append(len(calls))
        calls.clear()
        for again in (Node.group(3), Node.group(5), Node.group(777), Node.post(14), Node.post(13)):
            can_open(auth, again)
        assert calls == []      # a lookup after the first call
    assert len(set(counts)) == 1 and counts[0] > 0


def test_a_folder_over_archived_nodes_only_is_listed_only_with_include_archived():
    tree = replace(TREE, archived_posts=frozenset({12}))
    auth = make_auth(grant(Node.group(4), POST_VIEW, POST_ARCHIVE), tree=tree)
    assert workspace_children(auth, None, kind=None, include_archived=False) == []
    assert workspace_children(auth, Node.group(4), kind=None, include_archived=False) == []
    assert keys(workspace_children(auth, None, kind=None, include_archived=True)) == ["g:4"]
    assert keys(workspace_children(auth, Node.group(5), kind=None, include_archived=True)) == ["p:12"]
    live = make_auth(grant(Node.group(4), POST_VIEW, POST_ARCHIVE), tree=TREE)
    assert keys(workspace_children(live, None, kind=None, include_archived=False)) == ["g:4"]


def test_permissions_are_tree_permissions_only_even_where_a_system_grant_is_held():
    system = replace(grant(ROOT, "audit.view", assignment_id=2), kind="system")
    auth = make_auth(grant(Node.group(1), POST_VIEW, GROUP_VIEW), system)
    for item in workspace_children(auth, Node.group(1), kind=None, include_archived=False):
        assert "audit.view" not in item.permissions and POST_VIEW in item.permissions
