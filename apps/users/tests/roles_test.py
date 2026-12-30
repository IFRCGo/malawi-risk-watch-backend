from datetime import date
from importlib import import_module
from unittest.mock import patch

import pytest
from django.apps import apps as django_apps
from django.contrib.auth.models import Group
from django.test import Client
from django.urls import reverse

from apps.admin_areas.models import AdminArea
from apps.notifications.models import NotificationLog, NotificationRecipient
from apps.pipeline.models import (
    ArcIngestionRun,
    ArcRainfallObservation,
    ArcTriggerEvent,
    FloodForecastFile,
    FloodForecastImpact,
    JbaIngestionRun,
    TriggerEventStatus,
)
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
    ("role", "superuser", "events", "logs", "runs", "recipients", "users"),
    [
        ("viewer", False, 302, 302, 302, 302, 302),
        ("reviewer", False, 200, 200, 403, 403, 403),
        ("admin", False, 200, 200, 200, 200, 200),
        ("viewer", True, 200, 200, 200, 200, 200),
    ],
)
def test_admin_pages_by_role(role, superuser, events, logs, runs, recipients, users):
    client = client_for(make_user(role, is_superuser=superuser))
    expected = {
        "pipeline_arctriggerevent": events,
        "notifications_notificationlog": logs,
        "pipeline_arcingestionrun": runs,
        "pipeline_jbaingestionrun": runs,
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


def test_event_page_names_districts_and_links_to_review(event):
    area = AdminArea.objects.create(name="Mangochi", level=2, pcode="MW301")
    ArcTriggerEvent.objects.filter(pk=event.pk).update(affected_admin_areas=[area.pk])
    url = reverse("admin:pipeline_arctriggerevent_change", args=[event.pk])
    client = client_for(make_user("reviewer"))
    page = client.get(url).content.decode()
    assert "Mangochi" in page
    assert review_url(event) in page

    ArcTriggerEvent.objects.filter(pk=event.pk).update(status=TriggerEventStatus.REJECTED)
    assert review_url(event) not in client.get(url).content.decode()


# -- System-written records --------------------------------------------------


@pytest.fixture
def log(event) -> NotificationLog:
    recipient = NotificationRecipient.objects.create(email="r@example.com", name="Rec Ipient")
    return NotificationLog.objects.create(
        trigger_event=event,
        recipient=recipient,
        recipient_email=recipient.email,
        status=NotificationLog.Status.SENT,
    )


def test_nobody_edits_system_records_by_hand(log, event):
    area = AdminArea.objects.create(name="Mangochi", level=2, pcode="MW301")
    day = date(2026, 1, 2)
    forecast = {"forecast_issue_date": day, "forecast_target_date": day}
    records = [
        log,
        event,
        ArcRainfallObservation.objects.create(observation_date=day, admin_area=area, cell_trigger=False),
        FloodForecastFile.objects.create(**forecast),
        FloodForecastImpact.objects.create(admin_area=area, **forecast),
        ArcIngestionRun.objects.create(run_date=date(2026, 1, 2)),
        JbaIngestionRun.objects.create(run_date=date(2026, 1, 2)),
    ]
    client = client_for(make_user("admin", is_superuser=True))
    for record in records:
        name = f"admin:{record._meta.app_label}_{record._meta.model_name}"
        assert client.get(reverse(f"{name}_change", args=[record.pk])).status_code == 200
        assert client.post(reverse(f"{name}_change", args=[record.pk]), {"status": "failed"}).status_code == 403
        assert client.post(reverse(f"{name}_delete", args=[record.pk]), {"post": "yes"}).status_code == 403
        assert client.get(reverse(f"{name}_add")).status_code == 403


@pytest.mark.parametrize(("role", "linked"), [("reviewer", False), ("admin", True)])
def test_related_records_link_only_if_viewable(log, event, role, linked):
    reviewer = make_user("reviewer", name="Rita")
    ArcTriggerEvent.objects.filter(pk=event.pk).update(reviewed_by=reviewer)
    client = client_for(make_user(role))

    log_page = client.get(reverse("admin:notifications_notificationlog_change", args=[log.pk])).content.decode()
    recipient_url = reverse("admin:notifications_notificationrecipient_change", args=[log.recipient_id])
    assert "Rec Ipient" in log_page
    assert (recipient_url in log_page) is linked

    event_page = client.get(reverse("admin:pipeline_arctriggerevent_change", args=[event.pk])).content.decode()
    assert "Rita" in event_page
    assert (reverse("admin:users_user_change", args=[reviewer.pk]) in event_page) is linked


# -- Managing users and recipients ------------------------------------------


def test_admin_adds_reviewer_who_can_log_in():
    client = client_for(make_user("admin"))
    data = {"email": "new@example.com", "password1": PASSWORD, "password2": PASSWORD, "name": "New", "role": "reviewer"}
    assert client.post(reverse("admin:users_user_add"), data).status_code == 302
    new_client = Client()
    new_client.post(reverse("admin:login"), {"username": "new@example.com", "password": PASSWORD})
    assert new_client.get(reverse("admin:pipeline_arctriggerevent_changelist")).status_code == 200


def test_admin_cannot_grant_superuser():
    admin, target = make_user("admin"), make_user("admin")
    url = reverse("admin:users_user_change", args=[target.pk])
    data = {"email": target.email, "name": "Edited", "role": "admin", "is_active": "on", "is_superuser": "on"}
    assert client_for(admin).post(url, data).status_code == 302
    target.refresh_from_db()
    assert (target.name, target.is_superuser) == ("Edited", False)


@pytest.mark.parametrize(("role", "shown"), [("viewer", False), ("reviewer", False), ("admin", True)])
def test_superuser_checkbox_shows_only_for_admin_role(role, shown):
    client = client_for(make_user("admin", is_superuser=True))
    data = {"email": "new@example.com", "password1": PASSWORD, "password2": PASSWORD, "name": "New", "role": role}
    assert 'name="is_superuser"' not in client.get(reverse("admin:users_user_add")).content.decode()
    # Saving a new user opens their edit page
    page = client.post(reverse("admin:users_user_add"), data, follow=True).content.decode()
    assert 'name="role"' in page
    for field in ("is_superuser", "groups", "user_permissions"):
        assert (f'name="{field}"' in page) is shown

    user = User.objects.get(email="new@example.com")
    data = {"email": user.email, "role": role, "is_active": "on", "is_superuser": "on"}
    client.post(reverse("admin:users_user_change", args=[user.pk]), data)
    user.refresh_from_db()
    assert user.is_superuser is shown


def test_superuser_must_have_admin_role():
    client = client_for(make_user("admin", is_superuser=True))
    target = make_user("admin", is_superuser=True)
    url = reverse("admin:users_user_change", args=[target.pk])
    data = {"email": target.email, "role": "viewer", "is_active": "on"}
    assert "must have the Admin role" in client.post(url, {**data, "is_superuser": "on"}).content.decode()
    assert client.post(url, data).status_code == 302
    target.refresh_from_db()
    assert (target.role, target.is_superuser, target.is_staff) == ("viewer", False, False)


def test_leftover_permissions_stay_visible_after_demotion():
    target = make_user("reviewer")
    target.groups.add(Group.objects.create(name="Extra"))
    client = client_for(make_user("admin", is_superuser=True))
    page = client.get(reverse("admin:users_user_change", args=[target.pk])).content.decode()
    assert 'name="groups"' in page
    assert 'name="is_superuser"' not in page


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
        ("pipeline_arcingestionrun", "observations.id > 0"),
        ("pipeline_jbaingestionrun", "impacts.id > 0"),
        ("admin_areas_adminarea", 'notification_recipients.added_by.password startswith "pbkdf2"'),
    ],
)
def test_search_cannot_reach_password_hashes(page, query):
    client = client_for(make_user("admin"))
    response = client.get(reverse(f"admin:{page}_changelist"), {"q": query, "q-l": "on"})
    assert "Unknown field" in response.content.decode()


def test_added_by_is_always_the_logged_in_admin():
    first, second = make_user("admin"), make_user("admin")
    area = AdminArea.objects.create(name="Mangochi", level=2, pcode="MW301")
    add_url = reverse("admin:notifications_notificationrecipient_add")
    data = {"email": "r@example.com", "admin_areas": [area.pk], "is_active": "on", "added_by": second.pk}
    assert "Added by" not in client_for(first).get(add_url).content.decode()
    assert client_for(first).post(add_url, data).status_code == 302
    recipient = NotificationRecipient.objects.get()
    assert recipient.added_by == first

    # A later edit by someone else keeps the original admin
    change_url = reverse("admin:notifications_notificationrecipient_change", args=[recipient.pk])
    assert client_for(second).post(change_url, {**data, "name": "Edited"}).status_code == 302
    recipient.refresh_from_db()
    assert (recipient.name, recipient.added_by) == ("Edited", first)


def test_recipients_take_districts_only():
    region = AdminArea.objects.create(name="Southern", level=1, pcode="MW3")
    district = AdminArea.objects.create(name="Mangochi", level=2, pcode="MW301")
    client = client_for(make_user("admin"))
    picker = {"app_label": "notifications", "model_name": "notificationrecipient", "field_name": "admin_areas"}
    results = client.get(reverse("admin:autocomplete"), picker).json()["results"]
    assert [result["id"] for result in results] == [str(district.pk)]

    data = {"email": "r@example.com", "admin_areas": [region.pk], "is_active": "on"}
    assert client.post(reverse("admin:notifications_notificationrecipient_add"), data).status_code == 200
    assert not NotificationRecipient.objects.exists()


def test_emails_are_unique_ignoring_case():
    district = AdminArea.objects.create(name="Mangochi", level=2, pcode="MW301")
    NotificationRecipient.objects.create(email="r@example.com")
    make_user("viewer", name="V")
    User.objects.filter(name="V").update(email="v@example.com")
    client = client_for(make_user("admin"))
    recipient = {"email": "R@example.com", "admin_areas": [district.pk], "is_active": "on"}
    user = {"email": "V@example.com", "password1": PASSWORD, "password2": PASSWORD, "role": "viewer"}
    for page, data in (("notifications_notificationrecipient", recipient), ("users_user", user)):
        assert "already exists" in client.post(reverse(f"admin:{page}_add"), data).content.decode()


def test_last_login_cannot_be_edited():
    target = make_user("reviewer")
    data = {
        "email": target.email,
        "role": "reviewer",
        "is_active": "on",
        "last_login_0": "2020-01-01",
        "last_login_1": "0:00",
    }
    client_for(make_user("admin")).post(reverse("admin:users_user_change", args=[target.pk]), data)
    target.refresh_from_db()
    assert target.last_login is None


@pytest.mark.parametrize(("password", "explained"), [(PASSWORD, True), ("wrong", False)])
def test_viewer_is_told_why_login_fails(password, explained):
    viewer = make_user("viewer")
    page = Client().post(reverse("admin:login"), {"username": viewer.email, "password": password}).content.decode()
    assert ("does not have access to this panel" in page) is explained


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
