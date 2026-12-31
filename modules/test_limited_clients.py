"""HUB_CLIENTS entries that are limited to some modules and actions."""

import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import get_resolver

from modules.middleware import CLIENT_ACTIONS

HUB_HOSTS = [{"name": "remote", "url": "http://remote:8765", "token": "remote-token"}]
LIMITED = {"name": "handover", "token": "limited", "modules": ["camera"], "actions": ["status", "start", "stop"]}


class LimitedClientTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        for name in ("camera", "camera2", "telescope", "_spare"):
            (path / f"{name}.yaml").write_text("class: x\n")
        overrides = override_settings(
            PYOBS_CONFIG_DIR=tmp.name,
            PYOBS_RUN_DIR=tmp.name,
            PYOBS_LOG_DIR=tmp.name,
            AUDIT_LOG_FILE=str(path / "audit.log"),
            HUB_HOSTS=HUB_HOSTS,
            HUB_TOKEN="",
            HUB_CLIENTS=[LIMITED, {"name": "hub", "token": "full"}],
        )
        overrides.enable()
        self.addCleanup(overrides.disable)
        for name in ("start_module", "stop_module"):
            patcher = patch(f"modules.services.{name}", return_value=(True, "ok"))
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

    def get(self, path, token="limited", **params):
        return self.client.get(path, params, HTTP_X_HUB_TOKEN=token)

    def post(self, path, token="limited"):
        return self.client.post(path, HTTP_X_HUB_TOKEN=token)

    def with_client(self, **changes):
        client = {k: v for k, v in {**LIMITED, **changes}.items() if v != "absent"}
        return override_settings(HUB_CLIENTS=[client])

    def test_allowed(self):
        self.assertEqual(self.get("/api/modules/camera/status/").json()["status"], "stopped")
        self.assertEqual(self.post("/api/modules/camera/stop/").status_code, 200)
        self.assertEqual(self.post("/api/modules/camera/start/").status_code, 200)
        self.stop_module.assert_called_once_with("camera")
        self.start_module.assert_called_once_with("camera")

    def test_other_modules_are_refused(self):
        for name in ("telescope", "camera2", "cam"):
            self.assertEqual(self.get(f"/api/modules/{name}/status/").status_code, 403)
            self.assertEqual(self.post(f"/api/modules/{name}/stop/").status_code, 403)
        self.stop_module.assert_not_called()

    def test_every_other_page_is_refused(self):
        allowed = set(CLIENT_ACTIONS.values())
        checked = 0
        for pattern in get_resolver("modules.urls").url_patterns:
            if pattern.name in allowed:
                continue
            path = "/" + str(pattern.pattern).replace("<str:name>", "camera").replace("<str:user>", "camera")
            for method in (self.get, self.post):
                self.assertEqual(method(path).status_code, 403, path)
            checked += 1
        self.assertGreater(checked, 40)
        for path in ("/admin/", "/api/unknown/"):
            self.assertEqual(self.get(path).status_code, 403, path)

    def test_action_not_listed_is_refused(self):
        with patch("modules.services.restart_module") as restart:
            self.assertEqual(self.post("/api/modules/camera/restart/").status_code, 403)
        restart.assert_not_called()

    def test_other_hosts_are_refused(self):
        with patch("modules.proxy.call") as call:
            self.assertEqual(self.get("/api/modules/camera/status/", host="remote").status_code, 403)
        call.assert_not_called()
        self.assertEqual(self.get("/api/modules/camera/status/", host="localhost").status_code, 200)

    def test_ignores_the_active_host_of_a_session(self):
        self.post("/set-host/remote/", token="full")
        with patch("modules.proxy.call", return_value={}) as call:
            self.assertEqual(self.get("/api/modules/camera/status/").json()["status"], "stopped")
        call.assert_not_called()

    def test_deactivated_module_only_has_a_status(self):
        with self.with_client(modules=["spare"]):
            self.assertEqual(self.get("/api/modules/_spare/status/").json()["status"], "stopped")
            self.assertEqual(self.post("/api/modules/_spare/start/").status_code, 403)
        self.start_module.assert_not_called()

    def test_only_modules_allows_all_four_actions(self):
        with self.with_client(actions="absent"), patch(
            "modules.services.restart_module", return_value=(True, "ok")
        ):
            self.assertEqual(self.post("/api/modules/camera/restart/").status_code, 200)
            self.assertEqual(self.get("/api/modules/camera/config/").status_code, 403)
            self.assertEqual(self.get("/api/modules/telescope/status/").status_code, 403)

    def test_only_actions_allows_all_modules(self):
        with self.with_client(modules="absent", actions=["status"]):
            self.assertEqual(self.get("/api/modules/telescope/status/").status_code, 200)
            self.assertEqual(self.post("/api/modules/telescope/stop/").status_code, 403)
            self.assertEqual(self.get("/api/statuses/").status_code, 403)

    def test_mistakes_in_the_settings_allow_nothing(self):
        for changes in (
            {"modules": "camera"}, {"modules": None}, {"modules": []},
            {"actions": "status"}, {"actions": None}, {"actions": []}, {"actions": ["Status"]},
        ):
            with self.subTest(changes), self.with_client(**changes):
                self.assertEqual(self.get("/api/modules/camera/status/").status_code, 403)

    def test_full_token_is_not_limited(self):
        self.assertEqual(self.get("/api/statuses/", token="full").status_code, 200)
        self.assertEqual(self.get("/api/modules/telescope/status/", token="full").status_code, 200)
