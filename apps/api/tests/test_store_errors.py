"""When the store is busy or failing, the callers answer the way they did before the store had
its own errors: the cap says the ledger is busy, a submission is made in the same call, a status
lists no jobs, a lookup finds none, and progress reports never stop the work."""
from app.contrib import identity, jobs, staging
from app.mcp import store

OWNER = identity.Caller("user_owner", "gis@hub.test", False, "bound")


def _raises(error):
    def fail(*args, **kwargs):
        raise error("the database did not answer")
    return fail


def test_the_cap_says_the_ledger_is_busy(monkeypatch):
    monkeypatch.setattr(store, "take_slot", _raises(store.StoreBusy))
    assert staging._caps(OWNER) == (["the contribution ledger is busy — submit again in a moment"], None)


def test_a_submission_is_made_in_the_same_call_when_the_store_fails(monkeypatch):
    monkeypatch.setattr(store, "unfinished_jobs", _raises(store.StoreError))
    monkeypatch.setattr(staging, "submit", lambda kind, manifest, caller: {"status": "staged", "kind": kind})
    assert jobs.submit("raster", {"url": "https://x.test/a.tif"}, OWNER) == {"status": "staged", "kind": "raster"}


def test_a_status_lists_no_jobs_and_a_lookup_finds_none(monkeypatch):
    monkeypatch.setattr(store, "owners_jobs", _raises(store.StoreError))
    monkeypatch.setattr(store, "job", _raises(store.StoreError))
    assert jobs.working(OWNER) == [] and jobs.lookup("ab" * 8, OWNER) is None


def test_progress_reports_never_stop_the_work(monkeypatch):
    tries = []
    monkeypatch.setattr(jobs.time, "sleep", lambda seconds: None)

    def busy(ident, **cols):
        tries.append(cols)
        raise store.StoreBusy("database is locked")
    monkeypatch.setattr(store, "set_job", busy)
    jobs._finish("ab" * 8, {"status": "approved"})
    assert len(tries) == 5 and tries[0]["state"] == "done"         # five tries, then left alone
    jobs._set_step("ab" * 8, "the clip step")
    assert len(tries) == 6
