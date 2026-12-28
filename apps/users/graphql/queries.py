import strawberry
import strawberry_django
from strawberry_django.pagination import OffsetPaginated

from main.graphql.permissions import IsAdmin

from .types import UserType


@strawberry.type
class Query:
    users: OffsetPaginated[UserType] = strawberry_django.offset_paginated(permission_classes=[IsAdmin])
    user: UserType = strawberry_django.field(permission_classes=[IsAdmin])
