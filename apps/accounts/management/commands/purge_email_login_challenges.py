"""Bound retention of expired email-login challenge digests; dry-run by default."""
from datetime import timedelta
from django.core.management.base import BaseCommand
from django.utils import timezone
from apps.accounts.models import EmailLoginChallenge


class Command(BaseCommand):
    help = "Count or purge email login challenge records older than 24 hours; no customer account deletion."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Actually remove old challenge records")

    def handle(self, *args, **options):
        queryset = EmailLoginChallenge.objects.filter(created_at__lt=timezone.now()-timedelta(days=1))
        count = queryset.count()
        if options["apply"]:
            queryset.delete()
            self.stdout.write(f"Removed {count} expired email login challenge records.")
        else:
            self.stdout.write(f"Would remove {count} expired email login challenge records. Dry run.")
