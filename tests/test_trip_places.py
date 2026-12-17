"""Tests for the pure place resolver and trip chains (synthetic coordinates and texts only)."""
from __future__ import annotations

from datetime import datetime

import pytest

from custom_components.pv_excess_control.trip_places import (
    HOME,
    KIND_ALL_DAY,
    KIND_NO_PLACE,
    KIND_ONLINE,
    KIND_TRIP,
    KIND_UNLOCATED,
    Located,
    PlaceBook,
    RawEvent,
    Zone,
    address_hash,
    assign_lanes,
    haversine_km,
    lane_legs,
    leg_hash,
    normalise,
    parse_alias_table,
    resolve,
)

HOME_LL = (10.0, 10.0)
T0 = datetime(2026, 1, 6, 9, 0)
T1 = datetime(2026, 1, 6, 10, 0)


def _ev(location="", description="", start=T0, end=T1) -> RawEvent:
    return RawEvent(start, end, location, description)


def _book(**over) -> PlaceBook:
    base = dict(home=HOME_LL)
    base.update(over)
    return PlaceBook(**base)


class TestGeometry:
    def test_haversine_zero_and_known(self):
        assert haversine_km(HOME_LL, HOME_LL) == 0.0
        assert haversine_km((0.0, 0.0), (0.0, 1.0)) == pytest.approx(111.19, abs=0.1)

    def test_normalise(self):
        assert normalise("  Place   A,  Street 1 ; ") == "place a, street 1"
        assert len(normalise("x" * 500)) == 200

    def test_hashes_are_short_and_stable(self):
        assert address_hash("Place A, Street 1") == address_hash("  place a,  street 1 ")
        assert address_hash("Place A") != address_hash("Place B")
        assert len(address_hash("Place A")) == 10
        assert leg_hash("1.0000,2.0000", "3.0000,4.0000") == leg_hash("3.0000,4.0000", "1.0000,2.0000")
        assert len(leg_hash("a", "b")) == 8


class TestKinds:
    def test_all_day(self):
        assert resolve(RawEvent(None, None, "10.2000, 10.2000"), _book()).kind == KIND_ALL_DAY

    def test_no_place(self):
        assert resolve(_ev(), _book()).kind == KIND_NO_PLACE

    @pytest.mark.parametrize("loc", ["https://meet.example/abc", "zoom.us/j/1", "Teams.Microsoft.com/x"])
    def test_online(self, loc):
        assert resolve(_ev(loc), _book()).kind == KIND_ONLINE

    def test_unlocated(self):
        assert resolve(_ev("Place Z, Street 9"), _book()).kind == KIND_UNLOCATED

    def test_home_words(self):
        assert resolve(_ev("Home"), _book()) == Located(KIND_TRIP, T0, T1, HOME)


class TestSources:
    def test_coordinates_in_location(self):
        got = resolve(_ev("Place A 10.2000, 10.3000"), _book())
        assert got.kind == KIND_TRIP and got.token == "10.2000,10.3000" and not got.approx

    def test_coordinates_in_description(self):
        got = resolve(_ev("Place A", "pin 10.20001, 10.30001"), _book())
        assert got.token == "10.2000,10.3000"

    def test_out_of_range_coordinates_ignored(self):
        assert resolve(_ev("95.0000, 10.0000"), _book()).kind == KIND_UNLOCATED

    def test_alias_table(self):
        book = _book(aliases=parse_alias_table("Place A=10.4000,10.5000; place b = 11.0,11.0"))
        assert resolve(_ev("Meeting at PLACE A today"), book).token == "10.4000,10.5000"

    def test_zone_name_whole_text_or_prefix(self):
        zones = (Zone("place z", 10.6, 10.7, 0.5), Zone("home", 10.0, 10.0, 0.1, is_home=True))
        assert resolve(_ev("Place Z"), _book(zones=zones)).token == "10.6000,10.7000"
        assert resolve(_ev("Place Z, Street 1"), _book(zones=zones)).token == "10.6000,10.7000"
        assert resolve(_ev("Place Z Annex"), _book(zones=zones)).kind == KIND_UNLOCATED

    def test_place_memory_exact_and_approximate(self):
        key = address_hash("place m, street 3")
        exact = resolve(_ev("Place M, Street 3"), _book(memory=f"{key}=10.8000,10.9000"))
        assert exact.token == "10.8000,10.9000" and not exact.approx
        approx = resolve(_ev("Place M, Street 3"), _book(memory=f"{key}=10.8000,10.9000a"))
        assert approx.approx

    def test_failed_lookup_mark_is_unlocated(self):
        key = address_hash("place m, street 3")
        assert resolve(_ev("Place M, Street 3"), _book(memory=f"{key}=z")).kind == KIND_UNLOCATED

    def test_memory_point_snaps_to_zone_centre(self):
        key = address_hash("place m")
        zones = (Zone("place q", 10.80, 10.90, 1.0),)
        got = resolve(_ev("Place M"), _book(zones=zones, memory=f"{key}=10.8010,10.9010"))
        assert got.token == "10.8000,10.9000"

    def test_near_home_is_home(self):
        assert resolve(_ev("10.0010, 10.0010"), _book()).token == HOME


class TestAliasTable:
    def test_parse(self):
        assert parse_alias_table("A=1.5,2.5;B=3,4") == (("a", "1.5,2.5"), ("b", "3,4"))

    def test_bad_items_dropped(self):
        assert parse_alias_table("=1,2;novalue;x=1=2;y=3,4") == (("y", "3,4"),)
        assert parse_alias_table("") == ()


class TestLanes:
    def _trip(self, start_h, end_h, token="10.2000,10.2000") -> Located:
        return Located(KIND_TRIP, datetime(2026, 1, 6, start_h), datetime(2026, 1, 6, end_h), token)

    def test_sequential_events_share_a_lane(self):
        lanes = assign_lanes([self._trip(11, 12), self._trip(9, 10)])
        assert len(lanes) == 1 and [e.start.hour for e in lanes[0].events] == [9, 11]

    def test_overlapping_events_make_two_lanes(self):
        assert len(assign_lanes([self._trip(9, 11), self._trip(10, 12)])) == 2

    def test_touching_events_chain(self):
        assert len(assign_lanes([self._trip(9, 10), self._trip(10, 11)])) == 1

    def test_lane_legs_skip_equal_places(self):
        lane = assign_lanes([self._trip(9, 10, "a"), self._trip(11, 12, "a"), self._trip(13, 14, "b")])[0]
        assert lane_legs(lane) == [(HOME, "a"), ("a", "b"), ("b", HOME)]

    def test_event_at_home_has_no_legs(self):
        lane = assign_lanes([self._trip(9, 10, HOME)])[0]
        assert lane_legs(lane) == []


class TestHomeRadius:
    def test_a_point_under_250_m_is_home_and_one_over_is_not(self):
        assert resolve(_ev("10.0018, 10.0000"), _book()).token == HOME  # about 200 m
        assert resolve(_ev("10.0027, 10.0000"), _book()).token == "10.0027,10.0000"  # about 300 m

    def test_the_radius_is_250_m_and_the_edge_is_outside(self, monkeypatch):
        from custom_components.pv_excess_control import trip_places

        assert trip_places.HOME_RADIUS_KM == 0.25
        monkeypatch.setattr(trip_places, "haversine_km", lambda a, b: trip_places.HOME_RADIUS_KM)
        assert resolve(_ev("10.2000, 10.3000"), _book()).token == "10.2000,10.3000"
        monkeypatch.setattr(trip_places, "haversine_km", lambda a, b: trip_places.HOME_RADIUS_KM - 0.001)
        assert resolve(_ev("10.2000, 10.3000"), _book()).token == HOME

    def test_no_home_means_no_home_snap(self):
        assert resolve(_ev("10.0000, 10.0000"), _book(home=None)).token == "10.0000,10.0000"


class TestCoordinateText:
    def test_negative_coordinates_in_the_location(self):
        assert resolve(_ev("Place A -33.8000, -70.5000"), _book()).token == "-33.8000,-70.5000"
        assert resolve(_ev("Place A 33.8000,-70.5000"), _book()).token == "33.8000,-70.5000"
        assert resolve(_ev("Place A -33.8000 , 70.5000"), _book()).token == "-33.8000,70.5000"

    def test_negative_coordinates_in_the_description(self):
        got = resolve(_ev("Place A", "pin -33.80001, -70.50001"), _book())
        assert got.token == "-33.8000,-70.5000"

    def test_digits_before_a_description_coordinate_are_not_part_of_it(self):
        assert resolve(_ev("Place Z", "ref 100.12345, 20.12345"), _book()).kind == KIND_UNLOCATED
        assert resolve(_ev("Place Z", "ref 1.5.12345, 20.12345"), _book()).kind == KIND_UNLOCATED

    def test_a_short_decimal_in_the_description_is_not_a_place(self):
        assert resolve(_ev("Place Z", "ref 10.2, 10.3"), _book()).kind == KIND_UNLOCATED
        assert resolve(_ev("", "ref 10.2, 10.3"), _book()).kind == KIND_NO_PLACE

    def test_a_description_alone_is_a_place(self):
        got = resolve(_ev("", "pin 10.20001, 10.30001"), _book())
        assert got == Located(KIND_TRIP, T0, T1, "10.2000,10.3000")

    def test_location_coordinates_win_over_the_description(self):
        got = resolve(_ev("Place A 10.4000, 10.5000", "pin 10.20001, 10.30001"), _book())
        assert got.token == "10.4000,10.5000"


class TestSourceOrder:
    def test_alias_wins_over_zone(self):
        book = _book(aliases=parse_alias_table("place a=10.4000,10.5000"), zones=(Zone("place a", 10.6, 10.7),))
        assert resolve(_ev("place a"), book).token == "10.4000,10.5000"

    def test_zone_is_used_when_no_alias_matches(self):
        book = _book(aliases=parse_alias_table("other=10.4000,10.5000"), zones=(Zone("place a", 10.6, 10.7),))
        assert resolve(_ev("place a"), book).token == "10.6000,10.7000"

    def test_alias_wins_over_the_memory(self):
        key = address_hash("place a")
        book = _book(aliases=parse_alias_table("place a=10.4000,10.5000"), memory=f"{key}=10.8000,10.9000")
        assert resolve(_ev("Place A"), book).token == "10.4000,10.5000"

    def test_an_empty_alias_key_matches_nothing(self):
        assert resolve(_ev("Place Z"), _book(aliases=(("", "10.4000,10.5000"),))).kind == KIND_UNLOCATED

    def test_an_alias_with_bad_coordinates_is_skipped_for_the_next(self):
        book = _book(aliases=(("place", "95.0,10.0"), ("place z", "10.4000,10.5000")))
        assert resolve(_ev("Place Z"), book).token == "10.4000,10.5000"


class TestZones:
    def test_a_two_letter_zone_name_is_not_matched(self):
        assert resolve(_ev("ab"), _book(zones=(Zone("ab", 10.6, 10.7),))).kind == KIND_UNLOCATED
        assert resolve(_ev("abc"), _book(zones=(Zone("abc", 10.6, 10.7),))).token == "10.6000,10.7000"

    def test_the_home_zone_matches_its_whole_name_only(self):
        zones = (Zone("home base", 10.6, 10.7, 0.1, is_home=True),)
        assert resolve(_ev("home base"), _book(zones=zones)).token == "10.6000,10.7000"
        assert resolve(_ev("home base, street 1"), _book(zones=zones)).kind == KIND_UNLOCATED

    def test_a_zone_with_invalid_coordinates_is_skipped(self):
        zones = (Zone("place z", 95.0, 10.0), Zone("place z", 10.6, 10.7))
        assert resolve(_ev("place z"), _book(zones=zones)).token == "10.6000,10.7000"


class TestPlaceMemory:
    def test_only_the_entry_with_the_events_hash_is_used(self):
        key, other = address_hash("place m"), address_hash("place n")
        assert resolve(_ev("Place M"), _book(memory=f"{other}=10.8000,10.9000")).kind == KIND_UNLOCATED
        memory = f"{other}=10.1000,10.1000;{key}=10.8000,10.9000a"
        got = resolve(_ev("Place M"), _book(memory=memory))
        assert got.token == "10.8000,10.9000" and got.approx

    def test_a_failed_lookup_hides_nothing_for_other_places(self):
        key, other = address_hash("place m"), address_hash("place n")
        got = resolve(_ev("Place N"), _book(memory=f"{key}=z;{other}=10.8000,10.9000"))
        assert got.token == "10.8000,10.9000"

    def test_an_entry_with_trailing_garbage_is_not_read(self):
        key = address_hash("place m")
        assert resolve(_ev("Place M"), _book(memory=f"{key}=10.8000,10.9000x")).kind == KIND_UNLOCATED
        assert resolve(_ev("Place M"), _book(memory=f"{key}=10.8000,10.9000a;")).approx

    def test_a_negative_remembered_position(self):
        key = address_hash("place m")
        assert resolve(_ev("Place M"), _book(memory=f"{key}=-10.8000,-10.9000")).token == "-10.8000,-10.9000"

    def test_home_words_never_use_the_memory(self):
        for word in ("home", "casa"):
            key = address_hash(word)
            got = resolve(_ev(word), _book(memory=f"{key}=10.8000,10.9000"))
            assert got.token == HOME and not got.approx

    @pytest.mark.parametrize("word", ["casa", " CASA ", "Home"])
    def test_home_words(self, word):
        assert resolve(_ev(word), _book()) == Located(KIND_TRIP, T0, T1, HOME)

    def test_home_words_without_a_home_still_mean_home(self):
        assert resolve(_ev("casa"), _book(home=None)).token == HOME


class TestZoneSnap:
    def _memory_book(self, zones, point="10.8010,10.9010"):
        return _book(zones=zones, memory=f"{address_hash('place m')}={point}")

    def test_a_remembered_point_inside_a_zone_snaps_to_its_centre(self):
        got = resolve(_ev("Place M"), self._memory_book((Zone("place q", 10.80, 10.90, 1.0),)))
        assert got.token == "10.8000,10.9000"

    def test_the_first_zone_that_contains_it_wins(self):
        zones = (Zone("place q", 10.80, 10.90, 1.0), Zone("place r", 10.8005, 10.9005, 1.0))
        assert resolve(_ev("Place M"), self._memory_book(zones)).token == "10.8000,10.9000"

    def test_coordinates_in_the_text_are_never_snapped(self):
        zones = (Zone("place q", 10.80, 10.90, 1.0),)
        assert resolve(_ev("10.8010, 10.9010"), _book(zones=zones)).token == "10.8010,10.9010"

    def test_the_home_zone_never_snaps(self):
        zones = (Zone("place q", 10.80, 10.90, 1.0, is_home=True),)
        assert resolve(_ev("Place M"), self._memory_book(zones)).token == "10.8010,10.9010"

    def test_a_zone_without_a_radius_never_snaps(self):
        book = self._memory_book((Zone("place q", 10.80, 10.90, 0.0),))
        assert resolve(_ev("Place M"), book).token == "10.8010,10.9010"

    def test_the_zone_edge_is_outside(self, monkeypatch):
        from custom_components.pv_excess_control import trip_places

        monkeypatch.setattr(trip_places, "haversine_km", lambda a, b: 1.0)
        got = resolve(_ev("Place M"), self._memory_book((Zone("place q", 10.80, 10.90, 1.0),)))
        assert got.token == "10.8010,10.9010"
        monkeypatch.setattr(trip_places, "haversine_km", lambda a, b: 0.99 if b == (10.8010, 10.9010) else 1.0)
        got = resolve(_ev("Place M"), self._memory_book((Zone("place q", 10.80, 10.90, 1.0),)))
        assert got.token == "10.8000,10.9000"


class TestAllDayAndNoPlace:
    @pytest.mark.parametrize("start, end", [(None, T1), (T0, None), (None, None)])
    def test_an_event_missing_either_time_is_all_day(self, start, end):
        assert resolve(RawEvent(start, end, "10.2000, 10.2000"), _book()) == Located(KIND_ALL_DAY)

    def test_none_location_text_is_no_place(self):
        assert resolve(RawEvent(T0, T1, None, None), _book()).kind == KIND_NO_PLACE
