#!/usr/bin/env python3
"""Headless one-shot runner for Truth Social Scheduler v6.2."""

import ts_core
import license_client
import coordinator_client
from instance_lock import InstanceLock


def main():
    license_status = license_client.validate_installed_license()
    if not license_status.valid:
        ts_core.log(f"runner: license invalid - {license_status.reason}")
        return

    lock = InstanceLock(ts_core.BASE_DIR)
    if not lock.acquire():
        ts_core.log("runner: another scheduler instance is active; exiting to prevent duplicates.")
        return
    try:
        cfg = ts_core.load_config()
        if not ts_core.has_any_account(cfg):
            ts_core.log("runner: no accounts configured, nothing to do.")
            return

        queue = ts_core.load_queue()
        try:
            ts_core.network_heartbeat(cfg, queue, force=True)
        except Exception as e:  # noqa: BLE001
            ts_core.log(f"runner: coordinator heartbeat error: {e}")

        if ts_core.process_due(cfg, queue):
            ts_core.save_queue(queue)
            ts_core.log("runner: published/deferred due items.")
        else:
            ts_core.log("runner: nothing due.")

        try:
            if ts_core.run_engagement_auto_if_due(cfg):
                ts_core.log("runner: refreshed engagement stats.")
        except Exception as e:  # noqa: BLE001
            ts_core.log(f"runner: engagement refresh error: {e}")

        try:
            if coordinator_client.worker_allowed(cfg) and ts_core.run_engagement_followup_if_due(cfg):
                ts_core.log("runner: checked engager follow-up workflow.")
        except Exception as e:  # noqa: BLE001
            ts_core.log(f"runner: engager follow-up error: {e}")

        try:
            if coordinator_client.worker_allowed(cfg) and ts_core.run_rss_autopost_if_due(cfg):
                ts_core.log("runner: checked RSS auto-post workflow.")
        except Exception as e:  # noqa: BLE001
            ts_core.log(f"runner: RSS auto-post error: {e}")

        try:
            if coordinator_client.worker_allowed(cfg) and ts_core.run_ai_daily_posts_if_due(cfg):
                ts_core.log("runner: checked AI Daily Posts workflow.")
        except Exception as e:  # noqa: BLE001
            ts_core.log(f"runner: AI Daily Posts error: {e}")

        try:
            result = ts_core.run_auto_retruth_if_due(cfg, queue) if coordinator_client.worker_allowed(cfg) else {}
            if result:
                ts_core.log("runner: checked auto-retruth source workflow.")
        except Exception as e:  # noqa: BLE001
            ts_core.log(f"runner: auto-retruth error: {e}")
    finally:
        lock.release()


if __name__ == "__main__":
    main()
