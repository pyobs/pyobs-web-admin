"""Keycloak access tokens for the app: allow-list, no CSRF/session fallback, ?host=, public app info, CORS.

`authenticate_bearer` itself (signatures, expiry, audience, groups) is tested in pyobs-auth, so it
is replaced here: these tests are about what web-admin does with its answer.
"""

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from pyobs_auth.bearer import BearerError

KEYCLOAK = {
    "SERVER_URL": "https://keycloak.invalid",
    "REALM": "pyobs",
    "CLIENT_ID": "web-admin",
    "USER_RESOLVER": "pyobs_web_admin.authentication.keycloak.resolve_user",
}
HUB_HOSTS = [{"name": "cam", "url": "http://cam:8765", "token": "remote-token"}]
ORIGIN = "https://app.example.org"
AUTH = {"HTTP_AUTHORIZATION": "Bearer some-token"}
AUTHENTICATE = "modules.middleware.authenticate_bearer"


class _Base(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.audit_file = self.tmp / "audit.log"
        overrides = override_settings(
            PYOBS_AUTH=KEYCLOAK,
            PYOBS_CONFIG_DIR=str(self.tmp),
            PYOBS_RUN_DIR=str(self.tmp),
            PYOBS_LOG_DIR=str(self.tmp),
            AUDIT_LOG_FILE=str(self.audit_file),
            HUB_HOSTS=HUB_HOSTS,
            HUB_CLIENTS=[],
            HUB_TOKEN="",
            CORS_ALLOWED_ORIGINS=[ORIGIN],
        )
        overrides.enable()
        self.addCleanup(overrides.disable)
        self.user = User.objects.create(username="alice", is_active=True)
        self.client = Client(enforce_csrf_checks=True)

    def token_for(self, user=None):
        """Patch the token check: the token belongs to `user`."""
        patcher = patch(AUTHENTICATE, return_value=(user or self.user, {"sub": "alice"}))
        self.addCleanup(patcher.stop)
        return patcher.start()

    def audit(self):
        if not self.audit_file.exists():
            return []
        return [json.loads(line) for line in self.audit_file.read_text().splitlines()]


class AppInfoTests(_Base):
    def test_public(self):
        response = self.client.get("/api/app/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"api_version": 1, "bearer": True, "features": ["modules", "logs", "all_logs", "state"]})

    def test_bearer_flag_follows_keycloak(self):
        with override_settings(PYOBS_AUTH={**KEYCLOAK, "SERVER_URL": ""}):
            self.assertFalse(self.client.get("/api/app/").json()["bearer"])

    def test_a_stale_token_does_not_break_it(self):
        with patch(AUTHENTICATE, side_effect=BearerError("expired", 401)):
            self.assertEqual(self.client.get("/api/app/", **AUTH).status_code, 200)

    def test_me(self):
        self.token_for()
        response = self.client.get("/api/app/me/", **AUTH)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(set(data), {"username", "hosts"})
        self.assertEqual(data["username"], "alice")
        self.assertEqual([h["name"] for h in data["hosts"]], ["localhost", "cam"])
        self.assertEqual(set(data["hosts"][0]), {"name", "label"})
        self.assertEqual(data["hosts"][1]["label"], "cam")

    def test_me_needs_a_login(self):
        self.assertEqual(self.client.get("/api/app/me/").status_code, 302)


class BearerTests(_Base):
    def test_valid_token_on_each_allowed_endpoint(self):
        self.token_for()
        calls = [
            ("get", "/api/statuses/?host=cam", {"modules": []}),
            ("get", "/api/state/?host=cam", {"modules": []}),
            ("get", "/api/modules/camera/status/?host=cam", {"status": "running"}),
            ("post", "/api/modules/camera/start/?host=cam", {"success": True}),
            ("post", "/api/modules/camera/stop/?host=cam", {"success": True}),
            ("post", "/api/modules/camera/restart/?host=cam", {"success": True}),
            ("get", "/api/modules/camera/logs/?host=cam", {"lines": []}),
        ]
        for method, url, answer in calls:
            with self.subTest(url=url), patch("modules.proxy.call", return_value=answer) as call:
                response = getattr(self.client, method)(url, **AUTH)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), answer)
                self.assertEqual(call.call_args.args[0]["name"], "cam")
                self.assertEqual(call.call_args.args[1], method.upper())
                self.assertEqual(call.call_args.args[2], url.split("?")[0])

    def test_all_logs_merges_the_hosts(self):
        self.token_for()
        remote = {"lines": ["2026-12-24 10:00:01 [INFO] (camera) a.py:1 there"], "unreachable_hosts": []}
        here = ["2026-12-24 10:00:02 [INFO] (dome) b.py:1 here"]
        with patch("modules.proxy.call", return_value=remote), \
                patch("modules.views.services.get_all_logs", return_value=here):
            response = self.client.get("/api/logs/", **AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "lines": [
                "2026-12-24 10:00:01 [INFO] [cam] (camera) a.py:1 there",
                "2026-12-24 10:00:02 [INFO] [localhost] (dome) b.py:1 here",
            ],
            "unreachable_hosts": [],
        })

    def test_not_on_the_allow_list(self):
        self.token_for()
        for method, url in [
            ("get", "/api/shared/"),
            ("get", "/api/modules/camera/config/"),
            ("post", "/api/modules/camera/kill/"),
            ("post", "/api/modules/create/"),
            ("get", "/api/packages/"),
            ("get", "/api/log-stats/"),
            ("post", "/api/git/push/"),
            ("get", "/"),
            ("get", "/admin/"),
        ]:
            with self.subTest(url=url):
                response = getattr(self.client, method)(url, **AUTH)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json(), {"error": "Not available with a token"})

    def test_refused_tokens_answer_in_json_without_redirect(self):
        for status in (401, 403):
            with self.subTest(status=status), patch(AUTHENTICATE, side_effect=BearerError("no", status)):
                response = self.client.get("/api/statuses/", **AUTH)
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.json(), {"error": "no"})
                self.assertEqual(response.has_header("Location"), False)
                self.assertEqual(response.get("WWW-Authenticate"), "Bearer" if status == 401 else None)

    def test_not_our_token_is_401(self):
        with patch(AUTHENTICATE, return_value=None):
            self.assertEqual(self.client.get("/api/statuses/", **AUTH).status_code, 401)

    def test_keycloak_unreachable_is_503(self):
        with patch(AUTHENTICATE, side_effect=ConnectionError("down")):
            response = self.client.get("/api/statuses/", **AUTH)
        self.assertEqual(response.status_code, 503)
        self.assertIn("error", response.json())

    def test_not_configured_is_401(self):
        with override_settings(PYOBS_AUTH={**KEYCLOAK, "SERVER_URL": ""}), patch(AUTHENTICATE) as check:
            response = self.client.get("/api/statuses/", **AUTH)
        self.assertEqual(response.status_code, 401)
        check.assert_not_called()

    def test_invalid_token_does_not_fall_back_to_a_session(self):
        session = self.client.session
        session["authenticated"] = True
        session["emergency"] = True
        session["username"] = "admin"
        session.save()
        self.client.cookies["web_admin_sessionid"] = session.session_key
        with patch(AUTHENTICATE, side_effect=BearerError("expired", 401)):
            self.assertEqual(self.client.get("/api/app/me/", **AUTH).status_code, 401)
        self.assertEqual(self.client.get("/api/app/me/").status_code, 200)

    def test_other_schemes_are_left_alone(self):
        with patch(AUTHENTICATE) as check:
            response = self.client.get("/api/statuses/", HTTP_AUTHORIZATION="Basic abc")
        check.assert_not_called()
        self.assertEqual(response.status_code, 302)

    def test_post_with_a_token_needs_no_csrf_token_but_a_session_does(self):
        self.token_for()
        with patch("modules.proxy.call", return_value={"success": True}):
            self.assertEqual(self.client.post("/api/modules/camera/stop/?host=cam", **AUTH).status_code, 200)

        session = self.client.session
        session["authenticated"] = True
        session["emergency"] = True
        session.save()
        browser = Client(enforce_csrf_checks=True)
        browser.cookies["web_admin_sessionid"] = session.session_key
        with patch("modules.proxy.call", return_value={"success": True}) as call:
            self.assertEqual(browser.post("/api/modules/camera/stop/?host=cam").status_code, 403)
        call.assert_not_called()


class HostTests(_Base):
    def test_unknown_host_is_400(self):
        self.token_for()
        with patch("modules.proxy.call") as call:
            response = self.client.get("/api/statuses/?host=nowhere", **AUTH)
        self.assertEqual(response.status_code, 400)
        call.assert_not_called()

    def test_unknown_host_is_not_revealed_without_login(self):
        self.assertEqual(self.client.get("/api/statuses/?host=nowhere").status_code, 302)

    def test_localhost_is_local(self):
        self.token_for()
        with patch("modules.proxy.call") as call, patch("modules.views.services.list_modules", return_value=[]), \
                patch("modules.views._installed_pyobs_versions", return_value={}):
            response = self.client.get("/api/statuses/?host=localhost", **AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"modules": [], "installed": {}})
        call.assert_not_called()

    def test_session_requests_may_use_it_too(self):
        session = self.client.session
        session["authenticated"] = True
        session["emergency"] = True
        session.save()
        self.client.cookies["web_admin_sessionid"] = session.session_key
        with patch("modules.proxy.call", return_value={"modules": []}) as call:
            self.assertEqual(self.client.get("/api/statuses/?host=cam").status_code, 200)
        self.assertEqual(call.call_args.args[0]["name"], "cam")


class AuditTests(_Base):
    def test_a_change_with_a_token_names_the_user(self):
        self.token_for()
        with patch("modules.proxy._http.request") as request:
            request.return_value.json.return_value = {"success": True}
            self.client.post("/api/modules/camera/restart/?host=cam", **AUTH)
        entry = self.audit()[-1]
        self.assertEqual((entry["actor"], entry["auth"], entry["host"]), ("alice", "keycloak-bearer", "cam"))
        self.assertEqual(entry["target"], "camera")

    def test_actor_is_passed_on_to_the_remote_host(self):
        self.token_for()
        with patch("modules.proxy._http.request") as request:
            request.return_value.json.return_value = {"success": True}
            self.client.post("/api/modules/camera/restart/?host=cam", **AUTH)
        self.assertEqual(request.call_args.kwargs["headers"]["X-Pyobs-Actor"], "alice")


class CorsTests(_Base):
    def preflight(self, origin):
        return self.client.options(
            "/api/statuses/",
            HTTP_ORIGIN=origin,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="authorization",
        )

    def test_preflight_from_the_allowed_origin(self):
        response = self.preflight(ORIGIN)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
        self.assertIn("authorization", response["Access-Control-Allow-Headers"].lower())
        self.assertFalse(response.has_header("Access-Control-Allow-Credentials"))

    def test_other_origins_get_no_headers(self):
        self.assertFalse(self.preflight("https://evil.example.org").has_header("Access-Control-Allow-Origin"))

    def test_refusals_carry_the_headers(self):
        with patch(AUTHENTICATE, side_effect=BearerError("expired", 401)):
            response = self.client.get("/api/statuses/", HTTP_ORIGIN=ORIGIN, **AUTH)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)

    def test_public_info_is_readable_cross_origin(self):
        response = self.client.get("/api/app/", HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)

    def test_pages_have_no_cors(self):
        response = self.client.get("/login/", HTTP_ORIGIN=ORIGIN)
        self.assertFalse(response.has_header("Access-Control-Allow-Origin"))
