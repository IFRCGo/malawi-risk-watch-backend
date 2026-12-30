import argparse
import typing

from django.contrib.auth.hashers import identify_hasher
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction

from apps.users.models import User


def _password_hash(value: str) -> str:
    try:
        identify_hasher(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError("not a valid Django password hash") from e
    return value


class Command(BaseCommand):
    help = "Create (or update) a user."

    @typing.override
    def add_arguments(self, parser: CommandParser):
        parser.add_argument("--name", type=str, required=True, help="Full name")
        parser.add_argument("--email", type=str, required=True, help="Email (login)")
        parser.add_argument(
            "--password-hash",
            type=_password_hash,
            required=True,
            help="Django password hash (e.g. pbkdf2_sha256$...)",
        )
        parser.add_argument("--role", type=str, required=True, choices=User.Role.values, help="User role")
        parser.add_argument("--superuser", action="store_true", help="Set is_superuser")
        parser.add_argument("--staff", action="store_true", help="Ignored: admin access now follows from --role")

    @typing.override
    @transaction.atomic
    def handle(self, *args: typing.Any, **options: typing.Any):
        if options["superuser"] and options["role"] != User.Role.ADMIN:
            raise CommandError("A superuser must have the admin role.")

        user, created = User.objects.get_or_create(email=options["email"])
        user.name = options["name"]
        user.role = options["role"]
        user.is_superuser = options["superuser"]
        user.is_active = True
        user.password = options["password_hash"]
        user.save()

        action = "Created" if created else "Updated"
        self.stdout.write(self.style.SUCCESS(f"{action} user {user.email}"))
