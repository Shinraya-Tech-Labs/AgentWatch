"""A retried append must keep the drafts that were actually written.

After a concurrent idempotency race, `Store.append()` rebuilt its retry list by
indexing `rows` with the `drafts` loop index. A draft rejected or deduplicated
earlier in the same batch shortens `rows`, so the two lists stop lining up: a
valid draft is dropped and an already-handled one is retried.
"""

from __future__ import annotations

from sqlalchemy.exc import IntegrityError

import panoptis.storage.store as store_mod
from panoptis.evidence.model import ObservationDraft, SensorRef
from panoptis.storage.store import Store


def _draft(payload, source_seq: int):
    return ObservationDraft(
        sensor=SensorRef("test", "1.0", "w-1"),
        source_kind="test",
        payload=payload,
        source_seq=source_seq,
    )


def _race(monkeypatch, times: int = 1):
    """Make the first `times` observations inserts raise the idempotency race."""
    real_insert = store_mod.insert
    state = {"left": times}

    def flaky(table, *args, **kwargs):
        if table is store_mod.s.observations and state["left"] > 0:
            state["left"] -= 1
            raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed: uq_aw3_obs_idem"))
        return real_insert(table, *args, **kwargs)

    monkeypatch.setattr(store_mod, "insert", flaky)


def _payloads(store):
    return sorted(o.payload_json for o in store.observations(tenant_id="default"))


def test_a_rejected_draft_does_not_shift_the_retry_list(tmp_path, monkeypatch):
    store = Store(f"sqlite:///{tmp_path / 'rejected.db'}")
    _race(monkeypatch)

    result = store.append([
        _draft({"v": float("nan")}, 1),
        _draft({"v": "a"}, 2),
        _draft({"v": "b"}, 3),
    ])

    assert [index for index, _ in result.rejected] == [0]
    assert _payloads(store) == ['{"v":"a"}', '{"v":"b"}']


def test_a_deduplicated_draft_does_not_shift_the_retry_list(tmp_path, monkeypatch):
    store = Store(f"sqlite:///{tmp_path / 'dedup.db'}")
    duplicate = _draft({"v": "a"}, 2)
    _race(monkeypatch)

    # The second draft is an in-batch duplicate, so `rows` is one shorter than `drafts`.
    result = store.append([duplicate, _draft({"v": "a"}, 2), _draft({"v": "b"}, 3)])

    assert len(result.duplicates) == 1
    assert _payloads(store) == ['{"v":"a"}', '{"v":"b"}']


def test_a_persistent_integrity_error_is_raised_instead_of_retried_forever(tmp_path, monkeypatch):
    store = Store(f"sqlite:///{tmp_path / 'loop.db'}")
    _race(monkeypatch, times=10_000)

    try:
        store.append([_draft({"v": "a"}, 1)])
    except IntegrityError:
        pass
    else:  # pragma: no cover - the failure this test exists for
        raise AssertionError("a persistent IntegrityError must surface, not recurse")
