from datetime import datetime, timezone

import license_client

TOKEN = "TSL1.eyJjdXN0b21lciI6IlVuaXQgVGVzdCIsImV4cGlyZXNfYXQiOiIyMDM2LTA4LTE2VDE4OjEzOjU3WiIsImlzc3VlZF9hdCI6IjIwMjYtMDgtMTlUMTg6MTM6NTdaIiwibGljZW5zZV9pZCI6ImQ2N2RjM2M3NWVhZjRlMTVhOGM0YTMxZjIyNTYzNzdjIiwibWFjaGluZV9pZCI6IlRTLTExMTEtMjIyMi0zMzMzLTQ0NDQiLCJub3RlcyI6ImZpeHR1cmUiLCJwcm9kdWN0IjoidHJ1dGhfc2NoZWR1bGVyIiwidiI6MX0.PK5M27aqQBOr9ecIftqZsmaIfPdqK3m3Qx8jYalHCUurQUPFlQ3dstb-Q474Rd0KEBeHu4FoQ5jGD33N4_QvBg"


def test_valid_signed_token():
    status = license_client.validate_token(
        TOKEN,
        expected_machine_id="TS-1111-2222-3333-4444",
        now=datetime(2026, 8, 19, tzinfo=timezone.utc),
    )
    assert status.valid
    assert status.customer == "Unit Test"


def test_wrong_machine_is_rejected():
    status = license_client.validate_token(
        TOKEN,
        expected_machine_id="TS-AAAA-BBBB-CCCC-DDDD",
        now=datetime(2026, 8, 19, tzinfo=timezone.utc),
    )
    assert not status.valid
    assert "another computer" in status.reason.lower()


def test_tampered_signature_is_rejected():
    tampered = TOKEN[:-1] + ("A" if TOKEN[-1] != "A" else "B")
    status = license_client.validate_token(
        tampered,
        expected_machine_id="TS-1111-2222-3333-4444",
        now=datetime(2026, 8, 19, tzinfo=timezone.utc),
    )
    assert not status.valid


def test_missing_license_is_rejected():
    status = license_client.validate_token("")
    assert not status.valid
