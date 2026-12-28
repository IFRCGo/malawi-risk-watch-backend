import datetime

import strawberry
import strawberry_django

from apps.users.models import User
from main.graphql.permissions import IsAdmin


@strawberry_django.type(User)
class UserType:
    """A user. Everything but the name is admin-only, as reviewers are readable through public events."""

    id: strawberry.ID
    name: strawberry.auto
    email: str = strawberry_django.field(permission_classes=[IsAdmin])
    role: str = strawberry_django.field(permission_classes=[IsAdmin])
    is_active: bool = strawberry_django.field(permission_classes=[IsAdmin])
    created_at: datetime.datetime = strawberry_django.field(permission_classes=[IsAdmin])
