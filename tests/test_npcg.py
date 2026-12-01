"""Self-test suite for the NPCG lease desk.

Covers the confirmed-height freeze, within-range pending intake, rent
attribution across transfers, early-termination refunds, and exactly-once
claiming.  Run with:  python -m pytest -q
"""

import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as npcg  # noqa: E402


@pytest.fixture()
def client():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    os.unlink(tmp.name)
    application = npcg.create_app(tmp.name)
    application.config.update(TESTING=True)
    yield application.test_client()
    try:
        os.unlink(tmp.name)
    except OSError:
        pass


def api(client, method, path, **json_body):
    r = getattr(client, method)(path, json=json_body or None)
    return r.status_code, r.get_json()


# --------------------------------------------------------------------------

def test_seed_state(client):
    status, data = api(client, "get", "/api/state")
    assert status == 200
    assert data["lease"]["rent_per_block"] == npcg.RENT_PER_BLOCK
    assert data["confirmed_height"] == 0
    assert data["settled"]["holder"] == npcg.INITIAL_HOLDER


def test_transfer_requires_non_decreasing_and_above_confirmed(client):
    status, data = api(client, "post", "/api/transfer", block_no=10, new_holder="a")
    assert status == 200, data
    status, data = api(client, "post", "/api/transfer", block_no=5, new_holder="b")
    assert status == 400
    assert "regression" in data["error"]


def test_confirmed_blocks_frozen(client):
    api(client, "post", "/api/transfer", block_no=10, new_holder="a")
    status, _ = api(client, "post", "/api/confirm", height=12)
    assert status == 200
    status, data = api(client, "post", "/api/transfer", block_no=11, new_holder="b")
    assert status == 400
    assert "confirmed" in data["error"]


def test_rent_goes_to_holder_at_block_end(client):
    # Transfer at block 10 -> new holder earns block 10 onwards.
    api(client, "post", "/api/transfer", block_no=10, new_holder="alice")
    api(client, "post", "/api/transfer", block_no=20, new_holder="bob")
    api(client, "post", "/api/confirm", height=30)

    status, data = api(client, "get", "/api/rent?address=holder-zhou")
    assert status == 200
    assert data["total"] == 9 * npcg.RENT_PER_BLOCK  # blocks 1..9

    status, data = api(client, "get", "/api/rent?address=alice")
    assert data["total"] == 10 * npcg.RENT_PER_BLOCK  # blocks 10..19

    status, data = api(client, "get", "/api/rent?address=bob")
    assert data["total"] == 11 * npcg.RENT_PER_BLOCK  # blocks 20..30


def test_same_block_multiple_transfers_last_wins_rent(client):
    api(client, "post", "/api/transfer", block_no=5, new_holder="alice")
    api(client, "post", "/api/transfer", block_no=5, new_holder="bob")
    api(client, "post", "/api/confirm", height=5)

    _, data = api(client, "get", "/api/rent?address=holder-zhou")
    assert data["total"] == 4 * npcg.RENT_PER_BLOCK
    _, data = api(client, "get", "/api/rent?address=alice")
    assert data["total"] == 0
    _, data = api(client, "get", "/api/rent?address=bob")
    assert data["total"] == npcg.RENT_PER_BLOCK


def test_pending_change_inside_confirmation_range_counts(client):
    # Pending transfer at block 15, confirmation jumps to 30: must be included.
    api(client, "post", "/api/transfer", block_no=15, new_holder="alice")
    status, res = api(client, "post", "/api/confirm", height=30)
    assert status == 200
    assert res["events_confirmed"] == 1
    _ = api(client, "get", "/api/rent?address=alice")
    _, data = api(client, "get", "/api/rent?address=alice")
    assert data["total"] == 16 * npcg.RENT_PER_BLOCK  # 15..30


def test_tenant_keeps_using_after_transfer(client):
    api(client, "post", "/api/transfer", block_no=10, new_holder="alice")
    status, _ = api(client, "post", "/api/confirm", height=20)
    assert status == 200
    _, info = api(client, "get", "/api/block/15")
    assert info["holder"] == "alice"
    assert info["lease_active"] is True
    assert info["usable"] is True
    assert info["rent"] == npcg.RENT_PER_BLOCK


def test_early_termination_refunds_remainder_and_stops_rent(client):
    end = npcg.LEASE_START + npcg.LEASE_BLOCKS - 1
    status, res = api(client, "post", "/api/terminate", block_no=60,
                      tenant=npcg.TENANT)
    assert status == 200
    assert res["refund"] == (end - 60 + 1) * npcg.RENT_PER_BLOCK

    api(client, "post", "/api/confirm", height=100)
    _, data = api(client, "get", "/api/state")
    assert len(data["refunds"]) == 1
    assert data["refunds"][0]["amount"] == (end - 60 + 1) * npcg.RENT_PER_BLOCK

    # Rent only for blocks 1..59.
    _, rent = api(client, "get", "/api/rent?address=holder-zhou")
    assert rent["total"] == 59 * npcg.RENT_PER_BLOCK

    # Tenant cannot use the item from block 60 on.
    _, info = api(client, "get", "/api/block/60")
    assert info["usable"] is False
    assert info["rent"] == 0


def test_expiry_stops_usability_and_rent(client):
    end = npcg.LEASE_START + npcg.LEASE_BLOCKS - 1
    _, info = api(client, "get", f"/api/block/{end + 1}")
    assert info["usable"] is False
    assert info["rent"] == 0


def test_claim_once(client):
    api(client, "post", "/api/transfer", block_no=10, new_holder="alice")
    api(client, "post", "/api/confirm", height=20)

    status, first = api(client, "post", "/api/claim", address="alice")
    assert status == 200, first
    assert first["amount"] == 11 * npcg.RENT_PER_BLOCK

    status, second = api(client, "post", "/api/claim", address="alice")
    assert status == 400
    assert "no confirmed unclaimed" in second["error"]


def test_claim_does_not_pay_unconfirmed(client):
    api(client, "post", "/api/transfer", block_no=10, new_holder="alice")
    api(client, "post", "/api/confirm", height=12)
    status, res = api(client, "get", "/api/rent?address=alice")
    assert res["total"] == 3 * npcg.RENT_PER_BLOCK  # 10..12 only

    status, data = api(client, "post", "/api/claim", address="alice")
    assert status == 200
    assert data["amount"] == 3 * npcg.RENT_PER_BLOCK


def test_confirmation_cannot_decrease(client):
    api(client, "post", "/api/confirm", height=20)
    status, data = api(client, "post", "/api/confirm", height=10)
    assert status == 400
    assert "decrease" in data["error"]


def test_confirm_work_scales_with_events_not_blocks(client):
    """A 200-block confirmation with 3 events creates only a few segments."""
    for b in (40, 90, 180):
        api(client, "post", "/api/transfer", block_no=b,
            new_holder=f"h{b}")
    status, res = api(client, "post", "/api/confirm", height=200)
    assert status == 200
    assert res["segments_created"] <= 4


def test_html_pages_render(client):
    assert client.get("/").status_code == 200
    assert client.get("/rent?address=holder-zhou").status_code == 200
    r = client.post("/transfer", data={"block_no": "5", "new_holder": "alice"},
                    follow_redirects=True)
    assert r.status_code == 200


# --------------------------------------------------------------------------
# Confirmation ledger correctness (regressions for the stale-height bug)
# --------------------------------------------------------------------------

def _segments(client, address):
    conn = npcg.connect(client.application.config["DB_PATH"])
    try:
        rows = npcg.segments_for(conn, address)
        return [(r["first_block"], r["last_block"], r["per_block"]) for r in rows]
    finally:
        conn.close()


def test_interleaved_confirm_8_then_10_never_regresses(client):
    """Confirm 8, then 10, then a stray 8 (stale replay) must not pay 1..10 twice.

    The stray lower request is rejected and the ledger keeps exactly one
    segment covering 1..10.
    """
    assert api(client, "post", "/api/confirm", height=8)[0] == 200
    assert api(client, "post", "/api/confirm", height=10)[0] == 200

    # Ledger truth: 1..8 settled first, then only 9..10; each block once.
    assert _segments(client, npcg.INITIAL_HOLDER) == [
        (1, 8, npcg.RENT_PER_BLOCK), (9, 10, npcg.RENT_PER_BLOCK)
    ]
    _, rent = api(client, "get", f"/api/rent?address={npcg.INITIAL_HOLDER}")
    assert rent["total"] == 10 * npcg.RENT_PER_BLOCK

    # A stale caller replaying height 8 after 10 is rejected, not settled.
    status, data = api(client, "post", "/api/confirm", height=8)
    assert status == 400
    assert "decrease" in data["error"]

    # Same result after the rejected replay.
    _, state = api(client, "get", "/api/state")
    assert state["confirmed_height"] == 10
    _, rent = api(client, "get", f"/api/rent?address={npcg.INITIAL_HOLDER}")
    assert rent["total"] == 10 * npcg.RENT_PER_BLOCK


def test_interleaved_confirm_10_then_8_keeps_height_and_ledger(client):
    """Confirm 10, then a stale 8: height stays 10 and rent stays settled to 10.

    Nothing may roll the ledger back to 8 or leave 9..10 unaccounted.
    """
    api(client, "post", "/api/transfer", block_no=9, new_holder="alice")
    assert api(client, "post", "/api/confirm", height=10)[0] == 200

    status, data = api(client, "post", "/api/confirm", height=8)
    assert status == 400
    assert "decrease" in data["error"]

    _, state = api(client, "get", "/api/state")
    assert state["confirmed_height"] == 10
    assert _segments(client, npcg.INITIAL_HOLDER) == [(1, 8, npcg.RENT_PER_BLOCK)]
    assert _segments(client, "alice") == [(9, 10, npcg.RENT_PER_BLOCK)]
    _, rent = api(client, "get", "/api/rent?address=alice")
    assert rent["total"] == 2 * npcg.RENT_PER_BLOCK


def test_same_height_resend_reuses_ledger_and_ignores_prior_claims(client):
    """Re-sending the already confirmed height is a no-op on the ledger."""
    api(client, "post", "/api/transfer", block_no=10, new_holder="alice")
    status, first = api(client, "post", "/api/confirm", height=20)
    assert status == 200
    assert first["segments_created"] == 2

    # Alice claims her 10..20 rent.
    status, paid = api(client, "post", "/api/claim", address="alice")
    assert status == 200
    assert paid["amount"] == 11 * npcg.RENT_PER_BLOCK

    # Re-send 20: no new segment, no claims touched, nothing re-created.
    status, again = api(client, "post", "/api/confirm", height=20)
    assert status == 200
    assert again["segments_created"] == 0
    assert again["events_confirmed"] == 0
    assert again["confirmed_height"] == 20

    _, state = api(client, "get", "/api/state")
    assert state["confirmed_height"] == 20
    assert len(state["events"]) == 1  # still the single confirmed transfer
    assert _segments(client, "alice") == [(10, 20, npcg.RENT_PER_BLOCK)]
    assert _segments(client, npcg.INITIAL_HOLDER) == [(1, 9, npcg.RENT_PER_BLOCK)]

    # Re-claiming must not pay twice; not even by re-running confirmation.
    status, second = api(client, "post", "/api/claim", address="alice")
    assert status == 400
    assert "no confirmed unclaimed" in second["error"]


def test_same_height_resend_with_pending_events_above_stays_pending(client):
    """Height re-send only settles <= confirmed height; above stays pending."""
    api(client, "post", "/api/transfer", block_no=30, new_holder="alice")
    api(client, "post", "/api/confirm", height=20)
    _, state = api(client, "get", "/api/state")
    assert state["confirmed_height"] == 20
    assert [(e["block_no"], e["state"]) for e in state["events"]] == [(30, "pending")]

    status, res = api(client, "post", "/api/confirm", height=20)
    assert status == 200
    assert res["events_confirmed"] == 0
    _, state = api(client, "get", "/api/state")
    assert [(e["block_no"], e["state"]) for e in state["events"]] == [(30, "pending")]


def test_registration_in_already_settled_range_is_rejected(client):
    """After 10 is settled, registering a change inside 1..10 is refused."""
    api(client, "post", "/api/confirm", height=10)
    for path, body in (
        ("/api/transfer", {"block_no": 10, "new_holder": "late"}),
        ("/api/terminate", {"block_no": 5, "tenant": npcg.TENANT}),
    ):
        status, data = api(client, "post", path, **body)
        assert status == 400, data
        assert "confirmed" in data["error"]
    _, state = api(client, "get", "/api/state")
    assert state["events"] == []


def test_registration_above_confirmed_height_still_accepted(client):
    """Changes above the accounted height continue to be accepted."""
    api(client, "post", "/api/confirm", height=10)
    assert api(client, "post", "/api/transfer", block_no=11,
                new_holder="alice")[0] == 200
    assert api(client, "post", "/api/confirm", height=12)[0] == 200
    _, rent = api(client, "get", "/api/rent?address=alice")
    assert rent["total"] == 2 * npcg.RENT_PER_BLOCK  # 11..12


def test_confirmation_is_atomic_on_failure(client, monkeypatch):
    """A failure mid-confirmation leaves no half-written height/segment/refund."""
    api(client, "post", "/api/transfer", block_no=10, new_holder="alice")
    api(client, "post", "/api/terminate", block_no=60, tenant=npcg.TENANT)

    real_emit = npcg._emit
    calls = {"n": 0}

    def boom(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("simulated failure")
        return real_emit(*args, **kwargs)

    monkeypatch.setattr(npcg, "_emit", boom)
    with pytest.raises(RuntimeError):
        npcg.advance_confirmation(npcg.connect(client.application.config["DB_PATH"]), 70)

    _, state = api(client, "get", "/api/state")
    assert state["confirmed_height"] == 0
    assert state["refunds"] == []
    assert all(e["state"] == "pending" for e in state["events"])
    for address in (npcg.INITIAL_HOLDER, "alice"):
        assert _segments(client, address) == []


def test_claim_pays_only_confirmed_blocks_after_staged_confirmations(client):
    """Claim at 8 then confirm to 10: the 9..10 rent is still claimable."""
    api(client, "post", "/api/confirm", height=8)
    status, first = api(client, "post", "/api/claim",
                        address=npcg.INITIAL_HOLDER)
    assert status == 200
    assert first["amount"] == 8 * npcg.RENT_PER_BLOCK

    api(client, "post", "/api/confirm", height=10)
    status, second = api(client, "post", "/api/claim", address=npcg.INITIAL_HOLDER)
    assert status == 200
    assert second["amount"] == 2 * npcg.RENT_PER_BLOCK
    assert second["segments"] == [
        {"first_block": 9, "last_block": 10, "amount": 2 * npcg.RENT_PER_BLOCK}
    ]


def test_legacy_database_still_opens_and_settles(client):
    """An existing v1-style DB (same schema, no new tables) is used as-is."""
    db_path = client.application.config["DB_PATH"]
    conn = npcg.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO rent_segments(first_block, last_block, per_block,"
            " lease_id, holder) VALUES (1, 8, ?, 1, ?)",
            (npcg.RENT_PER_BLOCK, npcg.INITIAL_HOLDER),
        )
        conn.execute("UPDATE settings SET value = 8 WHERE key = 'confirmed_height'")
    finally:
        conn.close()

    # Re-opening through create_app must not rebuild or wipe the legacy rows.
    application = npcg.create_app(db_path)
    c = application.test_client()
    status, data = api(c, "get", "/api/state")
    assert status == 200
    assert data["confirmed_height"] == 8
    status, data = api(c, "post", "/api/confirm", height=10)
    assert status == 200
    assert data["first_block"] == 9 and data["last_block"] == 10
    assert _segments(c, npcg.INITIAL_HOLDER) == [
        (1, 8, npcg.RENT_PER_BLOCK), (9, 10, npcg.RENT_PER_BLOCK)
    ]


def _seed_legacy(client, height, segments):
    db_path = client.application.config["DB_PATH"]
    conn = npcg.connect(db_path)
    try:
        for a, b in segments:
            conn.execute(
                "INSERT INTO rent_segments(first_block, last_block, per_block,"
                " lease_id, holder) VALUES (?, ?, ?, 1, ?)",
                (a, b, npcg.RENT_PER_BLOCK, npcg.INITIAL_HOLDER),
            )
        conn.execute(
            "UPDATE settings SET value = ? WHERE key = 'confirmed_height'",
            (height,),
        )
    finally:
        conn.close()


def test_legacy_ledger_ahead_of_height_does_not_double_settle(client):
    """Old race shape: height 8 but rent already written to 10.

    Raising the height to 10 must recognize 9..10 as already covered: it
    settles nothing new, pays each block once, and never regresses.
    """
    _seed_legacy(client, 8, [(1, 10)])
    status, data = api(client, "post", "/api/confirm", height=10)
    assert status == 200, data
    assert data["segments_created"] == 0
    assert _segments(client, npcg.INITIAL_HOLDER) == [(1, 10, npcg.RENT_PER_BLOCK)]
    _, rent = api(client, "get", f"/api/rent?address={npcg.INITIAL_HOLDER}")
    assert rent["total"] == 10 * npcg.RENT_PER_BLOCK

    # A stale replay below the height is still rejected.
    status, data = api(client, "post", "/api/confirm", height=8)
    assert status == 400 and "decrease" in data["error"]


def test_legacy_ledger_behind_height_is_usable_and_not_rewritten(client):
    """Old race shape: height 10 but rent only written to 8.

    The stored account is authoritative: a re-send at 10 reuses it, and a
    later raise settles only the new interval.  Nothing is rewritten or
    double-paid.
    """
    _seed_legacy(client, 10, [(1, 8)])
    status, data = api(client, "post", "/api/confirm", height=10)
    assert status == 200, data
    assert data["segments_created"] == 0
    assert _segments(client, npcg.INITIAL_HOLDER) == [(1, 8, npcg.RENT_PER_BLOCK)]

    status, data = api(client, "post", "/api/confirm", height=20)
    assert status == 200, data
    assert (data["first_block"], data["last_block"]) == (11, 20)
    assert _segments(client, npcg.INITIAL_HOLDER) == [
        (1, 8, npcg.RENT_PER_BLOCK), (11, 20, npcg.RENT_PER_BLOCK)
    ]
    _, rent = api(client, "get", f"/api/rent?address={npcg.INITIAL_HOLDER}")
    assert rent["total"] == 18 * npcg.RENT_PER_BLOCK
