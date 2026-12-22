import base64
import hashlib
import json
import re
from datetime import date, time, timedelta
from decimal import Decimal
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.core import mail
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from schedule import engine
from schedule.models import Adjustment, Contract, Day, Extra, Holiday, Trip, Vacation

from . import mcp, tools
from .models import AuthorizationCode, Client, Connection

TODAY = date(2026, 10, 8)  # a Thursday; the contract starts on Thursday 1 October
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
TRACKED = [Day, Extra, Vacation, Trip, Holiday, Adjustment]


class OAuthMixin:
    def register(self, **data):
        body = {"redirect_uris": [REDIRECT], "client_name": "Claude", "token_endpoint_auth_method": "none", **data}
        return self.client.post(reverse("connect:register"), json.dumps(body), content_type="application/json")

    def authorize_url(self, client_id, **params):
        query = {"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT, "state": "xyz",
                 "code_challenge": CHALLENGE, "code_challenge_method": "S256", "scope": "nani",
                 "resource": "http://testserver/mcp", **params}
        return reverse("connect:authorize") + "?" + "&".join(f"{k}={v}" for k, v in query.items())

    def connect(self, user):
        """The whole flow an assistant goes through; returns the token response."""
        client_id = self.register().json()["client_id"]
        self.client.force_login(user)
        allowed = self.client.post(self.authorize_url(client_id), {"allow": "1"})
        code = parse_qs(urlsplit(allowed["Location"]).query)["code"][0]
        self.client.logout()
        return self.client.post(reverse("connect:token"), {
            "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT, "client_id": client_id,
            "code_verifier": VERIFIER,
        }).json() | {"client_id": client_id}


class OAuthTests(OAuthMixin, TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="pat@example.com", name="Pat")

    def test_discovery(self):
        response = self.client.post("/mcp", "{}", content_type="application/json")
        self.assertEqual(response.status_code, 401)
        self.assertIn('resource_metadata="http://testserver/.well-known/oauth-protected-resource/mcp"', response["WWW-Authenticate"])
        resource = self.client.get("/.well-known/oauth-protected-resource/mcp").json()
        self.assertEqual(resource["resource"], "http://testserver/mcp")
        self.assertEqual(resource["authorization_servers"], ["http://testserver"])
        server = self.client.get("/.well-known/oauth-authorization-server").json()
        self.assertEqual(server["issuer"], "http://testserver")
        self.assertEqual(server["registration_endpoint"], "http://testserver/oauth/register")
        self.assertEqual(server["code_challenge_methods_supported"], ["S256"])

    def test_full_flow_and_refresh(self):
        registered = self.register()
        self.assertEqual(registered.status_code, 201)
        client_id = registered.json()["client_id"]
        self.assertNotIn("client_secret", registered.json())

        # Not logged in: first the emailed-code login, then back here.
        url = self.authorize_url(client_id)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(reverse("accounts:login") + "?next="))

        self.client.force_login(self.user)
        consent = self.client.get(url)
        self.assertContains(consent, "Connect Claude?")
        self.assertContains(consent, "claude.ai")
        allowed = self.client.post(url, {"allow": "1"})
        params = parse_qs(urlsplit(allowed["Location"]).query)
        self.assertTrue(allowed["Location"].startswith(REDIRECT + "?"))
        self.assertEqual(params["state"], ["xyz"])

        token_request = {"grant_type": "authorization_code", "code": params["code"][0], "redirect_uri": REDIRECT,
                         "client_id": client_id, "code_verifier": VERIFIER}
        tokens = self.client.post(reverse("connect:token"), token_request).json()
        self.assertEqual(tokens["token_type"], "Bearer")
        self.assertEqual(tokens["expires_in"], 3600)
        # Codes work once.
        self.assertEqual(self.client.post(reverse("connect:token"), token_request).json()["error"], "invalid_grant")

        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        auth = {"HTTP_AUTHORIZATION": f"Bearer {tokens['access_token']}"}
        self.assertEqual(self.client.post("/mcp", ping, content_type="application/json", **auth).json()["result"], {})

        refreshed = self.client.post(reverse("connect:token"), {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id}).json()
        self.assertNotEqual(refreshed["access_token"], tokens["access_token"])
        # The old tokens stop working.
        self.assertEqual(self.client.post("/mcp", ping, content_type="application/json", **auth).status_code, 401)
        old_refresh = self.client.post(reverse("connect:token"), {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id})
        self.assertEqual(old_refresh.json()["error"], "invalid_grant")
        self.assertEqual(Connection.objects.count(), 1)

    def test_pkce_is_required_and_checked(self):
        client_id = self.register().json()["client_id"]
        self.client.force_login(self.user)
        refused = self.client.get(self.authorize_url(client_id, code_challenge_method="plain"))
        self.assertIn("error=invalid_request", refused["Location"])
        allowed = self.client.post(self.authorize_url(client_id), {"allow": "1"})
        code = parse_qs(urlsplit(allowed["Location"]).query)["code"][0]
        wrong = self.client.post(reverse("connect:token"), {"grant_type": "authorization_code", "code": code, "client_id": client_id,
                                                            "redirect_uri": REDIRECT, "code_verifier": "w" * 64})
        self.assertEqual(wrong.json()["error"], "invalid_grant")

    def test_deny(self):
        client_id = self.register().json()["client_id"]
        self.client.force_login(self.user)
        denied = self.client.post(self.authorize_url(client_id), {"deny": "1"})
        self.assertIn("error=access_denied", denied["Location"])
        self.assertFalse(AuthorizationCode.objects.exists())

    def test_unknown_redirect_is_never_followed(self):
        client_id = self.register().json()["client_id"]
        self.client.force_login(self.user)
        response = self.client.get(self.authorize_url(client_id, redirect_uri="https://evil.example.com/cb"))
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "Can't connect this app", status_code=400)

    def test_registration_rules(self):
        self.assertEqual(self.register(redirect_uris=["http://example.com/cb"]).json()["error"], "invalid_redirect_uri")
        self.assertEqual(self.register(redirect_uris=["http://localhost:6274/cb"]).status_code, 201)
        confidential = self.register(token_endpoint_auth_method="client_secret_post").json()
        self.assertIn("client_secret", confidential)
        bad = self.client.post(reverse("connect:token"), {"grant_type": "refresh_token", "client_id": confidential["client_id"], "client_secret": "nope"})
        self.assertEqual(bad.status_code, 401)
        with mock.patch("connect.oauth.REGISTRATIONS_PER_HOUR", 2):  # two registered above
            self.assertEqual(self.register().status_code, 429)

    def test_assistants_page_and_disconnect(self):
        nanny = User.objects.create_user(email="nanny@example.com", name="Nina", role="nanny")
        tokens = self.connect(nanny)
        self.connect(self.user)
        self.client.force_login(nanny)
        page = self.client.get(reverse("connect:assistants"))
        self.assertContains(page, "http://testserver/mcp")
        self.assertEqual([c.user for c in page.context["connections"]], [nanny])  # only their own
        parents = Connection.objects.get(user=self.user)
        self.assertEqual(self.client.post(reverse("connect:connection_remove", args=[parents.pk])).status_code, 404)

        self.client.force_login(self.user)  # parents see and remove all of them
        self.assertEqual(len(self.client.get(reverse("connect:assistants")).context["connections"]), 2)
        self.client.post(reverse("connect:connection_remove", args=[Connection.objects.get(user=nanny).pk]))
        response = self.client.post("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, content_type="application/json",
                                    HTTP_AUTHORIZATION=f"Bearer {tokens['access_token']}")
        self.assertEqual(response.status_code, 401)
        self.assertIn('error="invalid_token"', response["WWW-Authenticate"])

    def test_deactivated_person_and_expired_token(self):
        tokens = self.connect(self.user)
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        auth = {"HTTP_AUTHORIZATION": f"Bearer {tokens['access_token']}"}
        User.objects.update(is_active=False)
        self.assertEqual(self.client.post("/mcp", ping, content_type="application/json", **auth).status_code, 401)
        User.objects.update(is_active=True)
        self.assertEqual(self.client.post("/mcp", ping, content_type="application/json", **auth).status_code, 200)
        Connection.objects.update(access_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.client.post("/mcp", ping, content_type="application/json", **auth).status_code, 401)

    def test_revoke_endpoint(self):
        tokens = self.connect(self.user)
        self.client.post(reverse("connect:revoke"), {"token": tokens["refresh_token"], "client_id": tokens["client_id"]})
        self.assertFalse(Connection.objects.exists())

    def test_unused_registrations_are_cleaned_up(self):
        self.register()
        Client.objects.update(created_at=timezone.now() - timedelta(days=2))
        self.register()
        self.assertEqual(Client.objects.count(), 1)


class ToolsCase(OAuthMixin, TestCase):
    def setUp(self):
        patcher = mock.patch("django.utils.timezone.localdate", return_value=TODAY)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.parent = User.objects.create_user(email="pat@example.com", name="Pat Parent")
        self.nanny = User.objects.create_user(email="nina@example.com", name="Nina Nanny", role="nanny")
        self.contract = Contract.objects.create(start_date=date(2026, 10, 1), nanny=self.nanny)
        self.tokens = {u.pk: self.connect(u)["access_token"] for u in (self.parent, self.nanny)}

    def rpc(self, method, params=None, user=None):
        body = {"jsonrpc": "2.0", "id": 1, "method": method, **({"params": params} if params is not None else {})}
        token = self.tokens[(user or self.parent).pk]
        return self.client.post("/mcp", body, content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {token}")

    def call(self, tool, user=None, **arguments):
        result = self.rpc("tools/call", {"name": tool, "arguments": arguments}, user).json()["result"]
        self.assertFalse(result.get("isError"), result["content"][0]["text"])
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        return result["structuredContent"]

    def fails(self, expected, tool, user=None, **arguments):
        before = self.data()
        result = self.rpc("tools/call", {"name": tool, "arguments": arguments}, user).json()["result"]
        self.assertTrue(result.get("isError"), result)
        self.assertIn(expected, result["content"][0]["text"])
        self.assertEqual(self.data(), before)  # a failed call changes nothing

    def data(self):
        """Everything stored, without ids and times of saving."""
        skip = {"id", "updated_at", "created_at", "decided_at"}
        return {m.__name__: sorted(
            (tuple((k, str(v)) for k, v in row.items() if k not in skip) for row in m.objects.values()),
        ) for m in TRACKED}


class ProtocolTests(ToolsCase):
    def test_handshake(self):
        init = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}}).json()["result"]
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        self.assertEqual(init["serverInfo"]["name"], "nani")
        self.assertIn("Pat Parent, a parent", init["instructions"])
        self.assertIn("Nina Nanny, the nanny", self.rpc("initialize", {}, self.nanny).json()["result"]["instructions"])
        self.assertEqual(self.rpc("initialize", {"protocolVersion": "1999-01-01"}).json()["result"]["protocolVersion"], mcp.PROTOCOL_VERSIONS[0])
        self.assertEqual(self.rpc("resources/list").json()["error"]["code"], -32601)
        self.assertEqual(self.rpc("tools/list", [1]).json()["error"]["code"], -32602)
        self.assertEqual(self.client.get("/mcp").status_code, 405)

    def test_instructions_fit(self):
        for user in (self.parent, self.nanny):
            self.assertLess(len(mcp.instructions(user)), 2048)  # some assistants cut them off there

    def test_descriptions_only_name_existing_tools(self):
        words = mcp.instructions(self.parent)
        for t in tools.TOOLS.values():
            words += json.dumps(t["spec"])
        named = set(re.findall(r"\b(?:get|add|remove|change|edit|plan|confirm|decide|adjust)_[a-z_]+\b", words))
        self.assertEqual(named - set(tools.TOOLS), set())

    def test_tools_by_role(self):
        def names(user):
            return {t["name"] for t in self.rpc("tools/list", user=user).json()["result"]["tools"]}

        both = {"get_overview", "get_days", "confirm_days", "edit_day", "add_engagement", "change_engagement",
                "remove_engagement", "get_trips", "add_trip", "change_trip", "remove_trip", "get_vacation",
                "add_vacation", "remove_vacation"}
        parents = {"get_month", "plan_days", "get_holidays", "add_holiday", "remove_holiday", "decide_vacation",
                   "adjust_time_account", "remove_adjustment"}
        self.assertEqual(names(self.nanny), both)
        self.assertEqual(names(self.parent), both | parents)
        for name in parents:
            self.fails("Only the parents", name, self.nanny)

    def test_arguments_are_checked(self):
        self.fails("Unknown argument: worked_to", "edit_day", date="2026-10-07", worked_from="15:00", worked_to="20:00")
        self.fails("Missing: purpose", "add_trip", date="2026-10-07", km=3)
        self.fails("date like", "edit_day", date="yesterday", type="sick")
        self.fails("time like", "edit_day", date="2026-10-07", worked_from="15:00", worked_until="25:00")
        self.fails("time like", "edit_day", date="2026-10-07", worked_from="15:00", worked_until="7pm")
        self.fails("one of: regular, sick", "edit_day", date="2026-10-07", type="vacation")
        self.fails("must be true or false", "confirm_days", all_past="yes")
        self.fails("an integer", "remove_trip", trip_id="7")
        self.fails("no trip with id 99", "remove_trip", trip_id=99)
        self.fails("month like", "get_trips", month="2026-13")

    def test_rate_limit(self):
        with mock.patch.object(mcp, "CALLS_PER_MINUTE", 2):
            self.rpc("ping")
            self.rpc("ping")
            self.assertEqual(self.rpc("ping").status_code, 429)


class SameAsTheAppTests(ToolsCase):
    """Each change is made once on the web page and once with the tool: the stored data and the
    emails have to be identical."""

    def reset(self):
        for model in TRACKED:
            model.objects.all().delete()
        mail.outbox.clear()

    def compare(self, user, url, post, tool, arguments, prepare=lambda: None):
        outcomes = []
        for way in ("web", "tool"):
            self.reset()
            item = prepare()
            fill = {k: (item.pk if v == "PK" else v) for k, v in arguments.items()}
            if way == "web":
                self.client.force_login(user)
                target = url(item) if callable(url) else url
                self.assertEqual(self.client.post(target, post).status_code, 302)
                self.client.logout()
            else:
                self.call(tool, user, **fill)
            outcomes.append((self.data(), [(m.subject, m.body, m.to) for m in mail.outbox]))
        self.assertEqual(outcomes[0], outcomes[1])
        return outcomes[0]

    def day(self, value):
        return reverse("schedule:day", args=[value])

    def test_worked_times(self):
        for user in (self.nanny, self.parent):
            plan = {"planned_start": "15:00", "planned_end": "19:00"} if user.is_parent else {}
            data, _ = self.compare(
                user, self.day("2026-10-07"),
                {"kind": "regular", **plan, "actual_start": "14:00", "actual_end": "20:30", "break_minutes": "", "note": "Late"},
                "edit_day", {"date": "2026-10-07", "worked_from": "14:00", "worked_until": "20:30", "note": "Late"},
            )
            self.assertEqual(len(data["Day"]), 1)

    def test_sick_keeps_the_rest_of_the_day(self):
        def prepare():
            return Day.objects.create(date=date(2026, 10, 9), planned_start=time(13), planned_end=time(18), note="Swimming")

        _, emails = self.compare(
            self.parent, self.day("2026-10-09"),
            {"kind": "sick", "planned_start": "13:00", "planned_end": "18:00", "note": "Swimming"},
            "edit_day", {"date": "2026-10-09", "type": "sick"}, prepare,
        )
        self.assertEqual(len(emails), 1)
        _, emails = self.compare(self.nanny, self.day("2026-10-09"), {"kind": "sick", "note": "Swimming"},
                                 "edit_day", {"date": "2026-10-09", "type": "sick"}, prepare)
        self.assertEqual(emails, [])

    def test_clearing_everything_removes_the_row(self):
        data, _ = self.compare(
            self.nanny, self.day("2026-10-07"), {"kind": "regular"},
            "edit_day", {"date": "2026-10-07", "clear": ["worked_times", "note", "break_minutes"]},
            lambda: Day.objects.create(date=date(2026, 10, 7), actual_start=time(15), actual_end=time(16), break_minutes=5, note="x"),
        )
        self.assertEqual(data["Day"], [])

    def test_confirm(self):
        def prepare():
            Day.objects.create(date=date(2026, 10, 2), kind="not_needed")
            Day.objects.create(date=date(2026, 10, 5), planned_start=time(12), planned_end=time(19), note="Early")
            Day.objects.create(date=date(2026, 10, 6), actual_start=time(15), actual_end=time(20))

        data, _ = self.compare(self.nanny, reverse("schedule:confirm_all"), {}, "confirm_days", {"all_past": True}, prepare)
        self.assertEqual(len(data["Day"]), 5)
        self.compare(self.nanny, self.day("2026-10-08"), {"confirm": "1"}, "confirm_days", {"dates": ["2026-10-08"]})

    def test_plan(self):
        def prepare():
            Day.objects.create(date=date(2026, 10, 6), actual_start=time(15), actual_end=time(20), note="old")
            Day.objects.create(date=date(2026, 10, 13), kind="sick", note="old")

        cases = [
            ({"action": "not_needed", "note": "Away"}, {"action": "not_needed", "note": "Away"}),
            ({"action": "times", "planned_start": "13:00", "planned_end": "18:00", "include_weekends": "on"},
             {"action": "times", "planned_from": "13:00", "planned_until": "18:00", "include_non_working_days": True}),
            ({"action": "reset"}, {"action": "normal"}),
        ]
        for post, arguments in cases:
            _, emails = self.compare(
                self.parent, reverse("schedule:plan"), {"bulk": "1", "start": "2026-10-05", "end": "2026-10-18", **post},
                "plan_days", {"from_date": "2026-10-05", "until_date": "2026-10-18", **arguments}, prepare,
            )
            self.assertEqual(len(emails), 1)

    def test_holidays(self):
        self.compare(self.parent, reverse("schedule:plan"), {"holiday": "1", "date": "2026-12-25", "name": "Christmas"},
                     "add_holiday", {"date": "2026-12-25", "name": "Christmas"})
        made = []

        def prepare():
            made.append(Holiday.objects.create(date=date(2026, 12, 25), name="Christmas"))
            return made[-1]

        self.reset()
        prepare()
        self.client.force_login(self.parent)
        self.client.post(reverse("schedule:plan"), {"delete_holiday": made[-1].pk})
        web = [m.body for m in mail.outbox]
        self.reset()
        self.call("remove_holiday", holiday_id=prepare().pk)
        self.assertEqual([m.body for m in mail.outbox], web)
        self.assertEqual(len(web), 1)
        self.assertFalse(Holiday.objects.exists())

    def test_engagements(self):
        for kind, end, settlement in (("evening", "23:30", "paid"), ("evening", "01:00", "time_off"), ("overnight", "08:00", "time_off")):
            self.compare(
                self.nanny, reverse("schedule:extra_new"),
                {"date": "2026-10-07", "kind": kind, "start": "19:00", "end": end, "settlement": settlement, "note": "Theatre"},
                "add_engagement",
                {"date": "2026-10-07", "kind": kind, "start": "19:00", "end": end, "compensation": settlement, "note": "Theatre"},
            )

        def prepare():
            return Extra.objects.create(date=date(2026, 10, 7), start=time(19), end=time(22), settlement="paid", note="Cinema")

        def url(extra):
            return reverse("schedule:extra", args=[extra.pk])

        self.compare(self.parent, url,
                     {"date": "2026-10-07", "kind": "evening", "start": "19:00", "end": "23:00", "settlement": "paid", "note": "Cinema"},
                     "change_engagement", {"engagement_id": "PK", "end": "23:00"}, prepare)
        self.compare(self.parent, url, {"delete": "1"}, "remove_engagement", {"engagement_id": "PK"}, prepare)

    def test_trips(self):
        self.compare(self.nanny, reverse("schedule:trips"), {"date": "2026-10-07", "purpose": "Swimming", "km": "8.4"},
                     "add_trip", {"date": "2026-10-07", "purpose": "Swimming", "km": 8.4})

        def prepare():
            return Trip.objects.create(date=date(2026, 10, 7), purpose="Swimming", km=Decimal("8.4"))

        def url(trip):
            return reverse("schedule:trip", args=[trip.pk])

        self.compare(self.parent, url, {"date": "2026-10-07", "purpose": "Swimming", "km": "9"},
                     "change_trip", {"trip_id": "PK", "km": 9}, prepare)
        self.compare(self.parent, url, {"delete": "1"}, "remove_trip", {"trip_id": "PK"}, prepare)

    def test_vacation(self):
        post = {"start_date": "2026-11-02", "end_date": "2026-11-06", "note": "Sun"}
        arguments = {"from_date": "2026-11-02", "until_date": "2026-11-06", "note": "Sun"}
        for user, emails_sent in ((self.nanny, 1), (self.parent, 0)):
            _, emails = self.compare(user, reverse("schedule:vacation"), post, "add_vacation", arguments)
            self.assertEqual(len(emails), emails_sent)

        def prepare():
            return Vacation.objects.create(start_date=date(2026, 11, 2), end_date=date(2026, 11, 6), requested_by=self.nanny)

        def url(vac):
            return reverse("schedule:vacation_action", args=[vac.pk])

        for action, decision in (("approve", "approve"), ("reject", "decline")):
            _, emails = self.compare(self.parent, url, {"action": action},
                                     "decide_vacation", {"vacation_id": "PK", "decision": decision}, prepare)
            self.assertEqual(emails[0][2], [self.nanny.email])
        self.compare(self.nanny, url, {"action": "cancel"}, "remove_vacation", {"vacation_id": "PK"}, prepare)

    def test_adjustments(self):
        for kind, hours in (("payout", "2.5"), ("correction", "-1.25")):
            self.compare(self.parent, reverse("schedule:month_of", args=[2026, 10]),
                         {"date": "2026-10-07", "kind": kind, "hours": hours, "note": "ok"},
                         "adjust_time_account", {"date": "2026-10-07", "kind": kind, "hours": float(hours), "note": "ok"})


class ToolTests(ToolsCase):
    def test_overview(self):
        Vacation.objects.create(start_date=date(2026, 11, 2), end_date=date(2026, 11, 3), requested_by=self.nanny)
        overview = self.call("get_overview")
        self.assertEqual((overview["now"]["date"], overview["now"]["weekday"]), ("2026-10-08", "Thursday"))
        self.assertEqual(overview["normal_schedule"]["times"], "15:00–19:00")
        self.assertEqual(len(overview["days_to_confirm"]), 5)
        self.assertEqual(overview["vacation_requests"][0]["vacation_days_used"], 2)
        self.assertEqual(overview["contract_terms"][0]["monthly_salary_eur"], 2166.67)

    def test_the_nanny_never_sees_pay(self):
        Extra.objects.create(date=date(2026, 10, 7), start=time(19), end=time(22), settlement="paid")
        Trip.objects.create(date=date(2026, 10, 7), purpose="Swimming", km=8)
        for tool in ("get_overview", "get_days", "get_trips", "get_vacation"):
            self.assertNotIn("eur", json.dumps(self.call(tool, self.nanny)), tool)
        self.assertIn("pay_eur", json.dumps(self.call("get_days")))

    def test_days(self):
        Day.objects.create(date=date(2026, 10, 5), actual_start=time(15), actual_end=time(20))
        Day.objects.create(date=date(2026, 10, 6), kind="not_needed")
        Extra.objects.create(date=date(2026, 10, 7), start=time(20), end=time(1), settlement="time_off")
        Trip.objects.create(date=date(2026, 10, 7), purpose="Swimming", km=Decimal("8.4"))
        Holiday.objects.create(date=date(2026, 10, 9), name="Test day")
        week = self.call("get_days")
        self.assertEqual((week["from_date"], week["until_date"]), ("2026-10-05", "2026-10-11"))
        monday, tuesday, wednesday, thursday, friday, saturday, _ = week["days"]
        self.assertEqual((monday["worked"], monday["time_account_change"], monday["shown_as"]), ("15:00–20:00", "+1h", "Worked"))
        self.assertEqual((tuesday["status"], tuesday["planned"], tuesday["owed"], tuesday["time_account_change"]), ("not_needed", None, "4h", "−4h"))
        self.assertEqual((wednesday["needs_confirmation"], wednesday["worked"], wednesday["hours_counted"]), (True, None, "4h"))
        self.assertEqual((wednesday["engagements"][0]["added_to_time_account"], wednesday["trips"][0]["km"]), ("5h", 8.4))
        self.assertTrue(thursday["expected_only"])
        self.assertEqual((friday["shown_as"], friday["owed"], saturday["status"]), ("Test day", "0h", "off"))
        self.assertEqual(week["totals"]["time_account_change_so_far"], "+2h")
        self.assertEqual(self.call("get_overview")["time_account"], "+2h")
        self.fails("at most", "get_days", from_date="2026-01-01", until_date="2026-12-31")

    def test_month_matches_the_page(self):
        Extra.objects.create(date=date(2026, 10, 7), kind="overnight", start=time(19), end=time(8))
        Trip.objects.create(date=date(2026, 10, 7), purpose="Swimming", km=10)
        Adjustment.objects.create(date=date(2026, 10, 7), minutes=-60, paid_out=True)
        month = self.call("get_month", month="2026-10")
        s = engine.month_summary(2026, 10)
        self.assertEqual(month["pay_eur"]["to_transfer_before_deductions"], float(s.total))
        self.assertEqual(month["pay_eur"]["evenings_and_overnights"], 175.0)
        self.assertEqual(month["hours"]["time_account_at_end"], "−1h")
        self.assertFalse(month["month_is_over"])
        self.call("remove_adjustment", adjustment_id=month["adjustments"][0]["adjustment_id"])
        self.assertFalse(Adjustment.objects.exists())

    def test_edit_day_keeps_what_is_not_given(self):
        self.call("edit_day", self.nanny, date="2026-10-07", worked_from="15:00", worked_until="20:00", note="Homework")
        self.call("edit_day", self.nanny, date="2026-10-07", break_minutes=15)
        day = Day.objects.get()
        self.assertEqual((day.actual_end, day.break_minutes, day.note, day.updated_by), (time(20), 15, "Homework", self.nanny))
        result = self.call("edit_day", self.nanny, date="2026-10-07", type="sick")
        self.assertIn("clear them with edit_day", result["day"]["warning"])
        self.fails("both worked_from and worked_until", "edit_day", date="2026-10-07", worked_from="14:00")
        self.fails("Nothing to change", "edit_day", date="2026-10-07")
        self.fails("not both", "edit_day", date="2026-10-07", note="x", clear=["note"])
        self.assertIn("hasn't happened", self.call("edit_day", date="2026-10-12", worked_from="15:00", worked_until="18:00")["day"]["warning"])

    def test_nanny_cannot_override_a_not_needed_day(self):
        Day.objects.create(date=date(2026, 10, 9), kind="not_needed")
        self.fails("only they can change", "edit_day", self.nanny, date="2026-10-09", type="sick")

    def test_confirm_says_why_not(self):
        Day.objects.create(date=date(2026, 10, 6), actual_start=time(15), actual_end=time(20))
        result = self.call("confirm_days", dates=["2026-10-04", "2026-10-06", "2026-10-07", "2026-10-09", "2026-09-30"])
        self.assertEqual([d["date"] for d in result["confirmed"]], ["2026-10-07"])
        reasons = {d["date"]: d["reason"] for d in result["skipped"]}
        self.assertIn("day off", reasons["2026-10-04"])
        self.assertIn("15:00–20:00", reasons["2026-10-06"])
        self.assertIn("hasn't happened", reasons["2026-10-09"])
        self.assertIn("No contract", reasons["2026-09-30"])
        self.fails("either dates or all_past", "confirm_days")

    def test_plan_days(self):
        one = self.call("plan_days", from_date="2026-10-12", action="not_needed")
        self.assertEqual((one["changed_days"], one["nanny_emailed"], one["days"][0]["time_account_change"]), (1, True, "−4h"))
        self.assertFalse(self.call("plan_days", from_date="2026-10-12", action="not_needed")["nanny_emailed"])
        self.fails("include_non_working_days", "plan_days", from_date="2026-10-10", action="times", planned_from="10:00", planned_until="12:00")
        self.fails("Enter both times", "plan_days", from_date="2026-10-12", action="times", planned_from="10:00")
        self.fails("only go with action=times", "plan_days", from_date="2026-10-12", action="normal", planned_from="10:00")
        self.fails("until_date: This is before", "plan_days", from_date="2026-10-12", until_date="2026-10-11", action="normal")
        Vacation.objects.create(start_date=date(2026, 10, 13), end_date=date(2026, 10, 13), status="approved")
        self.assertIn("stay that", self.call("plan_days", from_date="2026-10-13", action="not_needed")["note"])

    def test_engagements(self):
        self.fails("paid or time_off", "add_engagement", date="2026-10-07", kind="evening", start="19:00", end="22:00")
        overnight = self.call("add_engagement", date="2026-10-07", kind="overnight", start="19:00", end="08:00")
        self.assertEqual((overnight["engagement"]["pay_eur"], overnight["engagement"]["compensation"]), (175.0, "paid"))
        pk = overnight["engagement"]["engagement_id"]
        self.fails("paid or time_off", "change_engagement", engagement_id=pk, kind="evening")
        evening = self.call("add_engagement", date="2026-10-07", kind="evening", start="19:00", end="21:00", compensation="time_off")
        self.assertEqual((evening["time_account"], evening["also_on_this_day"][0]["engagement_id"]), ("+2h", pk))
        self.assertIn("doesn't count", self.call("add_engagement", date="2026-09-01", kind="evening", start="19:00", end="21:00",
                                                 compensation="paid")["engagement"]["warning"])

    def test_trip_takes_km_from_the_latest_same_trip(self):
        self.fails("Ask how far", "add_trip", date="2026-10-07", purpose="Swimming")
        self.call("add_trip", date="2026-10-06", purpose="Swimming", km=8.4)
        again = self.call("add_trip", date="2026-10-07", purpose="swimming")
        self.assertEqual(again["trip"]["km"], 8.4)
        self.fails("km:", "add_trip", date="2026-10-07", purpose="Swimming", km=-3)
        self.assertEqual(self.call("get_trips")["total_eur"], 5.04)

    def test_vacation(self):
        requested = self.call("add_vacation", self.nanny, from_date="2026-11-02", until_date="2026-11-08")["vacation"]
        self.assertEqual((requested["status"], requested["vacation_days_used"]), ("requested", 5))
        self.fails("Only the parents", "decide_vacation", self.nanny, vacation_id=requested["vacation_id"], decision="approve")
        decided = self.call("decide_vacation", vacation_id=requested["vacation_id"], decision="approve")
        self.assertEqual((decided["vacation"]["status"], decided["vacation_days"]["booked"]), ("approved", 5))
        self.fails("already approved", "decide_vacation", vacation_id=requested["vacation_id"], decision="decline")
        self.fails("Only a parent", "remove_vacation", self.nanny, vacation_id=requested["vacation_id"])
        self.assertIn("overlaps", self.call("add_vacation", from_date="2026-11-06", until_date="2026-11-06"))
        self.fails("until_date", "add_vacation", from_date="2026-11-06", until_date="2026-11-05")

    def test_payout(self):
        result = self.call("adjust_time_account", kind="payout", hours=1.5)
        self.assertEqual((result["time_account_before"], result["time_account"], result["pay_eur"]), ("+0h", "−1h30m", 37.5))
        self.fails("hours:", "adjust_time_account", kind="payout", hours=-2)
        self.assertIn("future", self.call("adjust_time_account", kind="correction", hours=1, date="2026-11-01")["note"])
