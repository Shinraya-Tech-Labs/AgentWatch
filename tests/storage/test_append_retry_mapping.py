"""A retried append must keep the drafts it actually wrote.

After a concurrent idempotency race, `Store.append()` rebuilt its retry list by indexing
`rows` with the `drafts` loop index. A draft rejected or deduplicated earlier in the same
batch shortens `rows`, so the two lists stop lining up: a valid draft is dropped and an
already-handled one is retried. These tests pin the mapping, the counts and the boundary
between the retryable race and every other integrity error.
"""

from __future__ import annotations

import threading

from sqlalchemy.exc import IntegrityError

import panoptis.storage.store as store_mod
from panoptis.evidence.model import ObservationDraft, SensorRef
from panoptis.evidence.redaction import PayloadPolicy
from panoptis.storage.store import Store

PII_POLICY = PayloadPolicy(redact_pii=True)


def _draft(payload, source_seq: int):
    return ObservationDraft(
        sensor=SensorRef("test", "1.0", "w-1"),
        source_kind="test",
        payload=payload,
        source_seq=source_seq,
    )


def _race(monkeypatch, message: str = "UNIQUE constraint failed: uq_aw3_obs_idem", times: int = 1):
    """Make the next `times` observations inserts fail with this integrity error."""
    real_insert = store_mod.insert
    state = {"left": times, "calls": 0}

    def flaky(table, *args, **kwargs):
        if table is store_mod.s.observations:
            state["calls"] += 1
            if state["left"] > 0:
                state["left"] -= 1
                raise IntegrityError("INSERT", {}, Exception(message))
        return real_insert(table, *args, **kwargs)

    monkeypatch.setattr(store_mod, "insert", flaky)
    return state


def _payloads(store):
    return sorted(o.payload_json for o in store.observations(tenant_id="default"))


def test_a_rejected_draft_does_not_shift_the_retry_list(tmp_path, monkeypatch):
    store = Store(f"sqlite:///{tmp_path / 'rejected.db'}")
    _race(monkeypatch)

    result = store.append(
        [
            _draft({"v": float("nan")}, 1),
            _draft({"v": "a"}, 2),
            _draft({"v": "b"}, 3),
        ]
    )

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


def test_redaction_is_counted_once_when_the_insert_races(tmp_path, monkeypatch):
    store = Store(f"sqlite:///{tmp_path / 'redacted.db'}")
    _race(monkeypatch)

    result = store.append(
        [_draft({"email": "a@b.com"}, 1), _draft({"v": "x"}, 2)], policy=PII_POLICY
    )

    assert len(result.accepted) == 2
    assert result.redacted == 1


def test_the_race_is_retried_once_and_no_more(tmp_path, monkeypatch):
    store = Store(f"sqlite:///{tmp_path / 'cap.db'}")
    state = _race(monkeypatch, times=10_000)

    try:
        store.append([_draft({"v": "a"}, 1)])
    except IntegrityError:
        pass
    else:  # pragma: no cover - the failure this test exists for
        raise AssertionError("a persistent idempotency conflict must surface")
    assert state["calls"] == 2, "one attempt plus exactly one retry"


def test_a_non_idempotency_integrity_error_is_not_retried(tmp_path, monkeypatch):
    store = Store(f"sqlite:///{tmp_path / 'other.db'}")
    state = _race(monkeypatch, message="UNIQUE constraint failed: uq_aw3_declared", times=10_000)

    try:
        store.append([_draft({"v": "a"}, 1)])
    except IntegrityError:
        pass
    else:  # pragma: no cover
        raise AssertionError("a declared-id conflict must surface")
    assert state["calls"] == 1, "only the idempotency race is retried"


def test_two_writers_appending_overlapping_drafts_store_each_one_once(tmp_path):
    url = f"sqlite:///{tmp_path / 'writers.db'}"
    first, second = Store(url), Store(url)
    left = [_draft({"v": f"n{i}"}, i) for i in range(10)]
    right = [_draft({"v": f"n{i}"}, i) for i in range(5, 15)]

    results = {}

    def run(name, store, drafts):
        results[name] = store.append(drafts)

    threads = [
        threading.Thread(target=run, args=("left", first, left)),
        threading.Thread(target=run, args=("right", second, right)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    stored = _payloads(first)
    assert len(stored) == 15, f"every draft must land once, got {len(stored)}"
    assert len(set(stored)) == 15
    accepted = len(results["left"].accepted) + len(results["right"].accepted)
    duplicates = len(results["left"].duplicates) + len(results["right"].duplicates)
    assert accepted == 15
    assert accepted + duplicates == 20, "every draft is either stored or a duplicate"
