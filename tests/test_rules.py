from dataclasses import FrozenInstanceError

import pytest

from app.config import BusinessSettings, ConfigError, get_settings
from app.rules import Decision, evaluate


def test_immutable_defaults(analysis):
    policy = get_settings().business
    assert policy == BusinessSettings()
    assert policy.crm_intents == {"sales", "support", "billing", "general"}
    assert policy.review_intents == {"unknown"}
    assert evaluate(analysis, policy) == Decision(sync_crm=True)
    with pytest.raises(FrozenInstanceError):
        policy.crm_enabled = False


@pytest.mark.parametrize("name,value", [
    ("MIN_AI_CONFIDENCE", value) for value in ("nan", "inf", "-inf", "-0.1", "1.1", "", "secret")
] + [
    ("CRM_ENABLED", "1"), ("CRM_ENABLED", "yes"), ("CRM_ENABLED", "False"),
    ("NOTIFICATION_MIN_URGENCY", "urgent"), ("NOTIFICATION_MIN_URGENCY", ""),
    ("CRM_INTENTS", "unknown"), ("CRM_INTENTS", "support,spam"), ("CRM_INTENTS", ""),
    ("CRM_INTENTS", "sales, sales"), ("CRM_INTENTS", "support,,general"),
    ("REVIEW_INTENTS", "unknown,"), ("REVIEW_INTENTS", "sales,secret"),
    ("REVIEW_INTENTS", "unknown,unknown"), ("REVIEW_INTENTS", ""),
])
def test_invalid_policy(monkeypatch, name, value):
    key = "BUSINESS_" + name
    monkeypatch.setenv(key, value)
    with pytest.raises(ConfigError) as exc:
        get_settings()
    assert str(exc.value) == f"{key} is invalid."


@pytest.mark.parametrize("minimum,expected", [
    ("low", [True, True, True]), ("medium", [False, True, True]),
    ("high", [False, False, True]), ("off", [False, False, False]),
])
def test_ordinary_threshold(monkeypatch, analysis, minimum, expected):
    monkeypatch.setenv("BUSINESS_NOTIFICATION_MIN_URGENCY", minimum)
    monkeypatch.setenv("BUSINESS_CRM_ENABLED", "false")
    policy = get_settings().business
    for urgency, notify in zip(("low", "medium", "high"), expected):
        analysis.urgency = urgency
        assert evaluate(analysis, policy) == Decision(
            urgency_reason=f"{urgency.capitalize()} urgency" if notify else None
        )


def test_review_precedes_spam_and_crm(monkeypatch, analysis):
    monkeypatch.setenv("BUSINESS_REVIEW_INTENTS", "support, spam")
    monkeypatch.setenv("BUSINESS_MIN_AI_CONFIDENCE", "1")
    monkeypatch.setenv("BUSINESS_NOTIFICATION_MIN_URGENCY", "low")
    policy = get_settings().business
    for intent in ("support", "spam", "unknown"):
        analysis.intent = intent
        analysis.confidence = 0.99
        assert evaluate(analysis, policy) == Decision(review_reason="Low confidence")
        analysis.confidence = 1
        reason = "Unknown intent" if intent == "unknown" else "Intent requires review"
        assert evaluate(analysis, policy) == Decision(review_reason=reason)


@pytest.mark.parametrize("email", [None, "  ", "invalid", "user@bad..example", "person@example.com"])
def test_crm_requires_allowed_intent_and_usable_email(monkeypatch, analysis, email):
    monkeypatch.setenv("BUSINESS_CRM_INTENTS", "sales, billing")
    analysis.extracted_data.email = email
    policy = get_settings().business
    assert not evaluate(analysis, policy).sync_crm
    analysis.intent = "billing"
    assert evaluate(analysis, policy).sync_crm == (email == "person@example.com")
