"""Auto-approve is the default for now (owner's decision, 2026-10-14): every kind lands
on submit and says no human reviewed it; the human review path stays, switched off,
and every surface that describes the gate tells the truth under either setting."""

from app.config import Settings, get_settings
from app.contrib import staging


def test_auto_approve_is_on_by_default_and_review_is_one_switch_away(monkeypatch, log):
    """The field default is on; the suite runs with it off (conftest) to keep testing the
    review path; the submit text describes whichever is in force."""
    assert Settings.model_fields["grp_auto_approve"].default is True
    monkeypatch.setattr(get_settings(), "grp_auto_approve", True)
    on = staging.describe_submit()
    log("OUTPUT", on[:160])
    assert "AUTO-APPROVES" in on and "status: approved" in on
    monkeypatch.setattr(get_settings(), "grp_auto_approve", False)
    off = staging.describe_submit()
    assert "STAGED" in off and "until a reviewer decides" in off


def test_the_weights_picker_tells_the_truth_under_either_switch(monkeypatch, log):
    """Auto-approve on: the picker says a valid proposal is live at once and handles the
    'approved' reply; off: it promises review, as before."""
    from app.ui import weights_ui
    monkeypatch.setattr(get_settings(), "grp_auto_approve", True)
    on = weights_ui.html()
    assert "AUTO-APPROVES" in on and 'd.status === "approved"' in on
    assert "auto-approves" in weights_ui.payload()["note"]
    monkeypatch.setattr(get_settings(), "grp_auto_approve", False)
    assert "once a reviewer approves" in weights_ui.html()


def test_a_kind_lands_on_trust_only_when_its_row_says_so(monkeypatch):
    """A kind added without that decision waits for a reviewer, even from a holder of the role."""
    from app import authz
    from app.contrib import identity
    owner = identity.Caller("user_owner", "owner@hub.test", False, "bound")
    monkeypatch.setattr(get_settings(), "grp_auto_approve", False)
    monkeypatch.setattr(authz, "enabled", lambda: True)
    monkeypatch.setattr(authz, "check", lambda *args: True)
    undecided = {k: v for k, v in staging._KINDS["raster"].items() if k != "lands_on_trust"}
    monkeypatch.setitem(staging._KINDS, "new_kind", undecided)
    assert staging._auto_approval(owner, "raster")[0] == "trusted contributor"
    assert staging._auto_approval(owner, "new_kind") is None


def test_the_trusted_contributor_role_decides_only_with_auto_approve_off(monkeypatch):
    """Auto-approve on lands everyone's; off, the role lands its holder's contributions but not
    weights, and a store that does not answer, or no store, trusts nobody."""
    from app import authz
    from app.contrib import identity
    owner = identity.Caller("user_owner", "owner@hub.test", False, "bound")
    other = identity.Caller("user_other", "other@hub.test", False, "bound")
    monkeypatch.setattr(get_settings(), "grp_auto_approve", True)
    assert staging._auto_approval(other, "method")[0] == "GRP_AUTO_APPROVE on"
    monkeypatch.setattr(get_settings(), "grp_auto_approve", False)
    monkeypatch.setattr(authz, "enabled", lambda: True)
    monkeypatch.setattr(authz, "check", lambda user, relation, obj: (user, relation, obj) == (
        "user:user_owner", "trusted_contributor", authz.PLATFORM))
    assert staging._auto_approval(owner, "raster")[0] == "trusted contributor"
    assert staging._auto_approval(other, "raster") is None
    assert [k for k in staging._KINDS if staging._auto_approval(owner, k) is None] == [
        "weights", "amend"]          # a correction needs a layer the caller contributed

    def down(*args):
        raise authz.AuthzUnavailable("the store did not answer")
    monkeypatch.setattr(authz, "check", down)
    assert staging._auto_approval(owner, "raster") is None
    monkeypatch.setattr(authz, "check", lambda *args: True)
    monkeypatch.setattr(authz, "enabled", lambda: False)
    assert staging._auto_approval(owner, "raster") is None


def test_the_role_lands_a_correction_only_of_the_holders_own_record(monkeypatch):
    """A reviewer may correct anyone's record; holding the role too, that correction still waits
    for a second person, while the holder's correction of their own record lands."""
    from app import authz
    from app.contrib import identity
    owner = identity.Caller("user_owner", "owner@hub.test", False, "bound")
    monkeypatch.setattr(get_settings(), "grp_auto_approve", False)
    monkeypatch.setattr(authz, "enabled", lambda: True)
    monkeypatch.setattr(authz, "check", lambda *args: True)
    monkeypatch.setattr(staging, "_amend_target", lambda layer: ("raster", {}) if layer else None)
    monkeypatch.setattr(staging, "_layer_contributor",
                        lambda layer, kind: "user_owner" if layer == "mine" else "user_else")
    assert staging._auto_approval(owner, "amend", {"layer": "mine"})[0] == "trusted contributor"
    assert staging._auto_approval(owner, "amend", {"layer": "theirs"}) is None
    assert staging._auto_approval(owner, "method")[0] == "trusted contributor"
    assert staging._auto_approval(owner, "weights") is None


def test_the_submit_description_names_the_role_only_where_a_store_can_hold_it(monkeypatch):
    """With review on, the tool description and the forms name the role and its exceptions when
    an authorization store is on, say nothing of it when none is, and still fit the budget."""
    from app import authz
    from app.mcp import budget
    monkeypatch.setattr(get_settings(), "grp_auto_approve", False)
    monkeypatch.setattr(authz, "enabled", lambda: True)
    on = staging.describe_submit()
    assert "trusted_contributor role" in on and "except weights" in on
    assert len(on) <= budget.TOOL_DESCRIPTION and "trusted_contributor" in staging._review_words()
    monkeypatch.setattr(authz, "enabled", lambda: False)
    assert "trusted_contributor" not in staging.describe_submit() + staging._review_words()


def test_a_landed_reply_says_who_can_see_it(monkeypatch):
    """With the authorization store on, a landed contribution is live for those its visibility
    lets see it; with the store off, every caller sees every approved contribution."""
    from app import authz
    monkeypatch.setattr(authz, "enabled", lambda: True)
    assert staging._seen_by({"sharing": {"visibility": "public"}}) == "every caller"
    assert staging._seen_by({"sharing": {"visibility": "hub"}}) == "those who may see it (visibility hub)"
    assert staging._seen_by({"kind": "weights", "sharing": {"visibility": "private"}}) == "every caller"
    assert staging._seen_by({"kind": "amend", "manifest": {"layer": "hazard_x"},
                             "sharing": {"visibility": "private"}}) == "whoever may see hazard_x"
    monkeypatch.setattr(authz, "enabled", lambda: False)
    assert staging._seen_by({}) == "every caller"


def test_a_landed_how_to_test_drops_what_held_only_while_it_waited():
    """A landed table or feed no longer says reviewers alone get it, or that it then goes to everyone."""
    table = ("call feeds_query(dataset='t') — or filter it, e.g. feeds_query(dataset='t', params={<column>: "
             "<value>, limit: 5}); only you and reviewers get it until it is approved; then it is a platform "
             "feed for everyone")
    feed = ("call feeds_query(dataset='f'); only you and reviewers get it until it is approved; then it is a "
            "platform feed for everyone")
    assert staging._landed_how_to_test(table) == ("call feeds_query(dataset='t') — or filter it, e.g. "
                                                  "feeds_query(dataset='t', params={<column>: <value>, limit: 5})")
    assert staging._landed_how_to_test(feed) == "call feeds_query(dataset='f')"


def test_a_role_the_store_cannot_check_is_logged_and_noted_on_the_record(monkeypatch, caplog):
    """A store that does not answer, or a model without the role, trusts nobody, and says so."""
    from app import authz
    from app.contrib import identity
    owner = identity.Caller("user_owner", "owner@hub.test", False, "bound")
    monkeypatch.setattr(get_settings(), "grp_auto_approve", False)
    monkeypatch.setattr(authz, "enabled", lambda: True)

    def down(*args):
        raise authz.AuthzUnavailable("unknown relation trusted_contributor")
    monkeypatch.setattr(authz, "check", down)
    noted = {}
    monkeypatch.setattr(staging.store, "update_contribution",
                        lambda ident, fields: noted.setdefault(ident, fields))
    with caplog.at_level("WARNING", logger=staging.__name__):
        assert staging._auto_approval(owner, "raster", None, "c1") is None
    assert "unknown relation" in noted["c1"]["role_not_checked"]
    assert "trusted_contributor not checked" in caplog.text
