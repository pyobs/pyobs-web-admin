from unittest.mock import patch

from django.test import RequestFactory, TestCase, override_settings
from django.urls import clear_script_prefix, set_script_prefix

from modules import views
from pyobs_web_admin.urls import _favicon


@override_settings(FORCE_SCRIPT_NAME="/admin")
class UrlPrefixTests(TestCase):
    """The app can be served below a sub-path (URL_PREFIX -> FORCE_SCRIPT_NAME)."""

    def setUp(self) -> None:
        # WSGIHandler does this per request; Django's test client does not
        set_script_prefix("/admin")

    def tearDown(self) -> None:
        clear_script_prefix()

    def test_login_redirect_keeps_prefix(self) -> None:
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/admin/login/?next=/admin/")

    def test_favicon_redirect_keeps_prefix(self) -> None:
        # called directly: through the client the login middleware answers first
        with override_settings(STATIC_URL="/admin/static/"):
            response = _favicon(RequestFactory().get("/favicon.ico"))
        self.assertEqual(response.status_code, 301)
        self.assertTrue(response["Location"].startswith("/admin/static/img/favicon"))

    def test_login_page_renders(self) -> None:
        self.assertEqual(self.client.get("/login/").status_code, 200)

    def test_module_page_check_strips_prefix(self) -> None:
        # /admin/modules/foo/ must be recognised as a module page despite the prefix: the module
        # is then looked up on the host (here: it is not there), instead of the target being
        # waved through unchecked because the regex did not match.
        host = {"name": "other"}
        with (
            patch.object(views.proxy, "get_host_config", return_value=host),
            patch.object(views.proxy, "call", return_value={"modules": []}),
        ):
            self.assertFalse(views._module_page_exists_for_host("/admin/modules/foo/", "other"))
            self.assertTrue(views._module_page_exists_for_host("/admin/shared/foo/", "other"))
