"""Unit tests for the Panopti witness chain and Merkle witness verification."""

from __future__ import annotations

from panopti.witness import WitnessChain


def test_witness_chain_records_and_seals() -> None:
    """Witness chain appends entries and updates root hash deterministically."""
    chain = WitnessChain("session-xyz")
    e1 = chain.record("agent_01", "read_file", {"path": "/app/data.txt"})
    e2 = chain.record("agent_01", "write_file", {"path": "/app/out.txt", "lines": 42})

    assert chain.length == 2
    assert e1.parent_hash == WitnessChain.GENESIS_HASH
    assert e2.parent_hash == e1.entry_hash
    assert chain.root_hash == e2.entry_hash


def test_witness_chain_verification_passes_on_unaltered_proof() -> None:
    """Unaltered witness proof validates successfully."""
    chain = WitnessChain("session-audit")
    chain.record("supervisor", "plan", {"objective": "refactor"})
    chain.record("worker", "execute", {"tool": "pytest"})

    proof = chain.export_proof()
    valid, err = WitnessChain.verify_proof(proof)

    assert valid is True
    assert err is None


def test_witness_chain_verification_catches_tampered_payload() -> None:
    """Modifying an entry's payload hash triggers cryptographic verification failure."""
    chain = WitnessChain("session-tamper")
    chain.record("agent_a", "call_api", {"endpoint": "/v1/users"})
    chain.record("agent_a", "call_api", {"endpoint": "/v1/billing"})

    proof = chain.export_proof()

    # Tamper with the payload hash of step 1
    proof["entries"][0]["payload_hash"] = "deadbeef" * 8

    valid, err = WitnessChain.verify_proof(proof)
    assert valid is False
    assert "Hash mismatch at step 1" in (err or "")


def test_witness_chain_verification_catches_tampered_root_hash() -> None:
    """Modifying the root hash triggers root verification failure."""
    chain = WitnessChain("session-root-tamper")
    chain.record("agent_b", "step_1", {})

    proof = chain.export_proof()
    proof["root_hash"] = "0" * 64

    valid, err = WitnessChain.verify_proof(proof)
    assert valid is False
    assert "Root hash mismatch" in (err or "")


def test_witness_chain_validates_genesis_empty_proof() -> None:
    """An empty proof is valid when its root hash is the genesis hash."""
    proof = WitnessChain("session-empty").export_proof()

    valid, err = WitnessChain.verify_proof(proof)

    assert valid is True
    assert err is None


def test_witness_chain_rejects_forged_empty_proof() -> None:
    """An empty proof with an arbitrary root hash must be rejected."""
    forged = {
        "version": "1.0",
        "session_id": "forged",
        "root_hash": "f" * 64,
        "entry_count": 1,
        "entries": [],
    }

    valid, err = WitnessChain.verify_proof(forged)

    assert valid is False
    assert err is not None


def test_witness_chain_rejects_forged_empty_proof_with_zero_count() -> None:
    """An empty proof still fails when the forged entry_count claims zero entries."""
    forged = {
        "version": "1.0",
        "session_id": "forged",
        "root_hash": "f" * 64,
        "entry_count": 0,
        "entries": [],
    }

    valid, err = WitnessChain.verify_proof(forged)

    assert valid is False
    assert "root hash" in (err or "").lower()


def test_witness_chain_rejects_tampered_entry_count() -> None:
    """Changing entry_count to disagree with entries must fail verification."""
    chain = WitnessChain("session-count-tamper")
    chain.record("agent", "read_file", {"path": "README.md"})

    proof = chain.export_proof()
    proof["entry_count"] = 99

    valid, err = WitnessChain.verify_proof(proof)

    assert valid is False
    assert "Entry count mismatch" in (err or "")


def test_witness_chain_rejects_malformed_proofs_without_raising() -> None:
    """Malformed proofs and entries return a failure reason instead of raising."""
    chain = WitnessChain("session-malformed")
    chain.record("agent", "read_file", {"path": "README.md"})
    valid_proof = chain.export_proof()

    bad_entry = dict(valid_proof)
    bad_entry["entries"] = ["not-a-dict"]
    non_dict_entry = WitnessChain.verify_proof(bad_entry)

    bad_list = dict(valid_proof)
    bad_list["entries"] = "not-a-list"
    non_list_entries = WitnessChain.verify_proof(bad_list)

    bad_hash = dict(valid_proof)
    bad_hash["entries"] = [dict(valid_proof["entries"][0], parent_hash=123)]
    non_string_hash = WitnessChain.verify_proof(bad_hash)

    bad_count = dict(valid_proof)
    bad_count["entry_count"] = "1"
    non_int_count = WitnessChain.verify_proof(bad_count)

    non_dict_proof = WitnessChain.verify_proof(["not", "a", "dict"])  # type: ignore[arg-type]

    for valid, err in (
        non_dict_entry,
        non_list_entries,
        non_string_hash,
        non_int_count,
        non_dict_proof,
    ):
        assert valid is False
        assert err is not None


def test_the_old_court_import_path_still_works():
    from panopti import court, witness

    assert court.WitnessChain is witness.WitnessChain
    assert court.WitnessEntry is witness.WitnessEntry
