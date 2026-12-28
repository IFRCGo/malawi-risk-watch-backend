from datetime import date
from importlib import import_module
from unittest.mock import patch

import pytest
from django.apps import apps as django_apps
from django.test import Client
from django.urls import reverse

from apps.notifications.models import NotificationRecipient
from apps.pipeline.models import ArcTriggerEvent, TriggerEventStatus
from apps.users.models import User

PASSWORD = "a-Str0ng-passphrase"  # noqa: S105
SEND_TASK = "apps.pipeline.serializers.send_arc_trigger_notifications"

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _fast_password_hasher(settings):
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]


def make_user(role: str, **extra) -> User:
    return User.objects.create_user(f"{role}-{User.objects.count()}@example.com", PASSWORD, role=role, **extra)  # type: ignore[reportAttributeAccessIssue]


def client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


@pytest.fixture
def event() -> ArcTriggerEvent:
    return ArcTriggerEvent.objects.create(trigger_date=date(2026, 1, 1), triggered_admin_areas_count=0)


def review_url(event: ArcTriggerEvent) -> str:
    return reverse("admin:pipeline_arctriggerevent_review", args=[event.pk])


def graphql(client: Client, query: str) -> dict:
    return client.post("/graphql/", data={"query": query}, content_type="application/json").json()


# -- Admin login ------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "superuser", "expected"),
    [("viewer", False, False), ("reviewer", False, True), ("admin", False, True), ("viewer", True, True)],
)
def test_admin_login_follows_role(role, superuser, expected):
    user = make_user(role, is_superuser=superuser, is_staff=not expected)
    client = Client()
    client.post(reverse("admin:login"), {"username": user.email, "password": PASSWORD})
    assert user.is_staff is expected
    assert ("_auth_user_id" in client.session) is expected


def test_role_change_updates_staff_even_with_update_fields():
    user = make_user("reviewer")
    user.role = "viewer"
    user.save(update_fields=["role"])
    user.refresh_from_db()
    assert user.is_staff is False


def test_migration_syncs_existing_users():
    viewer, reviewer = make_user("viewer"), make_user("reviewer")
    User.objects.filter(pk=viewer.pk).update(is_staff=True)
    User.objects.filter(pk=reviewer.pk).update(is_staff=False)
    import_module("apps.users.migrations.0003_is_staff_from_role").sync_is_staff(django_apps, None)
    viewer.refresh_from_db()
    reviewer.refresh_from_db()
    assert (viewer.is_staff, reviewer.is_staff) == (False, True)


# -- Admin pages ------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "superuser", "events", "logs", "recipients", "users"),
    [
        ("viewer", False, 302, 302, 302, 302),
        ("reviewer", False, 200, 200, 403, 403),
        ("admin", False, 200, 200, 200, 200),
        ("viewer", True, 200, 200, 200, 200),
    ],
)
def test_admin_pages_by_role(role, superuser, events, logs, recipients, users):
    client = client_for(make_user(role, is_superuser=superuser))
    expected = {
        "pipeline_arctriggerevent": events,
        "notifications_notificationlog": logs,
        "notifications_notificationrecipient": recipients,
        "users_user": users,
    }
    actual = {name: client.get(reverse(f"admin:{name}_changelist")).status_code for name in expected}
    assert actual == expected


def test_inactive_admin_has_no_permissions():
    user = make_user("admin", is_active=False)
    assert not user.has_perm("users.view_user")
    assert not user.can_review


# -- Reviewing --------------------------------------------------------------


@pytest.mark.parametrize(("role", "superuser"), [("reviewer", False), ("admin", False), ("viewer", True)])
def test_review_succeeds_and_lands_on_event_list(event, role, superuser, django_capture_on_commit_callbacks):
    user = make_user(role, is_superuser=superuser)
    with patch(SEND_TASK) as task, django_capture_on_commit_callbacks(execute=True):
        response = client_for(user).post(review_url(event), {"action": "confirm"}, follow=True)
    event.refresh_from_db()
    assert response.status_code == 200
    assert (event.status, event.reviewed_by) == (TriggerEventStatus.CONFIRMED, user)
    task.delay.assert_called_once_with(event.pk)


def test_viewer_cannot_review_even_if_marked_staff(event):
    user = make_user("viewer")
    User.objects.filter(pk=user.pk).update(is_staff=True)
    client = client_for(user)
    with patch(SEND_TASK) as task:
        assert client.get(review_url(event)).status_code == 403
        assert client.post(review_url(event), {"action": "confirm"}).status_code == 403
    event.refresh_from_db()
    assert event.status == TriggerEventStatus.PENDING_REVIEW
    task.delay.assert_not_called()


def test_edit_form_cannot_change_review_fields(event):
    client = client_for(make_user("admin", is_superuser=True))
    url = reverse("admin:pipeline_arctriggerevent_change", args=[event.pk])
    data = {"trigger_date": "2026-01-02", "triggered_admin_areas_count": 0, "status": "sent", "review_notes": "x"}
    assert client.post(url, data).status_code == 302
    event.refresh_from_db()
    assert event.trigger_date == date(2026, 1, 2)
    assert (event.status, event.review_notes) == (TriggerEventStatus.PENDING_REVIEW, None)


# -- Managing users and recipients ------------------------------------------


def test_admin_adds_reviewer_who_can_log_in():
    client = client_for(make_user("admin"))
    data = {"email": "new@example.com", "password1": PASSWORD, "password2": PASSWORD, "name": "New", "role": "reviewer"}
    assert client.post(reverse("admin:users_user_add"), data).status_code == 302
    new_client = Client()
    new_client.post(reverse("admin:login"), {"username": "new@example.com", "password": PASSWORD})
    assert new_client.get(reverse("admin:pipeline_arctriggerevent_changelist")).status_code == 200


def test_admin_cannot_grant_superuser():
    admin, target = make_user("admin"), make_user("viewer")
    url = reverse("admin:users_user_change", args=[target.pk])
    data = {"email": target.email, "role": "reviewer", "is_active": "on", "is_superuser": "on"}
    assert client_for(admin).post(url, data).status_code == 302
    target.refresh_from_db()
    assert (target.role, target.is_staff, target.is_superuser) == ("reviewer", True, False)


def test_admin_cannot_take_over_superuser():
    superuser = make_user("admin", is_superuser=True)
    client = client_for(make_user("admin"))
    password_url = reverse("admin:auth_user_password_change", args=[superuser.pk])
    new = {"password1": "N3w-Str0ng-passphrase", "password2": "N3w-Str0ng-passphrase"}
    assert client.post(password_url, new).status_code == 403
    assert client.post(reverse("admin:users_user_change", args=[superuser.pk]), {"email": "a@b.co"}).status_code == 403
    superuser.refresh_from_db()
    assert superuser.check_password(PASSWORD)


@pytest.mark.parametrize(
    ("page", "query"),
    [
        ("users_user", 'password startswith "pbkdf2"'),
        ("admin_areas_adminarea", 'notification_recipients.added_by.password startswith "pbkdf2"'),
    ],
)
def test_search_cannot_reach_password_hashes(page, query):
    client = client_for(make_user("admin"))
    response = client.get(reverse(f"admin:{page}_changelist"), {"q": query, "q-l": "on"})
    assert "Unknown field" in response.content.decode()


def test_admin_manages_recipients():
    recipient = NotificationRecipient.objects.create(email="r@example.com")
    client = client_for(make_user("admin"))
    assert client.get(reverse("admin:notifications_notificationrecipient_add")).status_code == 200
    delete_url = reverse("admin:notifications_notificationrecipient_delete", args=[recipient.pk])
    assert client.post(delete_url, {"post": "yes"}).status_code == 302
    assert not NotificationRecipient.objects.exists()


# -- GraphQL ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "superuser", "allowed"),
    [
        (None, False, False),
        ("viewer", False, False),
        ("reviewer", False, False),
        ("admin", False, True),
        ("viewer", True, True),
    ],
)
def test_user_list_is_admin_only(role, superuser, allowed):
    client = client_for(make_user(role, is_superuser=superuser)) if role else Client()
    response = graphql(client, "{ users { results { id email role } } }")
    assert ("errors" not in response) is allowed


def test_public_events_show_reviewer_name_but_not_email(event):
    reviewer = make_user("reviewer", name="Rita")
    ArcTriggerEvent.objects.filter(pk=event.pk).update(reviewed_by=reviewer)
    named = graphql(Client(), "{ arcTriggerEvents { results { reviewedBy { name } } } }")
    assert named["data"]["arcTriggerEvents"]["results"] == [{"reviewedBy": {"name": "Rita"}}]
    leaked = graphql(Client(), "{ arcTriggerEvents { results { reviewedBy { email } } } }")
    assert "errors" in leaked
    assert reviewer.email not in str(leaked)


@pytest.mark.parametrize(("role", "superuser", "denied"), [("viewer", False, True), ("viewer", True, False)])
def test_review_mutation_uses_the_same_rule(event, role, superuser, denied):
    client = client_for(make_user(role, is_superuser=superuser))
    query = f'mutation {{ reviewTriggerEvent(input: {{id: "{event.pk}", action: "x"}}) {{ id }} }}'
    message = graphql(client, query)["errors"][0]["message"]
    assert (message == "Reviewer access required.") is denied
