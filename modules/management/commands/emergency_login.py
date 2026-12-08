import os
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.urls import reverse

from pyobs_web_admin.authentication import emergency


class Command(BaseCommand):
    help = "Print a one-time login link for the admin user, for when Keycloak is down."

    def add_arguments(self, parser):
        parser.add_argument("--url", help="Base URL of this web-admin, e.g. https://admin.example.org")

    def handle(self, *args, **options):
        if not settings.ADMIN_USERNAME:
            raise CommandError("ADMIN_USERNAME is not set.")

        # The web server has to be able to read and delete the file written here.
        database = Path(settings.DATABASES["default"]["NAME"])
        if database.exists() and database.stat().st_uid != os.geteuid():
            raise CommandError("Run this as the user web-admin runs as (the owner of its database).")

        base = options["url"] or next((o for o in settings.CSRF_TRUSTED_ORIGINS if "*" not in o), "")
        path = reverse("emergency_login", args=[emergency.create_token()])

        self.stdout.write(f"Valid for {emergency.LINK_LIFETIME_SECONDS // 60} minutes, works once:\n")
        self.stdout.write(base.rstrip("/") + path)
        if not base:
            self.stdout.write("\nPut the address of this web-admin in front, or use --url.")
