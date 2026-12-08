from django.contrib import admin
from django.urls import include, path
from django.views.generic.base import RedirectView

from modules.views import emergency_login_view, login_view, logout_view

urlpatterns = [
    # Browsers request this at the site root regardless of STATIC_URL; redirect rather than
    # duplicate static-serving machinery.
    path("favicon.ico", RedirectView.as_view(url="/static/img/favicon.ico", permanent=True)),
    path("login/", login_view, name="login"),
    path("login/emergency/<str:token>/", emergency_login_view, name="emergency_login"),
    path("logout/", logout_view, name="logout"),
    path("accounts/keycloak/", include("pyobs_auth.urls")),
    # Django's own admin: only place to activate/deactivate a Keycloak-linked User's is_active
    # (see pyobs_web_admin.authentication.keycloak.resolve_user). Reachable with the shared
    # admin account (by password where that is on, or by emergency link, see the login views) or
    # any other superuser User - is_staff-gated by Django itself rather than
    # LoginRequiredMiddleware (see that middleware's exemption for "/admin/").
    path("admin/", admin.site.urls),
    path("", include("modules.urls")),
]
