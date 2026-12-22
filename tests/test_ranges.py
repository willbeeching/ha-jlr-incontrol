"""Which unit a streamed range is in, told only by a report both sides have."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from itertools import permutations, product

import pytest

from custom_components.jlr_incontrol.ranges import KEEP, KM_PER_MILE, RangeLog

START = datetime(2026, 11, 7, 9, tzinfo=UTC)
# ("read" from REST or "sent" by the stream, minutes on, the figure)
Event = tuple[str, float, float]


def at(minutes: float) -> datetime:
    return START + timedelta(minutes=minutes)


def log_of(*events: Event) -> RangeLog:
    log = RangeLog()
    for kind, minutes, figure in events:
        (log.read if kind == "read" else log.streamed)(at(minutes), figure)
    return log


def shown(log: RangeLog) -> float | None:
    now = log.shown()
    return None if now is None else now[0]


class TestTheUnit:
    def test_until_a_report_is_had_from_both_rest_is_shown(self) -> None:
        log = log_of(("read", 0, 610), ("sent", 10, 379))
        assert log.in_miles is None
        assert log.unsettled
        assert log.shown() == (610, at(0))

    @pytest.mark.parametrize(("sent", "in_miles"), [(379, True), (609, False)])
    def test_the_same_report_from_both_says_which(
        self, sent: float, in_miles: bool
    ) -> None:
        log = log_of(("read", 0, 700), ("sent", 10, sent), ("read", 10, 610))
        assert log.in_miles is in_miles
        assert not log.unsettled

    @pytest.mark.parametrize(("seconds", "settled"), [(1, True), (5, True), (6, False)])
    def test_the_same_report_is_one_stamped_alike(
        self, seconds: int, settled: bool
    ) -> None:
        # Seen a second apart once, in ten days of two cars.
        for kinds in (("sent", "read"), ("read", "sent")):
            figures = {"sent": 379.0, "read": 610.0}
            log = log_of(
                (kinds[0], 0, figures[kinds[0]]),
                (kinds[1], seconds / 60, figures[kinds[1]]),
            )
            assert (log.in_miles is True) is settled

    @pytest.mark.parametrize("in_miles", [True, False])
    def test_two_reports_close_together_are_not_mixed_up(self, in_miles: bool) -> None:
        # Three seconds apart, each had from both sides. The first streamed
        # figure was matched with the second REST one, and 4 km shown as 6.4.
        distances = [2, 4, 6.4, 7, 10, 16, 60, 100, 161, 259]
        for first, second in product(distances, repeat=2):
            events: list[Event] = []
            for minutes, km in ((0, first), (3 / 60, second)):
                sent = km / KM_PER_MILE if in_miles else km
                events += [("sent", minutes, sent), ("read", minutes, km)]
            for order in permutations(events):
                log = log_of(*order)
                assert log.in_miles in (None, in_miles), order
                assert shown(log) == pytest.approx(second, abs=0.1), order

    def test_an_exact_match_overrules_a_near_one_had_before_it(self) -> None:
        # 100 streamed a second before REST's 161, which is 100 miles. Then the
        # rest of the two reports arrive.
        second = 1 / 60
        log = log_of(("sent", 0, 100), ("read", second, 161))
        assert log.in_miles is True
        log.streamed(at(second), 161)
        assert log.in_miles is False
        # Or arrive too short to tell, and it is not known after all.
        log = log_of(("sent", 0, 100), ("read", second, 161), ("read", 0, 130))
        assert log.in_miles is None

    def test_as_near_before_as_after_and_disagreeing_says_nothing(self) -> None:
        second = 1 / 60
        log = log_of(("sent", 0, 100), ("sent", 2 * second, 161))
        log.read(at(second), 161)
        assert log.in_miles is None

    @pytest.mark.parametrize(
        ("events", "waiting"),
        [
            ((), False),
            ((("sent", 10, 379),), True),
            # Known, and shown.
            ((("sent", 0, 379), ("read", 0, 610), ("sent", 10, 370)), False),
            # Known, but this one could be REST's own figure in km.
            ((("sent", 0, 379), ("read", 0, 610), ("sent", 10, 610)), True),
            # Known, and REST has caught up.
            ((("sent", 0, 379), ("read", 0, 610), ("read", 10, 600)), False),
        ],
    )
    def test_a_figure_not_shown_waits_on_rest(
        self, events: tuple[Event, ...], waiting: bool
    ) -> None:
        assert log_of(*events).waiting is waiting

    def test_a_distance_too_short_to_tell_says_nothing(self) -> None:
        assert log_of(("sent", 0, 4), ("read", 0, 5)).in_miles is None

    def test_a_figure_that_is_neither_says_nothing(self) -> None:
        assert log_of(("sent", 0, 379), ("read", 0, 480)).in_miles is None

    def test_the_newest_report_to_say_is_the_one_believed(self) -> None:
        log = log_of(("sent", 0, 379), ("read", 0, 610))
        log.streamed(at(60), 590)
        log.read(at(60), 590)
        assert log.in_miles is False
        # And an older one that turns up after it changes nothing.
        log.streamed(at(30), 373)
        log.read(at(30), 600)
        assert log.in_miles is False


class TestWhatIsShown:
    """Each of these was shown wrong by a rule that worked the unit out."""

    IN_MILES: tuple[Event, ...] = (("sent", 0, 373), ("read", 0, 600))
    IN_KM: tuple[Event, ...] = (("sent", 0, 600), ("read", 0, 600))

    @pytest.mark.parametrize("figure", [400, 350, 214, 720])
    def test_known_to_send_km_a_figure_is_taken_as_it_is(self, figure: int) -> None:
        # 400 was once shown as 643.7, and 350 as 563.3.
        log = log_of(*self.IN_KM, ("sent", 30, figure))
        assert log.shown() == (figure, at(30))

    @pytest.mark.parametrize(
        ("figure", "km"), [(214, 344.4), (355, 571.3), (300, 482.8), (450, 724.2)]
    )
    def test_known_to_send_miles_a_figure_is_converted(
        self, figure: int, km: float
    ) -> None:
        # 344.4 was once shown as 214, and 571.3 as 355.
        log = log_of(*self.IN_MILES, ("sent", 30, figure))
        assert log.shown() == (km, at(30))

    def test_a_long_drive_then_a_full_tank_is_not_a_unit(self) -> None:
        log = log_of(*self.IN_KM, ("sent", 200, 374), ("read", 260, 600))
        assert log.in_miles is False
        log.streamed(at(300), 400)
        assert shown(log) == 400
        assert log_of(("read", 0, 600), ("sent", 9, 374), ("read", 20, 602)).unsettled

    def test_a_long_drive_to_the_same_number_is_not_a_unit(self) -> None:
        # 373 miles is 600 km, and after 230 km REST gives 373.
        log = log_of(*self.IN_MILES, ("read", 180, 373), ("sent", 200, 214))
        assert log.in_miles is True
        assert shown(log) == 344.4

    def test_a_tank_filled_to_the_last_figure_in_miles_waits(self) -> None:
        # Down to 367 km and filled up to 590, which is 367 miles. The stream
        # could be sending either, and the next REST read says.
        log = log_of(*self.IN_MILES, ("read", 180, 367), ("sent", 200, 367))
        assert log.shown() == (367, at(180))
        log.read(at(200), 590)
        assert log.shown() == (590, at(200))
        assert log.in_miles is True

    def test_settled_late_the_figure_already_sent_is_put_right(self) -> None:
        # REST's read is a second too old to replace it.
        log = log_of(("read", 0, 100), ("sent", 60 + 1 / 60, 373), ("read", 60, 600))
        assert log.shown() == (600.3, at(60 + 1 / 60))

    def test_a_newer_read_stands_over_an_older_streamed_figure(self) -> None:
        log = log_of(*self.IN_MILES, ("sent", 30, 355), ("read", 40, 560))
        assert log.shown() == (560, at(40))
        log.streamed(at(35), 350)
        assert log.shown() == (560, at(40))

    def test_with_nothing_read_nothing_is_shown(self) -> None:
        assert RangeLog().shown() is None
        assert log_of(("sent", 0, 379)).shown() is None


def drive(rng: random.Random, in_miles: bool, steps: int) -> list[tuple[Event, float]]:
    """A car's days: each report given to the stream, to REST or to both.

    With each event, how far the car could really go.
    """
    km, now, events = rng.uniform(150, 800), 0.0, []
    for _ in range(steps):
        step = rng.choice([1 / 60, 3 / 60, 0.5, 2, 10, 60, 300])
        now += step
        # Nothing much happens to a car in three seconds.
        what = "park" if step < 0.1 else rng.choice(["park", "drive", "long", "fill"])
        if what == "fill":
            km = rng.uniform(km, 850)
        elif what != "park":
            km = max(40.0, km - rng.uniform(5, 60 if what == "drive" else 300))
        sent = float(round(km / KM_PER_MILE if in_miles else km))
        where = rng.choice(["both", "sent", "read"])
        if where != "read":
            events.append((("sent", now, sent), km))
        if where != "sent":
            events.append((("read", now, float(round(km))), km))
    return events


@pytest.mark.parametrize("in_miles", [True, False])
def test_the_order_things_arrive_in_makes_no_difference(in_miles: bool) -> None:
    """Every order of every sequence ends knowing and showing the same."""
    for seed in range(150):
        events = [e for e, _ in drive(random.Random(seed), in_miles, 4)][:5]
        chronological = log_of(*events)
        for order in permutations(events):
            log = log_of(*order)
            assert log.in_miles is chronological.in_miles, order
            assert log.shown() == chronological.shown(), order


@pytest.mark.parametrize("in_miles", [True, False])
def test_no_figure_is_ever_shown_in_the_wrong_unit(in_miles: bool) -> None:
    """However the car is driven and filled, and whatever arrives late."""
    settled = 0
    for seed in range(200):
        rng = random.Random(seed)
        log, true, late = RangeLog(), {}, []
        for event, km in drive(rng, in_miles, 60):
            true[at(event[1])] = km
            late.append(event)
            if rng.random() < 0.3:
                continue
            rng.shuffle(late)
            for kind, minutes, figure in late:
                (log.read if kind == "read" else log.streamed)(at(minutes), figure)
                assert log.in_miles in (None, in_miles)
                if (now := log.shown()) is not None:
                    # What the car had, at the time it is shown for.
                    assert now[0] == pytest.approx(true[now[1]], abs=1.4)
            late.clear()
        settled += log.in_miles is in_miles
    assert settled == 200


def test_any_figures_at_all_end_the_same_in_any_order() -> None:
    """Not only what a car could send: close together, short, and unrelated."""
    rng = random.Random(1)
    for _ in range(400):
        events: list[Event] = [
            (
                rng.choice(["sent", "read"]),
                rng.randrange(8) / 60,
                rng.choice([4, 6.4, 10, 100, 161, 259, 373, 600]),
            )
            for _ in range(5)
        ]
        # One figure to a report from each side.
        events = list(
            {(kind, when): (kind, when, x) for kind, when, x in events}.values()
        )
        ends = {
            (log.in_miles, log.shown(), log.waiting)
            for log in (log_of(*order) for order in permutations(events))
        }
        assert len(ends) == 1, events


def test_only_so_many_figures_are_held() -> None:
    log = log_of(("sent", 0, 379), ("read", 0, 610))
    for minutes in range(1, 100):
        log.streamed(at(minutes), 379)
        log.read(at(minutes + 0.5), 610)
    assert len(log._sent) == len(log._read) == KEEP
    assert log.in_miles is True
