import unittest
from datetime import datetime, timezone
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import check_google_status as cgs


class TestCheckGoogleStatus(unittest.TestCase):
    def test_preannounced_update_is_not_frozen(self) -> None:
        incidents = [
            {
                "id": "AXrqxXXdtSjj3672ux7X",
                "begin": "2026-11-24T15:02:00+00:00",
                "external_desc": "December 2026 core update",
                "service_name": "Ranking",
                "status_impact": "SERVICE_INFORMATION",
                "updates": [
                    {
                        "when": "2026-11-24T15:03:11+00:00",
                        "status": "SERVICE_INFORMATION",
                        "text": "Preannounced the December 2026 core update... This update is scheduled to be released in December 2026.",
                    }
                ],
                "most_recent_update": {
                    "when": "2026-11-24T15:03:11+00:00",
                    "status": "SERVICE_INFORMATION",
                    "text": "Preannounced the December 2026 core update... This update is scheduled to be released in December 2026.",
                },
                "uri": "incidents/AXrqxXXdtSjj3672ux7X",
            },
            {
                "id": "prev",
                "begin": "2026-11-10T18:06:00+00:00",
                "end": "2026-11-24T14:03:00+00:00",
                "external_desc": "November 2026 core update",
                "service_name": "Ranking",
                "status_impact": "SERVICE_INFORMATION",
                "updates": [
                    {
                        "when": "2026-11-24T14:03:26+00:00",
                        "status": "AVAILABLE",
                        "text": "The rollout was complete as of November 24, 2026.",
                    }
                ],
                "most_recent_update": {
                    "when": "2026-11-24T14:03:26+00:00",
                    "status": "AVAILABLE",
                    "text": "The rollout was complete as of November 24, 2026.",
                },
            },
        ]
        now = datetime(2026, 12, 5, 2, 0, tzinfo=timezone.utc)
        res = cgs.evaluate_window(incidents, now_utc=now, observe_days=5)
        self.assertEqual(res["verdict"], "CAUTION_PREANNOUNCED")
        self.assertFalse(res["freeze"])
        self.assertEqual(res["incidents"][0]["state"], "PREANNOUNCED")
        self.assertEqual(res["incidents"][1]["state"], "COMPLETED")

    def test_released_update_triggers_freeze(self) -> None:
        incidents = [
            {
                "id": "AXrqxXXdtSjj3672ux7X",
                "begin": "2026-11-24T15:02:00+00:00",
                "external_desc": "December 2026 core update",
                "service_name": "Ranking",
                "status_impact": "SERVICE_INFORMATION",
                "updates": [
                    {
                        "when": "2026-12-06T16:00:00+00:00",
                        "status": "SERVICE_INFORMATION",
                        "text": "Released the December 2026 core update. The rollout may take up to 2 weeks to complete.",
                    },
                    {
                        "when": "2026-11-24T15:03:11+00:00",
                        "status": "SERVICE_INFORMATION",
                        "text": "Preannounced the December 2026 core update...",
                    },
                ],
                "most_recent_update": {
                    "when": "2026-12-06T16:00:00+00:00",
                    "status": "SERVICE_INFORMATION",
                    "text": "Released the December 2026 core update. The rollout may take up to 2 weeks to complete.",
                },
            }
        ]
        now = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
        res = cgs.evaluate_window(incidents, now_utc=now, observe_days=5)
        self.assertEqual(res["verdict"], "FREEZE_ROLLING_OUT")
        self.assertTrue(res["freeze"])
        self.assertEqual(res["incidents"][0]["state"], "ROLLING_OUT")

    def test_recently_completed_triggers_stabilizing_freeze(self) -> None:
        incidents = [
            {
                "id": "done-recent",
                "begin": "2026-11-10T18:06:00+00:00",
                "end": "2026-11-24T14:03:00+00:00",
                "external_desc": "November 2026 core update",
                "service_name": "Ranking",
                "status_impact": "SERVICE_INFORMATION",
                "updates": [
                    {
                        "when": "2026-11-24T14:03:26+00:00",
                        "status": "AVAILABLE",
                        "text": "The rollout was complete as of November 24, 2026.",
                    }
                ],
                "most_recent_update": {
                    "when": "2026-11-24T14:03:26+00:00",
                    "status": "AVAILABLE",
                    "text": "The rollout was complete as of November 24, 2026.",
                },
            }
        ]
        now = datetime(2026, 11, 27, 14, 0, tzinfo=timezone.utc)
        res = cgs.evaluate_window(incidents, now_utc=now, observe_days=5)
        self.assertEqual(res["verdict"], "FREEZE_STABILIZING")
        self.assertTrue(res["freeze"])
        self.assertEqual(res["incidents"][0]["state"], "STABILIZING")

    def test_non_ranking_incidents_are_ignored(self) -> None:
        incidents = [
            {
                "id": "crawl-issue",
                "begin": "2026-12-04T10:00:00+00:00",
                "external_desc": "Indexing latency issue",
                "service_name": "Indexing",
                "status_impact": "SERVICE_DISRUPTION",
                "updates": [
                    {
                        "when": "2026-12-04T10:00:00+00:00",
                        "status": "SERVICE_DISRUPTION",
                        "text": "We are investigating an issue affecting indexing.",
                    }
                ],
            }
        ]
        now = datetime(2026, 12, 5, 2, 0, tzinfo=timezone.utc)
        res = cgs.evaluate_window(incidents, now_utc=now)
        self.assertEqual(res["verdict"], "CLEAR")
        self.assertFalse(res["freeze"])


if __name__ == "__main__":
    unittest.main()
