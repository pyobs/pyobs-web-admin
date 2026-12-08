"""Password login on/off, the emergency link and the audit log."""

import json
import tempfile
import time
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, TestCase, override_settings

from pyobs_web_admin.authentication import emergency
from pyobs_web_admin.authentication.backends import password_login_enabled

KEYCLOAK = {
    "SERVER_URL": "https://keycloak.invalid",
    "REALM": "pyobs",
    "CLIENT_ID": "web-admin",
    "USER_RESOLVER": "pyobs_web_admin.authentication.keycloak.resolve_user",
}
NO_KEYCLOAK = {**KEYCLOAK, "SERVER_URL": ""}
HUB_HOSTS = [{"name": "cam", "url": "http://cam:8765", "token": "remote-token"}]
LOGGED_IN_PAGE = "/api/shared/"


class _Base(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.audit_file = self.tmp / "audit.log"
        overrides = override_settings(
            ADMIN_USERNAME="admin",
            ADMIN_PASSWORD_HASH=make_password("secret-password"),
            ADMIN_PASSWORD_LOGIN=None,
            PYOBS_AUTH=KEYCLOAK,
            PYOBS_CONFIG_DIR=str(self.tmp),
            PYOBS_RUN_DIR=str(self.tmp),
            PYOBS_LOG_DIR=str(self.tmp),
            AUDIT_LOG_FILE=str(self.audit_file),
            EMERGENCY_LOGIN_DIR=str(self.tmp / "links"),
            HUB_HOSTS=HUB_HOSTS,
            HUB_CLIENTS=[{"name": "hub-a", "token": "hub-token"}],
            HUB_TOKEN="",
        )
        overrides.enable()
        self.addCleanup(overrides.disable)

    def password_login(self):
        return self.client.post("/login/", {"username": "admin", "password": "secret-password"})

    def logged_in(self):
        return self.client.get(LOGGED_IN_PAGE).status_code == 200

    def audit(self):
        if not self.audit_file.exists():
            return []
        return [json.loads(line) for line in self.audit_file.read_text().splitlines()]


class PasswordLoginTests(_Base):
    def test_default_follows_keycloak(self):
        self.assertFalse(password_login_enabled())
        with override_settings(PYOBS_AUTH=NO_KEYCLOAK):
            self.assertTrue(password_login_enabled())
        with override_settings(ADMIN_PASSWORD_LOGIN=True):
            self.assertTrue(password_login_enabled())

    def test_refused_with_keycloak(self):
        response = self.password_login()
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="password"')
        self.assertContains(response, "emergency_login")
        self.assertFalse(self.logged_in())

    def test_refused_at_django_admin_with_keycloak(self):
        # may already exist, synced from local settings when the test database was migrated
        User.objects.update_or_create(username="admin", defaults={
            "is_staff": True, "is_superuser": True, "password": make_password("secret-password")})
        response = self.client.post("/admin/login/", {"username": "admin", "password": "secret-password"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_works_without_keycloak(self):
        with override_settings(PYOBS_AUTH=NO_KEYCLOAK):
            self.assertContains(self.client.get("/login/"), 'name="password"')
            self.assertEqual(self.password_login().status_code, 302)
            self.assertTrue(self.logged_in())

    def test_password_session_ends_when_password_login_is_turned_off(self):
        with override_settings(PYOBS_AUTH=NO_KEYCLOAK):
            self.password_login()
        # as after an upgrade: Django no longer knows the backend, only the flag is left
        session = self.client.session
        session["_auth_user_backend"] = "django.contrib.auth.backends.ModelBackend"
        session.save()

        self.assertFalse(self.logged_in())
        self.assertNotIn("authenticated", self.client.session)
        self.assertNotIn("username", self.client.session)


class EmergencyLoginTests(_Base):
    def link(self):
        return f"/login/emergency/{emergency.create_token()}/"

    def test_command_prints_a_working_link(self):
        out = StringIO()
        call_command("emergency_login", url="https://admin.example.org/", stdout=out)
        link = next(line for line in out.getvalue().splitlines() if line.startswith("https://"))
        self.assertTrue(link.startswith("https://admin.example.org/login/emergency/"))

        self.assertEqual(self.client.post(link.removeprefix("https://admin.example.org")).status_code, 302)
        self.assertTrue(self.logged_in())

    def test_command_url_defaults_to_the_trusted_origin(self):
        out = StringIO()
        with override_settings(CSRF_TRUSTED_ORIGINS=["https://admin.site.org"]):
            call_command("emergency_login", stdout=out)
        self.assertIn("https://admin.site.org/login/emergency/", out.getvalue())

    def test_command_refuses_another_user(self):
        database = MagicMock()
        database.return_value.exists.return_value = True
        database.return_value.stat.return_value.st_uid = -1
        with patch("modules.management.commands.emergency_login.Path", database):
            with self.assertRaises(CommandError):
                call_command("emergency_login", stdout=StringIO())

    def test_only_the_hash_is_stored_and_privately(self):
        token = emergency.create_token()
        (path,) = (self.tmp / "links").iterdir()
        self.assertNotIn(token, path.name + path.read_text())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_get_does_not_use_the_link_and_post_works_once(self):
        link = self.link()
        self.assertContains(self.client.get(link), "Sign in")
        self.assertFalse(self.logged_in())

        self.assertEqual(self.client.post(link).status_code, 302)
        self.assertTrue(self.logged_in())
        self.assertEqual(self.client.get("/admin/").status_code, 200)

        self.assertEqual(Client().post(link).status_code, 403)

    def test_unknown_and_expired_links(self):
        self.assertEqual(self.client.post("/login/emergency/nonsense/").status_code, 403)
        link = self.link()
        later = time.time() + emergency.LINK_LIFETIME_SECONDS + 1
        with patch.object(emergency.time, "time", return_value=later):
            self.assertEqual(self.client.post(link).status_code, 403)
        self.assertFalse(self.logged_in())

    def test_post_needs_csrf(self):
        link = self.link()
        self.assertEqual(Client(enforce_csrf_checks=True).post(link).status_code, 403)
        self.assertEqual(self.client.post(link).status_code, 302)  # not used up by the refused one

    def test_session_lasts_an_hour_and_nothing_carries_over(self):
        session = self.client.session
        session["pyobs_auth_refresh_token"] = "old"
        session.save()

        self.client.post(self.link())

        self.assertNotIn("pyobs_auth_refresh_token", self.client.session)
        self.assertLessEqual(self.client.session.get_expiry_age(), emergency.SESSION_LIFETIME_SECONDS)
        self.assertGreater(self.client.session.get_expiry_age(), emergency.SESSION_LIFETIME_SECONDS - 60)

    def test_use_is_audited_without_the_token(self):
        link = self.link()
        self.client.post(link)
        (entry,) = self.audit()
        self.assertEqual((entry["action"], entry["actor"], entry["auth"]), ("emergency_login", "admin", "emergency-link"))
        self.assertNotIn(link.split("/")[-2], self.audit_file.read_text())


@patch("modules.views._get_module_or_404")
class AuditTests(_Base):
    def keycloak_session(self):
        user = User.objects.create(username="tim")
        self.client.force_login(user, backend="pyobs_web_admin.authentication.backends.PasswordBackend")

    def remote(self):
        response = MagicMock()
        response.json.return_value = {"success": True, "output": ""}
        return patch("modules.proxy._http.request", return_value=response)

    def test_local_action(self, _):
        self.keycloak_session()
        with patch("modules.services.start_module", return_value=(False, "boom")):
            self.client.post("/api/modules/camera/start/", REMOTE_ADDR="127.0.0.1",
                             HTTP_X_FORWARDED_FOR="1.2.3.4, 10.0.0.7", HTTP_X_PYOBS_ACTOR="somebody")
        (entry,) = self.audit()
        self.assertEqual(
            {k: v for k, v in entry.items() if k != "time"},
            {"action": "api_start", "actor": "tim", "auth": "keycloak-session", "address": "127.0.0.1",
             "forwarded_for": "10.0.0.7", "target": "camera", "host": "localhost", "status": 200, "success": False},
        )

    def test_reads_and_unauthenticated_requests_are_not_logged(self, _):
        self.client.post("/api/modules/camera/start/")
        self.client.post("/api/modules/camera/start/", HTTP_X_HUB_TOKEN="wrong", HTTP_X_PYOBS_ACTOR="tim")
        self.keycloak_session()
        self.client.get(LOGGED_IN_PAGE)
        self.assertEqual(self.audit(), [])

    def test_action_on_a_remote_host_passes_the_actor_on(self, _):
        self.keycloak_session()
        self.client.get("/set-host/cam/")
        with self.remote() as request:
            self.client.post("/api/modules/camera/stop/")
        self.assertEqual(request.call_args.kwargs["headers"]["X-Pyobs-Actor"], "tim")
        (entry,) = self.audit()
        self.assertEqual((entry["action"], entry["host"], entry["success"]), ("api_stop", "cam", True))

    def test_reads_from_a_remote_host_carry_no_actor(self, _):
        self.keycloak_session()
        self.client.get("/set-host/cam/")
        with self.remote() as request:
            self.client.get(LOGGED_IN_PAGE)
        self.assertNotIn("X-Pyobs-Actor", request.call_args.kwargs["headers"])

    def test_received_from_a_hub(self, _):
        with patch("modules.services.restart_module", return_value=(True, "")):
            self.client.post("/api/modules/camera/restart/", HTTP_X_HUB_TOKEN="hub-token",
                             HTTP_X_PYOBS_ACTOR="J%C3%BCrgen")
        (entry,) = self.audit()
        self.assertEqual((entry["actor"], entry["auth"], entry["on_behalf_of"]), ("hub-a", "hub:hub-a", "Jürgen"))

    def test_new_module_is_named_and_the_rest_of_the_body_is_not_logged(self, _):
        self.keycloak_session()
        self.client.post("/api/modules/create/", json.dumps({"name": "newcam", "password": "hunter2"}),
                         content_type="application/json")
        (entry,) = self.audit()
        self.assertEqual((entry["action"], entry["target"]), ("api_create_module", "newcam"))
        self.assertNotIn("hunter2", self.audit_file.read_text())

    def test_an_unwritable_log_does_not_break_the_action(self, _):
        self.keycloak_session()
        with override_settings(AUDIT_LOG_FILE=str(self.tmp / "missing" / "audit.log")):
            with patch("modules.services.start_module", return_value=(True, "")):
                with self.assertLogs("modules.audit", level="ERROR"):
                    response = self.client.post("/api/modules/camera/start/")
        self.assertEqual(response.status_code, 200)
