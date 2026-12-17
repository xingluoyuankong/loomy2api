import unittest
import datetime
from unittest import mock

from loomy2api.panel import Panel
from loomy2api.upstream import ModelGateway


class FakeAccount:
    def __init__(self, name="a"):
        self.name = name
        self.enabled = True
        self.session = "session-a"
        self.proxy = None
        self.identity = {}


class FakeGateway:
    def __init__(self):
        self.daily_calls = []
        self.first_login_calls = []

    def points_daily_checkin(self, session, business_date, proxy=None):
        self.daily_calls.append((session, business_date, proxy))
        return {
            "success": True,
            "data": {
                "dailyCheckIn": {
                    "status": "claimed",
                    "amount": 5000,
                    "businessDate": business_date,
                    "resetsAt": "2026-12-18T00:00:00+08:00",
                }
            },
        }

    def points_summary(self, session, proxy=None):
        return {
            "success": True,
            "data": {
                "permanent": 6239,
                "daily": 4997,
                "dailyCheckIn": {
                    "status": "claimed",
                    "amount": 5000,
                    "businessDate": "2026-12-17",
                    "resetsAt": "2026-12-18T00:00:00+08:00",
                },
            },
        }

    def points_first_login(self, session, proxy=None, device_id=""):
        self.first_login_calls.append((session, proxy, device_id))
        return {
            "code": "000000",
            "data": {
                "alreadyProcessed": False,
                "invitationCodes": [
                    {"inviteCode": "INVITE-A", "status": "active"}
                ],
            },
        }


class FakePool:
    def __init__(self, gateway):
        self.accounts = [FakeAccount()]
        self.gateway = gateway
        self.refreshed = []

    def refresh_quota(self, account):
        self.refreshed.append(account.name)


class FakeTopGateway:
    def __init__(self):
        self.pool = FakePool(FakeGateway())


class CheckinTestCase(unittest.TestCase):
    def setUp(self):
        self.panel = Panel.__new__(Panel)
        self.panel.gw = FakeTopGateway()
        self.panel.log = lambda *args, **kwargs: None
        self.panel._jitter = lambda: None
        self.gateway = self.panel.gw.pool.gateway

    def test_checkin_calls_official_daily_check_in(self):
        out = self.panel.checkin()

        self.assertEqual(len(self.gateway.daily_calls), 1)
        self.assertEqual(self.gateway.first_login_calls, [])
        result = out["results"][0]
        self.assertTrue(result["ok"])
        self.assertTrue(result["already"])
        self.assertEqual(result["status"], "claimed")
        self.assertEqual(result["amount"], 5000)
        self.assertEqual(result["balance"], 11236)
        self.assertEqual(result["permanent"], 6239)
        self.assertEqual(result["daily"], 4997)
        self.assertEqual(result["business_date"], result["cycle"])
        self.assertEqual(result["resets_at"], "2026-12-18T00:00:00+08:00")

    def test_tasks_read_daily_status_from_summary(self):
        out = self.panel.platform_tasks()

        result = out["accounts"][0]["checkin"]
        self.assertTrue(result["already"])
        self.assertEqual(result["status"], "claimed")
        self.assertEqual(result["invite_codes"][0]["inviteCode"], "INVITE-A")
        self.assertEqual(result["balance"], 11236)
        self.assertEqual(result["permanent"], 6239)
        self.assertEqual(result["daily"], 4997)

    def test_gateway_uses_workspace_origin_token_header_and_body(self):
        cfg = {"workspace_base": "http://workspace.test/api/workspace",
               "upstream": "http://model.test/api/v1", "proxy": ""}
        response = {"success": True, "data": {"dailyCheckIn": {
            "status": "claimed", "businessDate": "2026-12-17"}}}
        with mock.patch("loomy2api.upstream.http_request",
                        return_value=(200, {}, __import__("json").dumps(response).encode())) as request:
            ModelGateway(cfg).points_daily_checkin("session-a", "2026-12-17")
        args, kwargs = request.call_args
        self.assertEqual(args[0], "http://workspace.test/api/workspace/points/daily-check-in")
        self.assertEqual(kwargs["method"], "POST")
        self.assertEqual(kwargs["headers"]["token"], "session-a")
        self.assertNotIn("Authorization", kwargs["headers"])
        self.assertEqual(__import__("json").loads(kwargs["body"]),
                         {"businessDate": "2026-12-17"})

    def test_checkin_uses_shanghai_business_date(self):
        fixed = datetime.datetime(2026, 12, 17, 16, 30,
                                  tzinfo=datetime.timezone.utc)

        class FixedDatetime(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed.astimezone(tz)

        with mock.patch("loomy2api.panel._dt.datetime", FixedDatetime):
            self.panel.checkin()
        self.assertEqual(self.gateway.daily_calls[0][1], "2026-12-18")


if __name__ == "__main__":
    unittest.main()
