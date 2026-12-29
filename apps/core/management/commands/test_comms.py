from django.conf import settings
from django.core.mail import send_mail
from django.core.management.base import BaseCommand, CommandError

from apps.notifications.providers.factory import get_sms_provider


class Command(BaseCommand):
    help = "Sends a live test email and/or test SMS using the active Django configuration."

    def add_arguments(self, parser):
        parser.add_argument("--email", type=str, help="Recipient email address for SMTP test.")
        parser.add_argument("--sms", type=str, help="Recipient phone number for SMS provider test.")
        parser.add_argument(
            "--message",
            type=str,
            default="Test notification from TCI Higher Life Center Finance System.",
            help="Custom message body for the test email/SMS.",
        )

    def handle(self, *args, **options):
        email_to = (options.get("email") or "").strip()
        sms_to = (options.get("sms") or "").strip()
        message = options.get("message")

        if not email_to and not sms_to:
            raise CommandError("Specify at least one target: --email <address> and/or --sms <phone>.")

        had_failure = False

        if email_to:
            self.stdout.write(
                f"Testing email via {settings.EMAIL_BACKEND} "
                f"(host={getattr(settings, 'EMAIL_HOST', '') or 'n/a'}, "
                f"port={getattr(settings, 'EMAIL_PORT', '') or 'n/a'}, "
                f"from={settings.DEFAULT_FROM_EMAIL}) -> {email_to}"
            )
            try:
                sent_count = send_mail(
                    subject="TCI HLC — Email Connection Test",
                    message=message,
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[email_to],
                    fail_silently=False,
                )
                if sent_count:
                    self.stdout.write(self.style.SUCCESS(f"✓ Test email sent successfully to {email_to}."))
                else:
                    had_failure = True
                    self.stdout.write(self.style.ERROR("✗ Email backend returned 0 sent messages."))
            except Exception as exc:
                had_failure = True
                self.stdout.write(self.style.ERROR(f"✗ Email test failed: {exc.__class__.__name__}: {exc}"))

        if sms_to:
            provider = get_sms_provider(new_instance=True)
            self.stdout.write(
                f"Testing SMS via {provider.provider_code} "
                f"({provider.__class__.__module__}.{provider.__class__.__name__}) -> {sms_to}"
            )
            result = provider.send_sms(recipient_phone=sms_to, message=message)
            if result.success:
                self.stdout.write(
                    self.style.SUCCESS(
                        f"✓ Test SMS accepted ({result.status}, ref={result.provider_reference or 'n/a'}) -> {sms_to}."
                    )
                )
            else:
                had_failure = True
                self.stdout.write(
                    self.style.ERROR(
                        f"✗ SMS test failed ({result.failure_code or 'ERROR'}): {result.failure_reason}"
                    )
                )

        if had_failure:
            raise CommandError("One or more communication tests failed.")
