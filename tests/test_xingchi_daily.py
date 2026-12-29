import importlib.util
import json
import sys
import unittest
from decimal import Decimal
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("xingchi_daily", ROOT / "xingchi_daily.py")
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class FakeResponse:
    def __init__(self, payload, status=200, text=None):
        self.status_code = status
        self.text = text if text is not None else json.dumps(payload)


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.headers = {}
        self.proxies = {}
        self.calls = []
        self.closed = False

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.response

    def close(self):
        self.closed = True


class FakeTransport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.sessions = []

    def __call__(self):
        if not self.responses:
            raise AssertionError("unexpected HTTP request")
        session = FakeSession(self.responses.pop(0))
        self.sessions.append(session)
        return session


class RoutingSession:
    def __init__(self, handler):
        self.handler = handler
        self.headers = {}
        self.proxies = {}
        self.calls = []
        self.closed = False

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        result = self.handler(method, url, kwargs)
        if isinstance(result, FakeResponse):
            return result
        return FakeResponse(result)

    def close(self):
        self.closed = True


class RoutingTransport:
    def __init__(self, handler):
        self.handler = handler
        self.sessions = []

    def __call__(self):
        session = RoutingSession(self.handler)
        self.sessions.append(session)
        return session

    @property
    def calls(self):
        return [call for session in self.sessions for call in session.calls]


class AccountParsingTests(unittest.TestCase):
    def test_plain_accounts_and_duplicate_removal(self):
        accounts = MODULE.parse_accounts("主号|panel-one\n副号|panel-two\n重复|panel-one")
        self.assertEqual([item.name for item in accounts], ["主号", "副号"])
        self.assertEqual([item.token for item in accounts], ["panel-one", "panel-two"])

    def test_json_accounts(self):
        accounts = MODULE.parse_accounts(
            json.dumps([{"name": "json", "panelToken": "panel-json"}])
        )
        self.assertEqual(accounts[0].name, "json")
        self.assertEqual(accounts[0].token, "panel-json")

    def test_only_ranges(self):
        self.assertEqual(MODULE.parse_only("1,3-4", 5), {1, 3, 4})

    def test_normalize_tasks(self):
        self.assertEqual(
            MODULE.normalize_tasks(None, None),
            ("checkin", "lottery", "blindbox", "affiliate", "welfare"),
        )
        self.assertEqual(MODULE.normalize_tasks("checkin,lottery", ""), ("checkin", "lottery"))
        self.assertEqual(
            MODULE.normalize_tasks(None, "welfare,blindbox"),
            ("checkin", "lottery", "affiliate"),
        )
        with self.assertRaises(MODULE.ConfigError):
            MODULE.normalize_tasks("checkin,bogus", "")


class FlowTests(unittest.TestCase):
    def account(self):
        return MODULE.Account("测试", "panel-secret")

    def client(self, *responses):
        transport = FakeTransport(*responses)
        client = MODULE.XingchiClient(
            api_base="https://xingchi.example",
            wait_seconds=0,
            session_factory=transport,
        )
        return client, transport

    def test_query_only_never_posts(self):
        client, transport = self.client(
            FakeResponse(
                {
                    "code": 0,
                    "data": {
                        "enabled": True,
                        "claimed_today": False,
                        "amount": 300,
                    },
                }
            )
        )
        result = MODULE.run_account(
            1, self.account(), client, query_only=True, tasks=("checkin",)
        )
        self.assertEqual(result.status, "QUERY")
        self.assertEqual(len(transport.sessions), 1)
        self.assertEqual(transport.sessions[0].calls[0][0], "GET")

    def test_claim_requires_post_claim_readback(self):
        client, transport = self.client(
            FakeResponse(
                {
                    "data": {
                        "enabled": True,
                        "claimed_today": False,
                        "amount": 300,
                        "total_count": 2,
                    }
                }
            ),
            FakeResponse({"code": 0, "data": {"amount": 300}}),
            FakeResponse(
                {
                    "data": {
                        "enabled": True,
                        "claimed_today": True,
                        "amount": 300,
                        "total_count": 3,
                        "next_claim_at": "2026-11-25T00:00:00+08:00",
                    }
                }
            ),
        )
        result = MODULE.run_account(1, self.account(), client, tasks=("checkin",))
        self.assertEqual(result.status, "CLAIMED")
        self.assertEqual(result.amount, Decimal("300"))
        self.assertEqual(result.total_count, Decimal("3"))
        self.assertEqual(
            [session.calls[0][0] for session in transport.sessions],
            ["GET", "POST", "GET"],
        )
        post_kwargs = transport.sessions[1].calls[0][2]
        self.assertNotIn("json", post_kwargs)
        self.assertNotIn("data", post_kwargs)

    def test_claim_without_readback_confirmation_is_unconfirmed(self):
        client, _ = self.client(
            FakeResponse(
                {"data": {"enabled": True, "claimed_today": False, "amount": 300}}
            ),
            FakeResponse({"code": 0, "data": {"amount": 300}}),
            FakeResponse(
                {"data": {"enabled": True, "claimed_today": False, "amount": 300}}
            ),
        )
        result = MODULE.run_account(1, self.account(), client, tasks=("checkin",))
        self.assertEqual(result.status, "UNCONFIRMED")
        self.assertIn("claimed_today", result.message)

    def test_already_checked_in_skips_post(self):
        client, transport = self.client(
            FakeResponse(
                {
                    "data": {
                        "enabled": True,
                        "claimed_today": True,
                        "amount": 300,
                    }
                }
            )
        )
        result = MODULE.run_account(1, self.account(), client, tasks=("checkin",))
        self.assertEqual(result.status, "ALREADY")
        self.assertEqual(len(transport.sessions), 1)

    def test_inactive_site_is_neutral(self):
        client, _ = self.client(
            FakeResponse(
                {"data": {"enabled": False, "claimed_today": False, "amount": 0}}
            )
        )
        result = MODULE.run_account(1, self.account(), client, tasks=("checkin",))
        self.assertEqual(result.status, "INACTIVE")
        self.assertTrue(result.ok)

    def test_auth_error_is_visible(self):
        client, _ = self.client(FakeResponse({}, status=401))
        result = MODULE.run_account(1, self.account(), client, tasks=("checkin",))
        self.assertEqual(result.status, "AUTH_EXPIRED")
        self.assertFalse(result.ok)

    def test_duplicate_claim_then_readback_is_already(self):
        client, _ = self.client(
            FakeResponse(
                {"data": {"enabled": True, "claimed_today": False, "amount": 300}}
            ),
            FakeResponse(
                {"code": 409, "reason": "CHECKIN_ALREADY_CLAIMED"},
                status=409,
            ),
            FakeResponse(
                {"data": {"enabled": True, "claimed_today": True, "amount": 300}}
            ),
        )
        result = MODULE.run_account(1, self.account(), client, tasks=("checkin",))
        self.assertEqual(result.status, "ALREADY")

    def test_malformed_status_is_failure(self):
        client, _ = self.client(FakeResponse({"data": {"enabled": True}}))
        result = MODULE.run_account(1, self.account(), client, tasks=("checkin",))
        self.assertEqual(result.status, "UNCONFIRMED")
        self.assertFalse(result.ok)


class TaskCenterTests(unittest.TestCase):
    def account(self):
        return MODULE.Account("测试", "panel-secret")

    def client(self, handler):
        transport = RoutingTransport(handler)
        client = MODULE.XingchiClient(
            api_base="https://xingchi.example",
            wait_seconds=0,
            session_factory=transport,
        )
        return client, transport

    def test_full_task_center_flow(self):
        state = {"checkin_claimed": False, "draws": 0, "boxes": 1, "transferred": False}

        def handler(method, url, kwargs):
            path = url.split("https://xingchi.example", 1)[1].split("?", 1)[0]
            if path == "/api/v1/user/checkin" and method == "GET":
                return {
                    "code": 0,
                    "data": {
                        "enabled": True,
                        "claimed_today": state["checkin_claimed"],
                        "amount": 1.5,
                    },
                }
            if path == "/api/v1/user/checkin" and method == "POST":
                state["checkin_claimed"] = True
                return {"code": 0, "data": {"amount": 1.5}}
            if path == "/api/v1/lottery" and method == "GET":
                return {
                    "code": 0,
                    "data": {
                        "enabled": True,
                        "available_tickets": 2,
                        "daily_limit": 5,
                        "draws_today": state["draws"],
                    },
                }
            if path == "/api/v1/lottery/draw" and method == "POST":
                state["draws"] += 1
                if state["draws"] == 1:
                    return {
                        "code": 0,
                        "data": {
                            "prize_kind": "balance",
                            "prize_amount": 0.5,
                            "available_tickets": 1,
                            "draws_today": 1,
                        },
                    }
                return {
                    "code": 0,
                    "data": {
                        "prize_kind": "blind_box",
                        "prize_amount": 0,
                        "available_tickets": 0,
                        "draws_today": 2,
                    },
                }
            if path == "/api/v1/lottery/blind-box" and method == "GET":
                return {"code": 0, "data": {"enabled": True, "available": state["boxes"]}}
            if path == "/api/v1/lottery/blind-box/open" and method == "POST":
                state["boxes"] = 0
                return {
                    "code": 0,
                    "data": {"prize_kind": "balance", "prize_amount": 0.2, "available": 0},
                }
            if path == "/api/v1/user/aff" and method == "GET":
                return {
                    "code": 0,
                    "data": {
                        "aff_quota": 0 if state["transferred"] else 1.5,
                        "aff_count": 2,
                        "aff_frozen_quota": 0,
                    },
                }
            if path == "/api/v1/user/aff/transfer" and method == "POST":
                state["transferred"] = True
                return {"code": 0, "data": {"transferred_quota": 1.5}}
            if path == "/api/v1/user/welfare" and method == "GET":
                return {
                    "code": 0,
                    "data": {
                        "rebate": {"enabled": True, "spent": 3, "rebated": 0.3},
                        "available_tickets": 0,
                        "available_blind_boxes": 0,
                    },
                }
            return FakeResponse({}, status=404)

        client, transport = self.client(handler)
        result = MODULE.run_account(1, self.account(), client)
        self.assertEqual(result.status, "CLAIMED")
        self.assertEqual(result.reward_total, Decimal("3.7"))
        tasks = {row["name"]: row for row in result.tasks}
        self.assertEqual(tasks["lottery"]["status"], "CLAIMED")
        self.assertEqual(tasks["lottery"]["draws"], 2)
        self.assertEqual(tasks["lottery"]["blind_boxes"], 1)
        self.assertEqual(tasks["lottery"]["credit"], "0.5")
        self.assertEqual(tasks["blindbox"]["status"], "CLAIMED")
        self.assertEqual(tasks["blindbox"]["credit"], "0.2")
        self.assertEqual(tasks["affiliate"]["status"], "CLAIMED")
        self.assertEqual(tasks["affiliate"]["credit"], "1.5")
        self.assertEqual(tasks["welfare"]["status"], "INFO")
        post_paths = [url.split("https://xingchi.example", 1)[1] for m, url, _ in transport.calls if m == "POST"]
        self.assertEqual(
            post_paths,
            [
                "/api/v1/user/checkin",
                "/api/v1/lottery/draw",
                "/api/v1/lottery/draw",
                "/api/v1/lottery/blind-box/open",
                "/api/v1/user/aff/transfer",
            ],
        )

    def test_query_mode_reads_all_tasks_without_posting(self):
        def handler(method, url, kwargs):
            path = url.split("https://xingchi.example", 1)[1]
            if path == "/api/v1/user/checkin":
                return {"code": 0, "data": {"enabled": True, "claimed_today": True}}
            if path == "/api/v1/lottery":
                return {"code": 0, "data": {"enabled": True, "available_tickets": 2, "daily_limit": 5, "draws_today": 0}}
            if path == "/api/v1/lottery/blind-box":
                return {"code": 0, "data": {"enabled": True, "available": 1}}
            if path == "/api/v1/user/aff":
                return {"code": 0, "data": {"aff_quota": 1.5, "aff_count": 2}}
            if path == "/api/v1/user/welfare":
                return {"code": 0, "data": {"rebate": {"enabled": True, "spent": 0, "rebated": 0}}}
            return FakeResponse({}, status=404)

        client, transport = self.client(handler)
        result = MODULE.run_account(1, self.account(), client, query_only=True)
        self.assertEqual(result.status, "QUERY")
        self.assertTrue(all(method == "GET" for method, _, _ in transport.calls))
        statuses = {row["name"]: row["status"] for row in result.tasks}
        self.assertEqual(statuses["lottery"], "QUERY")
        self.assertEqual(statuses["blindbox"], "QUERY")
        self.assertEqual(statuses["affiliate"], "QUERY")
        self.assertEqual(statuses["welfare"], "INFO")

    def test_lottery_no_ticket_and_daily_limit_are_neutral(self):
        def make_client(lottery_data):
            def handler(method, url, kwargs):
                path = url.split("https://xingchi.example", 1)[1]
                if path == "/api/v1/user/checkin":
                    return {"code": 0, "data": {"enabled": True, "claimed_today": True}}
                if path == "/api/v1/lottery":
                    return {"code": 0, "data": lottery_data}
                if path == "/api/v1/lottery/blind-box":
                    return FakeResponse({}, status=404)
                if path == "/api/v1/user/aff":
                    return FakeResponse({}, status=404)
                if path == "/api/v1/user/welfare":
                    return FakeResponse({}, status=404)
                return FakeResponse({}, status=404)

            return self.client(handler)

        client, transport = make_client({"enabled": True, "available_tickets": 0})
        result = MODULE.run_account(1, self.account(), client)
        tasks = {row["name"]: row for row in result.tasks}
        self.assertEqual(tasks["lottery"]["status"], "DONE")
        self.assertTrue(tasks["lottery"]["ok"])
        self.assertFalse(any(m == "POST" and "lottery/draw" in u for m, u, _ in transport.calls))

        client, transport = make_client(
            {"enabled": True, "available_tickets": 3, "daily_limit": 1, "draws_today": 1}
        )
        result = MODULE.run_account(1, self.account(), client)
        tasks = {row["name"]: row for row in result.tasks}
        self.assertEqual(tasks["lottery"]["status"], "DONE")
        self.assertFalse(any(m == "POST" and "lottery/draw" in u for m, u, _ in transport.calls))

    def test_lottery_busy_and_error_are_reported(self):
        def handler(method, url, kwargs):
            path = url.split("https://xingchi.example", 1)[1]
            if path == "/api/v1/user/checkin":
                return {"code": 0, "data": {"enabled": True, "claimed_today": True}}
            if path == "/api/v1/lottery":
                return {"code": 0, "data": {"enabled": True, "available_tickets": 1}}
            if path == "/api/v1/lottery/draw":
                return {"code": "LOTTERY_BUSY", "message": "上一次抽奖还在处理"}
            return FakeResponse({}, status=404)

        client, _ = self.client(handler)
        result = MODULE.run_account(1, self.account(), client)
        tasks = {row["name"]: row for row in result.tasks}
        self.assertEqual(tasks["lottery"]["status"], "ERROR")
        self.assertIn("还在处理", tasks["lottery"]["message"])

    def test_blindbox_disabled_and_no_chance(self):
        def handler(method, url, kwargs):
            path = url.split("https://xingchi.example", 1)[1]
            if path == "/api/v1/user/checkin":
                return {"code": 0, "data": {"enabled": True, "claimed_today": True}}
            if path == "/api/v1/lottery":
                return FakeResponse({}, status=404)
            if path == "/api/v1/lottery/blind-box":
                return {"code": 0, "data": {"enabled": False, "available": 0}}
            if path == "/api/v1/user/aff":
                return FakeResponse({}, status=404)
            if path == "/api/v1/user/welfare":
                return FakeResponse({}, status=404)
            return FakeResponse({}, status=404)

        client, _ = self.client(handler)
        result = MODULE.run_account(1, self.account(), client)
        tasks = {row["name"]: row for row in result.tasks}
        self.assertEqual(tasks["blindbox"]["status"], "INACTIVE")

        def handler2(method, url, kwargs):
            path = url.split("https://xingchi.example", 1)[1]
            if path == "/api/v1/user/checkin":
                return {"code": 0, "data": {"enabled": True, "claimed_today": True}}
            if path == "/api/v1/lottery":
                return FakeResponse({}, status=404)
            if path == "/api/v1/lottery/blind-box":
                return {"code": 0, "data": {"enabled": True, "available": 1}}
            if path == "/api/v1/lottery/blind-box/open":
                return {"code": "BLIND_BOX_NO_CHANCE", "message": "暂无盲盒"}
            if path == "/api/v1/user/aff":
                return FakeResponse({}, status=404)
            if path == "/api/v1/user/welfare":
                return FakeResponse({}, status=404)
            return FakeResponse({}, status=404)

        client, _ = self.client(handler2)
        result = MODULE.run_account(1, self.account(), client)
        tasks = {row["name"]: row for row in result.tasks}
        self.assertEqual(tasks["blindbox"]["status"], "ERROR")
        self.assertIn("暂无盲盒", tasks["blindbox"]["message"])

    def test_affiliate_no_quota_does_not_post(self):
        def handler(method, url, kwargs):
            path = url.split("https://xingchi.example", 1)[1]
            if path == "/api/v1/user/checkin":
                return {"code": 0, "data": {"enabled": True, "claimed_today": True}}
            if path == "/api/v1/user/aff":
                return {"code": 0, "data": {"aff_quota": 0, "aff_count": 3, "aff_frozen_quota": 0.5}}
            return FakeResponse({}, status=404)

        client, transport = self.client(handler)
        result = MODULE.run_account(1, self.account(), client)
        tasks = {row["name"]: row for row in result.tasks}
        self.assertEqual(tasks["affiliate"]["status"], "DONE")
        self.assertIn("没有可转入额度", tasks["affiliate"]["message"])
        self.assertFalse(any(m == "POST" and "aff/transfer" in u for m, u, _ in transport.calls))

    def test_404_task_endpoints_are_skipped_without_failing_checkin(self):
        def handler(method, url, kwargs):
            path = url.split("https://xingchi.example", 1)[1]
            if path == "/api/v1/user/checkin":
                return {"code": 0, "data": {"enabled": True, "claimed_today": True, "amount": 1}}
            return FakeResponse({}, status=404)

        client, _ = self.client(handler)
        result = MODULE.run_account(1, self.account(), client)
        self.assertEqual(result.status, "ALREADY")
        self.assertTrue(result.ok)
        self.assertEqual(result.reward_total, Decimal("1"))
        for row in result.tasks:
            self.assertEqual(row["status"], "SKIPPED")


class RefreshTokenTests(unittest.TestCase):
    def test_parse_accounts_with_refresh_json_and_pipe(self):
        accounts = MODULE.parse_accounts(
            json.dumps([{"name": "j", "token": "t1", "refresh_token": "r1"}])
        )
        self.assertEqual(accounts[0].refresh, "r1")
        accounts = MODULE.parse_accounts("主号|t2|r2\n备号|t3")
        self.assertEqual(accounts[0].refresh, "r2")
        self.assertEqual(accounts[1].refresh, "")

    def test_jwt_expiry(self):
        import base64

        payload = base64.urlsafe_b64encode(json.dumps({"exp": 2000000000}).encode()).decode().rstrip("=")
        token = "a.%s.c" % payload
        self.assertEqual(MODULE.jwt_expiry(token), 2000000000)
        self.assertEqual(MODULE.jwt_expiry("not-a-jwt"), 0)

    def test_401_triggers_refresh_and_retries(self):
        state = {"refreshed": False}

        def handler(method, url, kwargs):
            path = url.split("https://xingchi.example", 1)[1]
            if path == "/api/v1/auth/refresh":
                state["refreshed"] = True
                return {"code": 0, "data": {"access_token": "new-token", "refresh_token": "new-refresh"}}
            if path == "/api/v1/user/checkin":
                auth = kwargs.get("headers", {}).get("Authorization", "")
                if auth != "Bearer new-token":
                    return FakeResponse({"code": 401, "message": "expired"}, status=401)
                return {"code": 0, "data": {"enabled": True, "claimed_today": True, "amount": 1}}
            return FakeResponse({}, status=404)

        transport = RoutingTransport(handler)
        client = MODULE.XingchiClient(
            api_base="https://xingchi.example", wait_seconds=0, session_factory=transport
        )
        account = MODULE.Account("测试", "old-token", "rt-1")
        status, payload, parsed = client.status(account)
        self.assertTrue(state["refreshed"])
        self.assertEqual(status, 200)
        self.assertTrue(parsed.claimed_today)
        self.assertEqual(client._tokens["old-token"], "new-token")
        self.assertEqual(client._refreshed_refresh["old-token"], "new-refresh")

    def test_expired_jwt_refreshes_before_request(self):
        import base64

        old_payload = base64.urlsafe_b64encode(json.dumps({"exp": 1}).encode()).decode().rstrip("=")
        old_token = "a.%s.c" % old_payload
        calls = []

        def handler(method, url, kwargs):
            path = url.split("https://xingchi.example", 1)[1]
            calls.append((method, path, kwargs.get("headers", {}).get("Authorization")))
            if path == "/api/v1/auth/refresh":
                return {"code": 0, "data": {"access_token": "fresh-token"}}
            if path == "/api/v1/user/checkin":
                return {"code": 0, "data": {"enabled": True, "claimed_today": False, "amount": 2}}
            return FakeResponse({}, status=404)

        client = MODULE.XingchiClient(
            api_base="https://xingchi.example",
            wait_seconds=0,
            session_factory=RoutingTransport(handler),
        )
        status, payload, parsed = client.status(MODULE.Account("测试", old_token, "rt-1"))
        self.assertEqual(status, 200)
        self.assertEqual(calls[0][1], "/api/v1/auth/refresh")
        self.assertEqual(calls[1][2], "Bearer fresh-token")

    def test_no_refresh_token_returns_401(self):
        def handler(method, url, kwargs):
            if url.endswith("/api/v1/user/checkin"):
                return FakeResponse({"code": 401}, status=401)
            return FakeResponse({}, status=404)

        client = MODULE.XingchiClient(
            api_base="https://xingchi.example",
            wait_seconds=0,
            session_factory=RoutingTransport(handler),
        )
        with self.assertRaises(MODULE.SessionExpired):
            client.status(MODULE.Account("测试", "old-token"))


if __name__ == "__main__":
    unittest.main()
