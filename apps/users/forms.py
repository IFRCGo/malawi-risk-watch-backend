import typing

from django.contrib.admin.forms import AdminAuthenticationForm
from django.core.exceptions import ValidationError


class AdminLoginForm(AdminAuthenticationForm):
    """Tells users without admin access why they cannot log in.

    Only reached once the password is correct, so it reveals nothing about other accounts.
    """

    @typing.override
    def confirm_login_allowed(self, user: typing.Any) -> None:
        if user.is_active and not user.is_staff:
            raise ValidationError(
                "Your account does not have access to this panel. Ask an admin to change your role.",
                code="no_admin_access",
            )
        super().confirm_login_allowed(user)
