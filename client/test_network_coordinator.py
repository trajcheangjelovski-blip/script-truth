from datetime import datetime, timezone
from pathlib import Path
import importlib.util

import coordinator_client


def _load_server():
    candidates = [
        Path(__file__).resolve().parents[1] / "coordinator" / "coordinator_server.py",
        Path(__file__).parent / "server" / "coordinator_server.py",
    ]
    path = next((p for p in candidates if p.exists()), candidates[0])
    spec = importlib.util.spec_from_file_location("coord_server_test", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_remote_override_whitelist():
    auto = {"bulk_start_spacing_minutes": 10, "source_account": "TheTrueDefender"}
    response = {"overrides": {
        "bulk_start_spacing_minutes": 20,
        "source_account": "MALICIOUS_CHANGE",
        "api_key": "SHOULD_NOT_APPLY",
    }}
    applied = coordinator_client.apply_remote_overrides(auto, response)
    assert applied == {"bulk_start_spacing_minutes": 20}
    assert auto["bulk_start_spacing_minutes"] == 20
    assert auto["source_account"] == "TheTrueDefender"
    assert "api_key" not in auto


def test_shared_story_limits_and_spacing(tmp_path):
    srv = _load_server()
    srv.DB_PATH = tmp_path / "coordinator.db"
    srv.init_db()
    cfg = {"policy": dict(srv.DEFAULT_POLICY)}
    cfg["policy"].update({
        "max_accounts_normal": 2,
        "cross_account_story_gap_minutes": 30,
        "account_min_action_gap_minutes": 0,
        "max_same_category_in_window": 0,
    })
    story = {
        "story_id": "P92",
        "source_account": "TheTrueDefender",
        "title": "Test story",
        "priority_score": 70,
        "breaking": False,
        "critical": False,
        "categories": ["Politics"],
    }
    with srv.db() as con:
        for name in ("Henry", "Jessica", "Harper"):
            srv.ensure_account(con, name, device_id=f"TS-{name}", role="traffic")
        first = srv.claim_assignment(con, cfg, "Henry", story, srv.iso(), "retruth")
        assert first["allowed"] is True
        second = srv.claim_assignment(con, cfg, "Jessica", story, srv.iso(), "retruth")
        assert second["allowed"] is True
        dt1 = srv.parse_dt(first["planned_at"])
        dt2 = srv.parse_dt(second["planned_at"])
        assert dt1 and dt2
        assert (dt2 - dt1).total_seconds() >= 30 * 60
        third = srv.claim_assignment(con, cfg, "Harper", story, srv.iso(), "retruth")
        assert third["allowed"] is False
        assert third.get("permanent") is True


def test_same_account_story_memory(tmp_path):
    srv = _load_server()
    srv.DB_PATH = tmp_path / "coordinator.db"
    srv.init_db()
    cfg = {"policy": dict(srv.DEFAULT_POLICY)}
    cfg["policy"]["max_same_category_in_window"] = 0
    story = {"story_id": "P88", "priority_score": 88, "categories": []}
    with srv.db() as con:
        srv.ensure_account(con, "Henry", device_id="TS-H", role="traffic")
        first = srv.claim_assignment(con, cfg, "Henry", story, srv.iso(), "retruth")
        assert first["allowed"] is True
        again = srv.claim_assignment(con, cfg, "Henry", story, srv.iso(), "retruth")
        assert again["allowed"] is False
        assert again.get("permanent") is True
