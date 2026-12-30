import typing

from django.contrib.auth.models import AbstractBaseUser, PermissionsMixin
from django.core.exceptions import ValidationError
from django.db import models
from django_stubs_ext.db.models.manager import RelatedManager

from .managers import UserManager


class UserRole(models.TextChoices):
    """Role-based access level for MRCS staff."""

    ADMIN = "admin", "Admin"
    REVIEWER = "reviewer", "Reviewer"
    VIEWER = "viewer", "Viewer"


class User(AbstractBaseUser, PermissionsMixin):
    """MRCS staff identity.

    Local Django auth for now; go_user_id will be populated when IFRC Go
    JWT integration is wired up. Password storage is intentional for the
    local-auth phase only — it will be removed once Go auth is live.
    """

    Role = UserRole  # convenience alias: User.Role.ADMIN

    # go_user_id is nullable during local-auth phase; will become NOT NULL
    # once IFRC Go integration is enabled.
    go_user_id = models.TextField(unique=True, null=True, blank=True)
    email = models.EmailField(unique=True)
    name = models.TextField(null=True, blank=True)
    role = models.CharField(max_length=20, choices=UserRole.choices, default=UserRole.VIEWER)
    is_active = models.BooleanField(default=True)
    # Django admin access. Derived from role in save(), never set by hand.
    is_staff = models.BooleanField(default=False, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    # last_login is provided by AbstractBaseUser

    USERNAME_FIELD = "email"
    EMAIL_FIELD = "email"
    REQUIRED_FIELDS = []

    objects = UserManager()

    # reverse relation type hints
    reviewed_trigger_events: typing.ClassVar[RelatedManager["apps.pipeline.models.ArcTriggerEvent"]]  # type: ignore[name-defined]  # noqa: F821
    added_recipients: typing.ClassVar[RelatedManager["apps.notifications.models.NotificationRecipient"]]  # type: ignore[name-defined]  # noqa: F821

    class Meta:  # type: ignore[reportIncompatibleVariableOverride]
        verbose_name = "User"
        verbose_name_plural = "Users"
        ordering = ["email"]

    @property
    def can_review(self) -> bool:
        """Whether this user may confirm or reject trigger events."""
        return self.is_active and (self.is_superuser or self.role in (UserRole.REVIEWER, UserRole.ADMIN))

    @property
    def is_app_admin(self) -> bool:
        """Whether this user may manage users and notification recipients."""
        return self.is_active and (self.is_superuser or self.role == UserRole.ADMIN)

    def _normalize_go_user_id(self) -> None:
        # A blank go_user_id means "unset"; store NULL so the unique
        # constraint allows many users without one (admin saves "" otherwise).
        if not self.go_user_id:
            self.go_user_id = None

    @typing.override
    def clean(self) -> None:
        super().clean()
        self._normalize_go_user_id()
        if User.objects.filter(email__iexact=self.email).exclude(email=self.email).exclude(pk=self.pk).exists():
            raise ValidationError("A user with this email already exists, with different capital letters.")
        if self.is_superuser and self.role != UserRole.ADMIN:
            raise ValidationError("A superuser must have the Admin role. Remove superuser status first to change the role.")

    @typing.override
    def save(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        self._normalize_go_user_id()
        self.is_staff = self.is_superuser or self.role in (UserRole.REVIEWER, UserRole.ADMIN)
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and {"role", "is_superuser"} & set(update_fields):
            kwargs["update_fields"] = {*update_fields, "is_staff"}
        super().save(*args, **kwargs)

    @typing.override
    def __str__(self) -> str:
        return f"{self.name or self.email}"
