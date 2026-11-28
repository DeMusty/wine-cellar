from http import HTTPStatus
from unittest.mock import Mock

import pytest
from django.test import override_settings
from django.urls import reverse
from pytest_django.asserts import assertRedirects, assertTemplateUsed


@pytest.mark.django_db
def test_user_settings_page(client, user):
    client.force_login(user)
    r = client.get(reverse("user-settings"))
    assert r.status_code == HTTPStatus.OK
    assertTemplateUsed(response=r, template_name="base.html")
    assertTemplateUsed(response=r, template_name="settings.html")

    data = {
        "language": "de-DE",
        "currency": "EUR",
        "max_wines_per_row": 0,
        "notifications": True,
    }
    r = client.post(reverse("user-settings"), data, follow=True)
    assert r.status_code == HTTPStatus.OK
    assertRedirects(response=r, expected_url=reverse("user-settings"))
    user_settings = user.user_settings
    assert user_settings.language == "de-DE"
    assert user_settings.currency == "EUR"
    assert user_settings.notifications

    data = {
        "language": "en-gb",
        "currency": "EUR",
        "max_wines_per_row": 0,
        "notifications": False,
    }
    r = client.post(reverse("user-settings"), data, follow=True)
    assert r.status_code == HTTPStatus.OK
    user_settings.refresh_from_db()
    assert user_settings.language == "en-gb"
    assert user_settings.currency == "EUR"
    assert not user_settings.notifications


@pytest.mark.django_db
def test_background_removal_is_a_separate_settings_page(client, user, monkeypatch):
    client.force_login(user)
    monkeypatch.setattr(
        "wine_cellar.apps.wine.background_removal.service_ready",
        Mock(side_effect=AssertionError("General settings must not check the service")),
    )
    page = client.get(reverse("user-settings"))
    assert page.status_code == HTTPStatus.OK
    assert b'id="background-removal"' not in page.content
    assert reverse("background-removal-settings").encode() in page.content


@pytest.mark.django_db
def test_user_settings_max_wines_per_row(client, user):
    client.force_login(user)
    data = {"language": "en-gb", "currency": "EUR", "max_wines_per_row": "4"}
    client.post(reverse("user-settings"), data)
    assert user.user_settings.max_wines_per_row == 4

    data["max_wines_per_row"] = "0"
    client.post(reverse("user-settings"), data)
    user.user_settings.refresh_from_db()
    assert user.user_settings.max_wines_per_row == 0

    data["max_wines_per_row"] = "6"
    r = client.post(reverse("user-settings"), data)
    assert r.status_code == HTTPStatus.OK
    assert "max_wines_per_row" in r.context_data["form"].errors


@pytest.mark.django_db
def test_user_settings_compact_wine_list(client, user):
    client.force_login(user)
    data = {"language": "en-gb", "currency": "EUR", "max_wines_per_row": "0"}
    client.post(reverse("user-settings"), {**data, "compact_wine_list": "on"})
    assert user.user_settings.compact_wine_list

    client.post(reverse("user-settings"), data)
    user.user_settings.refresh_from_db()
    assert not user.user_settings.compact_wine_list


@pytest.mark.django_db
def test_user_signup_disabled(client, user):
    r = client.get(reverse("account_signup"))
    assert r.status_code == HTTPStatus.OK
    assertTemplateUsed(response=r, template_name="base.html")
    assertTemplateUsed(response=r, template_name="account/signup_closed.html")


@override_settings(ENABLE_SIGNUPS=True)
@pytest.mark.django_db
def test_user_signup_enabled(client, user):
    r = client.get(reverse("account_signup"))
    assert r.status_code == HTTPStatus.OK
    assertTemplateUsed(response=r, template_name="base.html")
    assertTemplateUsed(response=r, template_name="account/signup.html")
