"""Unit tests for the iCalendar construction helpers.

Scope matches test_helpers.py: only the side-effect-free builders are
exercised here. The SMTP send path and Proton's own rendering of the
resulting message need live verification against a real Bridge.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

import proton_bridge_mcp as pbm


def _props(ics: str) -> dict:
    """Unfold continuation lines, then split into property -> value."""
    unfolded = ics.replace("\r\n ", "")
    out = {}
    for line in unfolded.split("\r\n"):
        if ":" in line:
            name, _, value = line.partition(":")
            out.setdefault(name.split(";")[0], []).append(value)
    return out


def _ics(**kw):
    base = dict(
        organizer="me@example.com", summary="Standup", start="2026-10-01T09:00:00+00:00",
        end=None, all_day=False, duration_minutes=None, location=None,
        description=None, uid="fixed-uid@test", sequence=0, method="REQUEST",
        reminder_minutes=None,
    )
    base.update(kw)
    return pbm._build_ics(**base)


class TestIcsEscape:
    def test_escapes_the_four_special_characters(self):
        assert pbm._ics_escape("a;b,c\\d\ne") == r"a\;b\,c\\d\n" + "e"

    def test_crlf_collapses_to_single_escaped_newline(self):
        assert pbm._ics_escape("a\r\nb") == "a\\nb"

    def test_plain_text_is_untouched(self):
        assert pbm._ics_escape("Weekly sync") == "Weekly sync"


class TestIcsFold:
    def test_short_line_is_not_folded(self):
        assert "\r\n" not in pbm._ics_fold("SUMMARY:hi")

    def test_long_line_folds_to_75_octet_chunks(self):
        folded = pbm._ics_fold("DESCRIPTION:" + "x" * 300)
        for part in folded.split("\r\n"):
            assert len(part.encode("utf-8")) <= 75

    def test_continuation_lines_start_with_a_space(self):
        parts = pbm._ics_fold("DESCRIPTION:" + "x" * 300).split("\r\n")
        assert all(p.startswith(" ") for p in parts[1:])

    def test_unfolding_restores_the_original(self):
        original = "DESCRIPTION:" + "y" * 400
        assert pbm._ics_fold(original).replace("\r\n ", "") == original

    def test_multibyte_characters_are_never_split(self):
        original = "SUMMARY:" + "é" * 120
        folded = pbm._ics_fold(original)
        for part in folded.split("\r\n"):
            part.encode("utf-8").decode("utf-8")  # raises if a char was severed
        assert folded.replace("\r\n ", "") == original


class TestBuildIcs:
    def test_every_line_terminates_with_crlf(self):
        assert _ics().endswith("END:VCALENDAR\r\n")

    def test_carries_uid_sequence_and_method(self):
        p = _props(_ics(sequence=3))
        assert p["UID"] == ["fixed-uid@test"]
        assert p["SEQUENCE"] == ["3"]
        assert p["METHOD"] == ["REQUEST"]

    def test_naive_start_is_interpreted_as_local_time(self):
        p = _props(_ics(start="2026-10-01T09:00:00"))
        expected = datetime(2026, 10, 1, 9, 0).astimezone(timezone.utc)
        assert p["DTSTART"] == [expected.strftime("%Y%m%dT%H%M%SZ")]

    def test_times_are_emitted_as_utc(self):
        p = _props(_ics(start="2026-10-01T09:00:00+02:00"))
        assert p["DTSTART"] == ["20261001T070000Z"]

    def test_end_defaults_to_one_hour_after_start(self):
        p = _props(_ics())
        assert p["DTEND"] == ["20261001T100000Z"]

    def test_duration_minutes_sets_the_end(self):
        p = _props(_ics(duration_minutes=30))
        assert p["DTEND"] == ["20261001T093000Z"]

    def test_explicit_end_wins_over_duration(self):
        p = _props(_ics(end="2026-10-01T12:00:00+00:00", duration_minutes=30))
        assert p["DTEND"] == ["20261001T120000Z"]

    def test_end_before_start_is_rejected(self):
        with pytest.raises(ValueError, match="after its start"):
            _ics(end="2026-10-01T08:00:00+00:00")

    def test_unparseable_start_is_rejected(self):
        with pytest.raises(ValueError, match="ISO-8601"):
            _ics(start="next tuesday")

    def test_all_day_uses_date_values_with_exclusive_end(self):
        ics = _ics(all_day=True, start="2026-10-01")
        assert "DTSTART;VALUE=DATE:20261001" in ics
        assert "DTEND;VALUE=DATE:20261002" in ics

    def test_all_day_end_not_after_start_is_pushed_to_next_day(self):
        ics = _ics(all_day=True, start="2026-10-01", end="2026-10-01")
        assert "DTEND;VALUE=DATE:20261002" in ics

    def test_organizer_and_attendee_are_the_same_address(self):
        p = _props(_ics())
        assert p["ORGANIZER"] == ["mailto:me@example.com"]
        assert p["ATTENDEE"] == ["mailto:me@example.com"]

    def test_request_asks_for_rsvp(self):
        ics = _ics(method="REQUEST").replace("\r\n ", "")
        assert "PARTSTAT=NEEDS-ACTION" in ics and "RSVP=TRUE" in ics

    def test_publish_does_not_ask_for_rsvp(self):
        ics = _ics(method="PUBLISH").replace("\r\n ", "")
        assert "PARTSTAT=ACCEPTED" in ics and "RSVP=FALSE" in ics

    def test_cancel_marks_the_event_cancelled(self):
        p = _props(_ics(method="CANCEL"))
        assert p["METHOD"] == ["CANCEL"]
        assert p["STATUS"] == ["CANCELLED"]

    def test_cancel_omits_the_alarm(self):
        assert "BEGIN:VALARM" not in _ics(method="CANCEL", reminder_minutes=10)

    def test_reminder_emits_a_relative_alarm(self):
        ics = _ics(reminder_minutes=15)
        assert "BEGIN:VALARM" in ics and "TRIGGER:-PT15M" in ics

    def test_special_characters_in_summary_are_escaped(self):
        p = _props(_ics(summary="Lunch; with Bob, maybe"))
        assert p["SUMMARY"] == [r"Lunch\; with Bob\, maybe"]

    def test_dtstamp_is_present_and_utc(self):
        p = _props(_ics())
        assert re.fullmatch(r"\d{8}T\d{6}Z", p["DTSTAMP"][0])

    def test_long_description_is_folded_and_recoverable(self):
        text = "z" * 500
        ics = _ics(description=text)
        assert _props(ics)["DESCRIPTION"] == [text]


class TestBuildCalendarEmail:
    def _msg(self, method="REQUEST"):
        return pbm._build_calendar_email(
            sender="me@example.com", subject="Invitation: Standup",
            body_text="body", ics=_ics(method=method), method=method,
        )

    def test_is_addressed_only_to_the_sender(self):
        msg = self._msg()
        assert msg["To"] == "me@example.com" == msg["From"]

    def test_carries_a_text_calendar_part_with_the_method(self):
        parts = [p for p in self._msg().walk() if p.get_content_type() == "text/calendar"]
        assert parts, "no text/calendar part"
        assert all(p.get_param("method") == "REQUEST" for p in parts)

    def test_includes_both_an_alternative_and_an_attachment(self):
        parts = [p for p in self._msg().walk() if p.get_content_type() == "text/calendar"]
        dispositions = {p.get_content_disposition() for p in parts}
        assert "attachment" in dispositions and None in dispositions

    def test_cancel_method_propagates_to_the_mime_part(self):
        parts = [p for p in self._msg("CANCEL").walk() if p.get_content_type() == "text/calendar"]
        assert all(p.get_param("method") == "CANCEL" for p in parts)

    def test_has_a_message_id(self):
        assert self._msg()["Message-ID"]


class TestSendCalendarInviteInput:
    def _kw(self, **kw):
        base = dict(summary="Standup", start="2026-10-01T09:00:00Z", acknowledged=True)
        base.update(kw)
        return base

    def test_minimal_input_validates(self):
        p = pbm.SendCalendarInviteInput(**self._kw())
        assert p.sequence == 0 and p.uid is None

    def test_default_method_is_publish(self):
        # PUBLISH is the only method Proton accepts from your own address.
        assert pbm.SendCalendarInviteInput(**self._kw()).method == "PUBLISH"

    def test_scheduling_methods_are_still_accepted_by_the_model(self):
        # Retained deliberately in case Proton's handling changes.
        for m in ("REQUEST", "CANCEL"):
            assert pbm.SendCalendarInviteInput(**self._kw(method=m)).method == m

    def test_acknowledged_is_required(self):
        with pytest.raises(ValidationError):
            pbm.SendCalendarInviteInput(summary="x", start="2026-10-01T09:00:00Z")

    def test_unknown_field_is_rejected(self):
        with pytest.raises(ValidationError):
            pbm.SendCalendarInviteInput(**self._kw(to=["someone@else.com"]))

    def test_invalid_method_is_rejected(self):
        with pytest.raises(ValidationError):
            pbm.SendCalendarInviteInput(**self._kw(method="REPLY"))

    def test_negative_sequence_is_rejected(self):
        with pytest.raises(ValidationError):
            pbm.SendCalendarInviteInput(**self._kw(sequence=-1))


class TestCalendarNextStep:
    def test_publish_tells_the_operator_to_click_the_button(self):
        msg = pbm._calendar_next_step("PUBLISH")
        assert "Add to Proton Calendar" in msg

    def test_publish_does_not_promise_updates(self):
        msg = pbm._calendar_next_step("PUBLISH").lower()
        assert "cannot later be updated" in msg
        assert "higher sequence" not in msg

    @pytest.mark.parametrize("method", ["REQUEST", "CANCEL"])
    def test_scheduling_methods_are_flagged_as_expected_to_fail(self, method):
        msg = pbm._calendar_next_step(method)
        assert "Invalid response" in msg and "PUBLISH" in msg
