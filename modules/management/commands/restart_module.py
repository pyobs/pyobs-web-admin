"""The detached restart job started by services.restart_module(), see services.run_restart()."""

from django.core.management.base import BaseCommand, CommandError

from modules import services


class Command(BaseCommand):
    help = "Restarts a module, or stops and starts one that can't restart itself."

    def add_arguments(self, parser):
        parser.add_argument("name", type=str)
        parser.add_argument("--warmup", action="store_true", help="warm up cooled cameras first")

    def handle(self, *args, **options):
        ok, msg = services.run_restart(options["name"], warmup=options["warmup"])
        if not ok:
            raise CommandError(msg)
        self.stdout.write(msg)
