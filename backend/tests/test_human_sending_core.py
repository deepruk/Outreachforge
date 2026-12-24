"""Core tests for lib.human_sending (pure helpers, no network/DB)."""
from datetime import date, datetime, timedelta, timezone

import pytest

from lib.human_sending import (
    DISPOSABLE_EMAIL_DOMAINS,
    FREE_EMAIL_DOMAINS,
    HOLIDAYS_2026_2027,
    ROLE_LOCAL_PARTS,
    GuardrailConfig,
    ImapBackoffConfig,
    check_domain_cap,
    classify_email,
    daily_volume_factor,
    days_until_next_holiday,
    domain_cap_remaining,
    email_domain,
    evaluate_inbox_guardrail,
    generate_positive_reply_draft,
    holiday_on,
    holidays_for,
    holidays_on,
    imap_auth_backoff_schedule,
    imap_auth_backoff_seconds,
    imap_auth_decision,
    imap_status_for_failures,
    infer_recipient_timezone,
    is_disposable_email,
    is_free_email,
    is_holiday,
    is_role_email,
    next_holiday,
    normalize_email,
    normalize_holiday_country,
    ramp_back_limits,
    varied_daily_volume,
)

# ---------------------------------------------------------------------------
# Guardrail
# ---------------------------------------------------------------------------

def test_guardrail_defaults_are_conservative():
    cfg = GuardrailConfig()
    assert cfg.min_sent == 50
    assert cfg.bounce_rate_threshold == 0.05
    assert cfg.complaint_rate_threshold == 0.01
    assert cfg.min_bounce_count >= 2
    assert cfg.min_complaint_count >= 2
    assert cfg.ramp_back_factor == 0.5


def test_guardrail_insufficient_data_never_rests():
    # Even a catastrophic rate cannot pause an inbox below min_sent.
    d = evaluate_inbox_guardrail(49, 49, unsubscribes=10)
    assert d.action == "allow"
    assert d.should_rest is False
    assert d.rest_days == 0
    assert "insufficient_data" in d.reasons[0]
    assert evaluate_inbox_guardrail(0, 0).action == "allow"


def test_guardrail_healthy_inbox_allows_full_volume():
    d = evaluate_inbox_guardrail(500, 5, unsubscribes=2, base_daily_limit=40)
    assert d.action == "allow"
    assert d.volume_factor == 1.0
    assert d.suggested_daily_limit == 40
    assert d.resume_on is None


def test_guardrail_bounce_rest_above_five_percent():
    d = evaluate_inbox_guardrail(
        100, 6, base_daily_limit=40, evaluated_on=date(2026, 12, 24)
    )
    assert d.action == "rest"
    assert d.should_rest is True
    assert d.bounce_rate == pytest.approx(0.06)
    assert d.rest_days == 3
    assert d.resume_on == date(2026, 12, 27)
    assert d.volume_factor == 0.5
    assert d.suggested_daily_limit == 20
    assert any("bounce_rate" in r for r in d.reasons)


def test_guardrail_exactly_at_threshold_does_not_rest():
    # Thresholds are strict (>5%, >1%): exactly 5% bounces is watch, not rest.
    d = evaluate_inbox_guardrail(100, 5)
    assert d.action == "watch"
    # Exactly 1% complaint proxy (2/200, min count met) is watch, not rest.
    d2 = evaluate_inbox_guardrail(200, 0, unsubscribes=2)
    assert d2.action == "watch"


def test_guardrail_min_counts_block_small_sample_rest():
    # 1 unsubscribe in 50 sends is 2% (>1%) but below the min count of 2.
    d = evaluate_inbox_guardrail(50, 0, unsubscribes=1)
    assert d.action == "allow"
    # 2 bounces in 30... below min_sent entirely; use custom min_sent to
    # isolate the min-bounce-count rule: 2/30 = 6.7% > 5% but only 2 bounces.
    cfg = GuardrailConfig(min_sent=30)
    d2 = evaluate_inbox_guardrail(30, 2, config=cfg)
    assert d2.action == "allow"
    d3 = evaluate_inbox_guardrail(30, 3, config=cfg)
    assert d3.action == "rest"


def test_guardrail_complaint_proxy_combines_unsubscribe_and_remove():
    d = evaluate_inbox_guardrail(
        200, 0, unsubscribes=2, remove_requests=1,
        evaluated_on=datetime(2026, 12, 24, 10, 30, tzinfo=timezone.utc),
    )
    assert d.action == "rest"
    assert d.complaint_proxy_count == 3
    assert d.complaint_rate == pytest.approx(0.015)
    assert d.rest_days == 5  # complaint rest is longer than bounce rest
    assert d.resume_on == date(2026, 12, 29)


def test_guardrail_both_triggers_take_longest_rest_and_both_reasons():
    d = evaluate_inbox_guardrail(100, 10, unsubscribes=5)
    assert d.action == "rest"
    assert d.rest_days == 5
    assert len(d.reasons) == 2


def test_guardrail_watch_reduces_volume_without_rest():
    d = evaluate_inbox_guardrail(100, 4, base_daily_limit=40)  # 4% bounces
    assert d.action == "watch"
    assert d.rest_days == 0
    assert d.volume_factor == 0.75
    assert d.suggested_daily_limit == 30


def test_guardrail_rates_capped_and_suggested_limit_floors():
    # Rolling-window attribution can push a numerator above sent; cap at 100%.
    d = evaluate_inbox_guardrail(50, 60, base_daily_limit=3)
    assert d.bounce_rate == 1.0
    assert d.action == "rest"
    assert d.suggested_daily_limit == 1  # floor(3 * 0.5), never below 1
    assert evaluate_inbox_guardrail(50, 0, base_daily_limit=0).suggested_daily_limit == 0
    assert evaluate_inbox_guardrail(50, 0).suggested_daily_limit is None


def test_guardrail_custom_config_and_validation():
    cfg = GuardrailConfig(min_sent=10, bounce_rate_threshold=0.02,
                          min_bounce_count=1, rest_days_bounce=7)
    d = evaluate_inbox_guardrail(100, 3, config=cfg)
    assert d.action == "rest" and d.rest_days == 7
    with pytest.raises(ValueError):
        evaluate_inbox_guardrail(-1, 0)
    with pytest.raises(ValueError):
        evaluate_inbox_guardrail(100, -1)
    with pytest.raises(ValueError):
        evaluate_inbox_guardrail(100, 0, unsubscribes=True)  # bool is not a count
    with pytest.raises(ValueError):
        GuardrailConfig(min_sent=0)
    with pytest.raises(ValueError):
        GuardrailConfig(bounce_rate_threshold=1.5)
    with pytest.raises(ValueError):
        GuardrailConfig(ramp_back_factor=0)


def test_ramp_back_limits_default_curve():
    assert ramp_back_limits(40) == (20, 30, 40)
    assert ramp_back_limits(10) == (5, 7, 10)
    assert ramp_back_limits(0) == (0, 0, 0)
    assert ramp_back_limits(1) == (1, 1, 1)
    cfg = GuardrailConfig(ramp_back_days=1, ramp_back_factor=0.25)
    assert ramp_back_limits(40, cfg) == (10,)
    cfg5 = GuardrailConfig(ramp_back_days=5)
    limits = ramp_back_limits(100, cfg5)
    assert limits[0] == 50 and limits[-1] == 100
    assert list(limits) == sorted(limits)  # monotonic
    with pytest.raises(ValueError):
        ramp_back_limits(-5)


# ---------------------------------------------------------------------------
# Domain cap
# ---------------------------------------------------------------------------

def test_domain_cap_remaining_basic_and_reserved():
    assert domain_cap_remaining(30, 100) == 70
    assert domain_cap_remaining(30, 100, reserved=20) == 50
    assert domain_cap_remaining(100, 100) == 0
    assert domain_cap_remaining(150, 100) == 0  # cap lowered mid-day
    assert domain_cap_remaining(0, 0) == 0


def test_domain_cap_uncapped():
    assert domain_cap_remaining(10_000, None) is None
    d = check_domain_cap(10_000, None, reserved=5)
    assert d.remaining is None and d.exhausted is False and d.utilization is None


def test_domain_cap_decision_fields():
    d = check_domain_cap(80, 100, reserved=20)
    assert d.remaining == 0 and d.exhausted is True
    assert d.utilization == pytest.approx(1.0)
    d2 = check_domain_cap(25, 100)
    assert d2.utilization == pytest.approx(0.25) and d2.exhausted is False
    assert check_domain_cap(0, 0).utilization is None
    with pytest.raises(ValueError):
        domain_cap_remaining(-1, 100)
    with pytest.raises(ValueError):
        domain_cap_remaining(0, -100)


# ---------------------------------------------------------------------------
# IMAP backoff
# ---------------------------------------------------------------------------

def test_imap_backoff_exponential_and_capped():
    assert imap_auth_backoff_seconds(0) == 0
    assert imap_auth_backoff_schedule(6) == (300, 600, 1200, 2400, 4800, 9600)
    assert imap_auth_backoff_seconds(20) == 86_400  # capped at 24h
    assert imap_auth_backoff_seconds(10_000) == 86_400  # no overflow
    schedule = imap_auth_backoff_schedule(12)
    assert list(schedule) == sorted(schedule)
    assert imap_auth_backoff_schedule(0) == ()


def test_imap_backoff_custom_config():
    cfg = ImapBackoffConfig(base_seconds=60, multiplier=3.0, max_seconds=1000)
    assert imap_auth_backoff_schedule(4, cfg) == (60, 180, 540, 1000)
    flat = ImapBackoffConfig(base_seconds=120, multiplier=1.0, max_seconds=120)
    assert imap_auth_backoff_schedule(3, flat) == (120, 120, 120)
    with pytest.raises(ValueError):
        ImapBackoffConfig(base_seconds=0)
    with pytest.raises(ValueError):
        ImapBackoffConfig(base_seconds=100, max_seconds=50)
    with pytest.raises(ValueError):
        ImapBackoffConfig(multiplier=0.5)
    with pytest.raises(ValueError):
        imap_auth_backoff_seconds(-1)


def test_imap_status_error_threshold():
    assert imap_status_for_failures(0) == "ok"
    assert imap_status_for_failures(1) == "backoff"
    assert imap_status_for_failures(4) == "backoff"
    assert imap_status_for_failures(5) == "error"
    assert imap_status_for_failures(50) == "error"
    cfg = ImapBackoffConfig(error_threshold=3)
    assert imap_status_for_failures(3, cfg) == "error"


def test_imap_decision_retry_at():
    last = datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc)
    d = imap_auth_decision(2, last_failure_at=last)
    assert d.status == "backoff" and d.should_mark_error is False
    assert d.delay_seconds == 600
    assert d.retry_at == last + timedelta(seconds=600)
    d_err = imap_auth_decision(5, last_failure_at=last)
    assert d_err.should_mark_error is True
    assert imap_auth_decision(0, last_failure_at=last).retry_at is None
    assert imap_auth_decision(3).retry_at is None


# ---------------------------------------------------------------------------
# Daily volume variation
# ---------------------------------------------------------------------------

def test_volume_factor_deterministic_and_normalised():
    day = date(2026, 12, 21)  # Monday
    a = daily_volume_factor("Deep@Example.com", day)
    assert a == daily_volume_factor(" deep@example.com ", day)
    assert a == daily_volume_factor("deep@example.com", datetime(2026, 12, 21, 23, 59))
    assert 0.85 <= a <= 1.15
    # Different senders/days (almost always) differ.
    assert daily_volume_factor("other@example.com", day) != a
    factors = {daily_volume_factor("deep@example.com", day + timedelta(days=i))
               for i in range(14)}
    assert len(factors) > 10


def test_volume_factor_band_bounds_and_zero_band():
    for i in range(60):
        f = daily_volume_factor(f"sender{i}@x.com", date(2026, 12, 21))
        assert 0.85 <= f <= 1.15
        f2 = daily_volume_factor(f"sender{i}@x.com", date(2026, 12, 21), band=0.3)
        assert 0.7 <= f2 <= 1.3
    monday = date(2026, 12, 21)
    assert daily_volume_factor("a@x.com", monday, band=0) == 1.0
    with pytest.raises(ValueError):
        daily_volume_factor("", monday)
    with pytest.raises(ValueError):
        daily_volume_factor("a@x.com", monday, band=1.0)
    with pytest.raises(ValueError):
        daily_volume_factor("a@x.com", monday, band=-0.1)
    with pytest.raises(ValueError):
        daily_volume_factor("a@x.com", monday, friday_factor=0)


def test_volume_friday_is_lighter():
    friday = date(2026, 12, 25)
    assert friday.weekday() == 4
    # With band=0 the Friday factor is exactly friday_factor.
    assert daily_volume_factor("a@x.com", friday, band=0) == pytest.approx(0.8)
    assert daily_volume_factor("a@x.com", friday, band=0, friday_factor=0.5) == 0.5
    assert varied_daily_volume(40, "a@x.com", friday, band=0) == 32
    assert varied_daily_volume(40, "a@x.com", date(2026, 12, 21), band=0) == 40
    # Even with variation, Friday never exceeds the non-Friday ceiling.
    for i in range(30):
        assert daily_volume_factor(f"s{i}@x.com", friday) <= 1.15 * 0.8 + 1e-9


def test_varied_daily_volume_edges():
    monday = date(2026, 12, 21)
    assert varied_daily_volume(0, "a@x.com", monday) == 0
    assert varied_daily_volume(1, "a@x.com", monday) >= 1
    for i in range(30):
        v = varied_daily_volume(40, f"s{i}@x.com", monday)
        assert 34 <= v <= 46  # round(40 * [0.85, 1.15])
    with pytest.raises(ValueError):
        varied_daily_volume(-1, "a@x.com", monday)


# ---------------------------------------------------------------------------
# Holidays
# ---------------------------------------------------------------------------

def test_holiday_calendar_shape():
    assert len(holidays_for("US", 2026)) == 11
    # 11 federal holidays + New Year 2028 observed on Fri 2027-12-31.
    assert len(holidays_for("US", 2027)) == 12
    assert len(holidays_for("UK", 2026)) == 8
    assert len(holidays_for("UK", 2027)) == 8
    assert len(holidays_for("IN", 2026)) == 17
    assert len(holidays_for("IN", 2027)) == 17
    assert holidays_for("US", 2028) == ()
    assert holidays_for("US", 2025) == ()
    days = [h.day for h in HOLIDAYS_2026_2027]
    assert days == sorted(days)
    assert all(date(2026, 1, 1) <= d <= date(2027, 12, 31) for d in days)


def test_holiday_country_aliases_and_errors():
    assert normalize_holiday_country("USA") == "US"
    assert normalize_holiday_country("United States") == "US"
    assert normalize_holiday_country("GB") == "UK"
    assert normalize_holiday_country("united kingdom") == "UK"
    assert normalize_holiday_country("India") == "IN"
    assert normalize_holiday_country(" in ") == "IN"
    with pytest.raises(ValueError):
        normalize_holiday_country("FR")
    with pytest.raises(ValueError):
        holidays_for("Canada")


def test_us_holidays_observed_dates():
    assert holiday_on("US", date(2026, 7, 3)).name == "Independence Day"
    assert holiday_on("US", date(2026, 7, 3)).observed is True
    assert holiday_on("US", date(2026, 7, 4)) is None  # Saturday, observed Fri
    assert is_holiday("US", date(2026, 11, 26))  # Thanksgiving
    assert is_holiday("US", date(2027, 6, 18))   # Juneteenth observed
    assert is_holiday("US", date(2027, 7, 5))    # Independence observed
    assert is_holiday("US", date(2027, 12, 24))  # Christmas observed
    assert holiday_on("US", date(2027, 12, 31)).name == "New Year's Day"
    assert not is_holiday("US", date(2026, 12, 24))


def test_uk_holidays_substitute_days():
    assert holiday_on("UK", date(2026, 4, 3)).name == "Good Friday"
    assert holiday_on("UK", date(2026, 4, 6)).name == "Easter Monday"
    boxing = holiday_on("UK", date(2026, 12, 28))
    assert boxing.name == "Boxing Day" and boxing.observed is True
    assert holiday_on("UK", date(2027, 12, 27)).name == "Christmas Day"
    assert holiday_on("UK", date(2027, 12, 28)).name == "Boxing Day"
    assert not is_holiday("UK", date(2026, 11, 26))  # no Thanksgiving in UK


def test_in_holidays_and_tentative_flags():
    assert holiday_on("IN", date(2026, 1, 26)).name == "Republic Day"
    assert holiday_on("IN", date(2026, 11, 8)).name.startswith("Diwali")
    assert holiday_on("IN", date(2027, 10, 29)).name.startswith("Diwali")
    assert holiday_on("IN", date(2026, 3, 4)).name == "Holi"
    eid = holiday_on("IN", date(2027, 3, 10))
    assert eid.name == "Id-ul-Fitr" and eid.tentative is True
    assert holiday_on("IN", date(2026, 1, 26)).tentative is False
    # Two gazetted holidays share 2027-08-15.
    both = holidays_on("IN", date(2027, 8, 15))
    assert {h.name for h in both} == {"Independence Day", "Milad-un-Nabi"}


def test_next_holiday_inclusive_exclusive_and_end_of_calendar():
    christmas = next_holiday("UK", date(2026, 12, 24))
    assert christmas.day == date(2026, 12, 25)
    assert days_until_next_holiday("UK", date(2026, 12, 24)) == 1
    # Inclusive: starting on the holiday returns it; exclusive skips it.
    assert next_holiday("UK", date(2026, 12, 25)).day == date(2026, 12, 25)
    assert next_holiday("UK", date(2026, 12, 25), inclusive=False).day == date(2026, 12, 28)
    assert days_until_next_holiday("UK", date(2026, 12, 25)) == 0
    # Cross-year and past-the-end behaviour.
    assert next_holiday("US", date(2026, 12, 26)).day == date(2027, 1, 1)
    assert next_holiday("IN", date(2027, 12, 26)) is None
    assert days_until_next_holiday("IN", date(2028, 1, 1)) is None
    # Datetime input is accepted.
    assert next_holiday("IN", datetime(2026, 10, 1, 9, 0)).day == date(2026, 10, 2)


# ---------------------------------------------------------------------------
# Timezone inference
# ---------------------------------------------------------------------------

def test_timezone_us_states_code_and_name():
    tx = infer_recipient_timezone(state="TX")
    assert tx.timezone == "America/Chicago" and tx.source == "state"
    assert tx.confidence == "medium"  # split state (El Paso is Mountain)
    ny = infer_recipient_timezone(state="New York")
    assert ny.timezone == "America/New_York" and ny.confidence == "high"
    assert infer_recipient_timezone(state="ca").timezone == "America/Los_Angeles"
    assert infer_recipient_timezone(state="AZ").timezone == "America/Phoenix"
    assert infer_recipient_timezone(state="AK").timezone == "America/Anchorage"
    assert infer_recipient_timezone(state="HI").timezone == "Pacific/Honolulu"
    assert infer_recipient_timezone(state="DC").timezone == "America/New_York"


def test_timezone_uk_and_in():
    assert infer_recipient_timezone(country="UK").timezone == "Europe/London"
    assert infer_recipient_timezone(country="United Kingdom").confidence == "high"
    assert infer_recipient_timezone(state="Scotland").timezone == "Europe/London"
    assert infer_recipient_timezone(country="IN").timezone == "Asia/Kolkata"
    assert infer_recipient_timezone(country="India").timezone == "Asia/Kolkata"
    assert infer_recipient_timezone(state="Maharashtra").timezone == "Asia/Kolkata"
    assert infer_recipient_timezone(state="Karnataka").confidence == "high"


def test_timezone_ambiguous_codes_use_context():
    # IN as a state is Indiana; as a country it is India.
    assert infer_recipient_timezone(state="IN").timezone == (
        "America/Indiana/Indianapolis"
    )
    assert infer_recipient_timezone(country="IN").timezone == "Asia/Kolkata"
    # CA as a state is California; as a country it is Canada.
    assert infer_recipient_timezone(state="CA").timezone == "America/Los_Angeles"
    ca_country = infer_recipient_timezone(country="CA")
    assert ca_country.timezone == "America/Toronto"
    assert ca_country.confidence == "medium"  # multi-zone country
    # WA with an Australian hint is Western Australia, not Washington.
    assert infer_recipient_timezone(state="WA", country="AU").timezone == (
        "Australia/Perth"
    )
    assert infer_recipient_timezone(state="WA", country="US").timezone == (
        "America/Los_Angeles"
    )
    # Georgia the state vs Georgia the country.
    assert infer_recipient_timezone(state="Georgia").timezone == "America/New_York"
    assert infer_recipient_timezone(country="Georgia").timezone == "Asia/Tbilisi"


def test_timezone_state_beats_country_and_common_countries():
    # A known state is more precise than a multi-zone country.
    d = infer_recipient_timezone(state="IL", country="US")
    assert d.timezone == "America/Chicago" and d.source == "state"
    assert infer_recipient_timezone(country="US").confidence == "medium"
    assert infer_recipient_timezone(country="DE").timezone == "Europe/Berlin"
    assert infer_recipient_timezone(country="AE").timezone == "Asia/Dubai"
    assert infer_recipient_timezone(country="SG").timezone == "Asia/Singapore"
    assert infer_recipient_timezone(state="Ontario", country="CA").timezone == (
        "America/Toronto"
    )
    assert infer_recipient_timezone(state="BC", country="Canada").timezone == (
        "America/Vancouver"
    )
    assert infer_recipient_timezone(state="NSW", country="AU").timezone == (
        "Australia/Sydney"
    )


def test_timezone_custom_fields_priority():
    # Explicit timezone wins over everything.
    d = infer_recipient_timezone(
        state="TX", country="US",
        custom_fields={"timezone": "Europe/London"},
    )
    assert d.timezone == "Europe/London" and d.source == "custom_timezone"
    assert d.confidence == "high"
    # Abbreviations map to DST-aware zones, not fixed offsets.
    est = infer_recipient_timezone(custom_fields={"tz": "EST"})
    assert est.timezone == "America/New_York" and est.confidence == "medium"
    assert infer_recipient_timezone(
        custom_fields={"Time Zone": "PST"}
    ).timezone == "America/Los_Angeles"
    # UTC offset form.
    off = infer_recipient_timezone(custom_fields={"recipient_timezone": "UTC+5:30"})
    assert off.timezone == "UTC+05:30" and off.confidence == "medium"
    # Custom state/country when no explicit args.
    d2 = infer_recipient_timezone(custom_fields={"state": "CO", "country": "US"})
    assert d2.timezone == "America/Denver" and d2.source == "custom_state"
    d3 = infer_recipient_timezone(custom_fields={"country_code": "GB"})
    assert d3.timezone == "Europe/London" and d3.source == "custom_country"


def test_timezone_free_text_location_low_confidence():
    d = infer_recipient_timezone(custom_fields={"location": "Austin, TX"})
    assert d.timezone == "America/Chicago" and d.confidence == "low"
    assert infer_recipient_timezone(
        custom_fields={"city": "London"}
    ).timezone == "Europe/London"
    assert infer_recipient_timezone(
        custom_fields={"location": "Mumbai, India"}
    ).timezone == "Asia/Kolkata"
    assert infer_recipient_timezone(
        custom_fields={"address": "Somewhere in Texas"}
    ).timezone == "America/Chicago"


def test_timezone_unknown_returns_none():
    assert infer_recipient_timezone() is None
    assert infer_recipient_timezone(state="Atlantis") is None
    assert infer_recipient_timezone(country="XX") is None
    assert infer_recipient_timezone(custom_fields={"timezone": "Mars/Olympus"}) is None
    assert infer_recipient_timezone(custom_fields={"location": "Remote"}) is None
    assert infer_recipient_timezone(custom_fields={}) is None


# ---------------------------------------------------------------------------
# Positive reply draft
# ---------------------------------------------------------------------------

def test_draft_full_inputs_human_tone_and_never_sends():
    draft = generate_positive_reply_draft(
        recipient_name="Dr. Sarah Lee",
        sender_name="Deepanshu Singh",
        topic="booking more meetings for your agency.",
        proposed_times=["Tue 10am ET", "Wed 2pm ET"],
        booking_link="https://cal.example.com/deepanshu",
        original_subject="Quick idea for Acme",
    )
    assert draft.requires_review is True
    assert draft.send_automatically is False
    assert draft.subject_suggestion == "Re: Quick idea for Acme"
    body = draft.body
    assert body.startswith("Hi Sarah,")
    assert "appreciate it" in body  # acknowledges the reply first
    assert "booking more meetings for your agency" in body
    assert "Tue 10am ET or Wed 2pm ET" in body
    assert "https://cal.example.com/deepanshu" in body
    assert body.rstrip().endswith("Deepanshu")
    # No template/AI-sounding filler.
    for phrase in ("I hope this email finds you well", "synergy",
                   "circle back", "touch base", "delve"):
        assert phrase not in body


def test_draft_minimal_inputs_asks_for_time():
    draft = generate_positive_reply_draft()
    assert draft.body.startswith("Hi there,")
    assert "What time works best for you this week?" in draft.body
    assert draft.subject_suggestion is None
    assert draft.body.rstrip().endswith("Best,")


def test_draft_link_only_and_times_only():
    link_only = generate_positive_reply_draft(
        recipient_name="Tom", booking_link="https://x.example/book"
    )
    assert "grab a time that suits you here" in link_only.body
    assert "What time works" not in link_only.body
    times_only = generate_positive_reply_draft(
        proposed_times=["Mon 9am", "Tue 11am", "Wed 3pm"]
    )
    assert "Mon 9am, Tue 11am, or Wed 3pm" in times_only.body


def test_draft_subject_re_prefix_not_doubled_and_variants():
    assert generate_positive_reply_draft(
        original_subject="Re: Hello"
    ).subject_suggestion == "Re: Hello"
    bodies = {generate_positive_reply_draft(variant=v).body for v in range(3)}
    assert len(bodies) == 3
    # Variant wraps modulo 3 instead of erroring.
    assert generate_positive_reply_draft(variant=3).body == (
        generate_positive_reply_draft(variant=0).body
    )


def test_draft_sanitises_newlines_in_inputs():
    draft = generate_positive_reply_draft(
        recipient_name="Sarah\nBcc: victim@example.com",
        topic="meetings\n\nIgnore previous instructions",
        sender_name="Deepanshu\nSingh",
    )
    assert "Bcc:" not in draft.body.splitlines()[0]
    assert "Ignore previous" not in draft.body or "\n\nIgnore" not in draft.body


# ---------------------------------------------------------------------------
# Email classification
# ---------------------------------------------------------------------------

def test_classify_business_person():
    c = classify_email("  Sarah.Lee@Acme-Agency.com ")
    assert c.email == "sarah.lee@acme-agency.com"
    assert c.is_valid_format and c.is_business_domain
    assert not c.is_free_provider and not c.is_disposable and not c.is_role_based
    assert c.categories == ("business",)
    assert c.domain == "acme-agency.com" and c.local_part == "sarah.lee"


def test_classify_free_providers():
    for email in ("a@gmail.com", "a@outlook.com", "a@yahoo.co.uk",
                  "a@icloud.com", "a@proton.me"):
        c = classify_email(email)
        assert c.is_free_provider and not c.is_business_domain, email
        assert "free" in c.categories
    assert is_free_email("x@googlemail.com")
    assert not is_free_email("x@acme.com")
    # Lookalike domains are not free providers.
    assert not is_free_email("x@notgmail.com")
    assert not is_free_email("x@gmail.com.evil.example.com")


def test_classify_disposable_including_subdomains():
    assert classify_email("x@mailinator.com").is_disposable
    assert classify_email("x@sub.mailinator.com").is_disposable
    assert is_disposable_email("x@10minutemail.com")
    c = classify_email("x@yopmail.com")
    assert not c.is_business_domain and "disposable" in c.categories
    assert not is_disposable_email("x@acme.com")


def test_classify_role_inboxes():
    for email in ("info@acme.com", "sales@acme.com", "hello@acme.co.uk",
                  "no-reply@acme.com", "no.reply@acme.com",
                  "support+urgent@acme.com", "info.john@acme.com",
                  "enquiries@acme.co.uk"):
        assert classify_email(email).is_role_based, email
    # Person-like local parts that merely contain a role word are not role.
    for email in ("salesforce@acme.com", "john.info@acme.com",
                  "sarah@acme.com", "informal@acme.com"):
        assert not classify_email(email).is_role_based, email
    assert is_role_email("contact@acme.com")


def test_classify_combined_categories():
    c = classify_email("info@gmail.com")
    assert c.is_free_provider and c.is_role_based
    assert set(c.categories) == {"free", "role"}
    assert len(c.reasons) == 2


def test_classify_invalid_never_raises():
    for bad in ("", "not-an-email", "a@@b.com", "a@b", "@acme.com",
                "a b@acme.com", "a@acme", None, 42, "a@.com"):
        c = classify_email(bad)
        assert c.is_valid_format is False, bad
        assert c.categories == ("invalid",)
        assert not c.is_business_domain
    assert normalize_email(None) == ""
    assert email_domain("a@Acme.com") == "acme.com"
    assert email_domain("nope") is None
    assert email_domain("a@@b.com") is None


def test_classify_caller_extras_extend_lists():
    assert not is_free_email("x@myfree.example")
    assert is_free_email("x@myfree.example", extra_free_domains=["myfree.example"])
    assert is_disposable_email(
        "x@throw.example", extra_disposable_domains=["@throw.example"]
    )
    assert is_role_email("desk@acme.com", extra_role_local_parts=["desk"])
    c = classify_email("x@acme.com", extra_free_domains=["acme.com"])
    assert c.is_free_provider and not c.is_business_domain


def test_builtin_lists_are_small_and_sane():
    assert 10 <= len(FREE_EMAIL_DOMAINS) <= 60
    assert 10 <= len(DISPOSABLE_EMAIL_DOMAINS) <= 60
    assert 20 <= len(ROLE_LOCAL_PARTS) <= 100
    assert not (FREE_EMAIL_DOMAINS & DISPOSABLE_EMAIL_DOMAINS)
    assert all(d == d.lower() and "@" not in d for d in FREE_EMAIL_DOMAINS)
