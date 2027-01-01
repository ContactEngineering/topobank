import logging

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from topobank.notifications import notify

_log = logging.getLogger(__name__)


class Command(BaseCommand):
    """Command for sending notifications to users."""
    help = """Send a notification to all or a bunch of users.

    The recipients can read the notification when logged in.
    """

    def add_arguments(self, parser):

        parser.add_argument('message', type=str,
                            help="Message to be sent to the user.")
        parser.add_argument(
            '-r',
            '--recipient',
            type=str,
            default=None,
            dest='recipient',
            help='Username of the user who is the recipient. If not given, send to all users.',
        )

    def handle(self, *args, **options):
        User = get_user_model()

        if options['recipient'] is None:
            recipients = User.objects.all()
        else:
            recipients = User.objects.filter(username=options['recipient'])

            if recipients.count() == 0:
                self.stdout.write(self.style.ERROR(
                    "No users with username '{}' exist.".format(options['recipient'])))
                return

        notify(recipients, "announcement", options['message'])

        self.stdout.write(self.style.SUCCESS(
            f"Send notification to {recipients.count()} recipients."))
        _log.info("Done.")
