"""Which unit a streamed range is in, told only by a report both sides have."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from itertools import permutations, product

import pytest

from custom_components.jlr_incontrol.ranges import HELD_FOR, KM_PER_MILE, RangeLog

START = datetime(2026, 11, 7, 9, tzinfo=UTC)
# ("read" from REST, "sent" by the stream as km or "labelled" by it in a unit that
# is right, minutes on, the figure)
Event = tuple[str, float, float | None]


def at(minutes: float) -> datetime:
    return START + timedelta(minutes=minutes)


def log_of(*events: Event) -> RangeLog:
    log = RangeLog()
    for kind, minutes, figure in events:
        give(log, kind, at(minutes), figure)
    return log


def give(log: RangeLog, kind: str, when: datetime, figure: float | None) -> None:
    if kind == "read":
        log.read(when, figure)
        return
    assert figure is not None
    (log.streamed if kind == "sent" else log.labelled)(when, figure)


def shown(log: RangeLog) -> float | None:
    now = log.shown()
    return None if now is None else now[0]


class TestSentInBothUnits:
    """One report with a range in km and again in miles, both labelled km."""

    @pytest.mark.parametrize(("km", "miles"), [(500, 311), (80, 50), (5, 3), (2, 1)])
    def test_the_km_is_shown_with_no_read_of_it(self, km: float, miles: float) -> None:
        for events in permutations(
            [("read", 0, 700), ("sent", 10, km), ("sent", 10, miles)]
        ):
            log = log_of(*events)
            assert log.shown() == (km, at(10))
            assert log.in_both
            assert not log.unsettled
            assert not log.waiting

    @pytest.mark.parametrize("first", [500, 311])
    def test_half_of_it_waits_for_the_other(self, first: float) -> None:
        log = log_of(("read", 0, 700), ("sent", 10, first))
        assert log.shown() == (700, at(0))
        assert log.waiting

    @pytest.mark.parametrize("unit", [[], [("sent", -60, 311)], [("sent", -60, 500)]])
    @pytest.mark.parametrize("order", [(400, 249), (249, 400)])
    def test_the_first_of_two_messages_is_never_shown_alone(
        self, unit: list[Event], order: tuple[float, float]
    ) -> None:
        # Whichever unit had been learned before, half of the cases were wrong
        # in it: 643.7 or 249 between two readings of 400.
        log = log_of(*unit, ("read", -60, 500), ("sent", 0, 400), ("sent", 0, 249))
        for minutes in (10, 20):
            held = log.shown()
            assert held is not None
            assert held[0] == 400
            log.streamed(at(minutes), order[0])
            assert log.shown() == held
            assert log.waiting
            log.streamed(at(minutes), order[1])
            assert log.shown() == (400, at(minutes))
            assert not log.waiting

    def test_one_held_back_is_shown_once_let_go(self) -> None:
        log = log_of(("sent", 0, 311), ("read", 0, 500), ("sent", 10, 249))
        assert log.is_alone(at(10))
        log.hold(at(10))
        assert log.shown() == (500, at(0))
        # A matter of seconds, not of a read: reads are not kept frequent by it.
        assert not log.waiting
        log.release(at(10))
        assert log.shown() == (400.7, at(10))

    def test_only_what_could_be_half_of_two_is_alone(self) -> None:
        log = log_of(("sent", 0, 0), ("sent", 5, 9), ("read", 5, 9), ("sent", 7, 3))
        assert [m for m in (0, 5, 7, 8) if log.is_alone(at(m))] == [7]
        log.streamed(at(7), 5)
        assert not log.is_alone(at(7))

    def test_one_that_is_left_alone_waits_for_rest(self) -> None:
        log = log_of(("sent", 0, 400), ("sent", 0, 249), ("sent", 10, 240))
        assert log.shown() == (400, at(0))
        log.read(at(10), 386)
        assert log.shown() == (386, at(10))

    @pytest.mark.parametrize("read", [[400, 249], [249], [600]])
    def test_two_that_rest_says_are_two_do_not_make_a_pair(
        self, read: list[float]
    ) -> None:
        log = log_of(("sent", 10, 400), ("sent", 10, 249))
        assert log.in_both
        for figure in read:
            log.read(at(10), figure)
        assert not log.in_both

    def test_nought_is_the_same_in_both_and_has_nothing_to_wait_for(self) -> None:
        log = log_of(("read", 0, 3), ("sent", 5, 2), ("sent", 5, 1))
        log.streamed(at(10), 0)
        log.streamed(at(10), 0)
        assert log.shown() == (0, at(10))
        assert not log.waiting

    @pytest.mark.parametrize("order", [(0, 2), (2, 0)])
    def test_nought_and_two_are_not_one_distance(
        self, order: tuple[float, float]
    ) -> None:
        log = log_of(("read", 0, 0), *(("sent", 10, x) for x in order))
        assert log.shown() == (0, at(0))
        assert not log.in_both

    @pytest.mark.parametrize(("miles", "km"), [(0, 1), (1, 2), (2, 3)])
    def test_the_shortest_distances_are_still_read(self, miles: int, km: int) -> None:
        log = log_of(("read", 0, 9), ("sent", 10, miles), ("sent", 10, km))
        assert shown(log) == km

    @pytest.mark.parametrize("figures", [(500, 490), (500, 320), (500, 311, 305)])
    def test_figures_that_are_not_one_distance_are_passed_over(
        self, figures: tuple[float, ...]
    ) -> None:
        log = log_of(("read", 0, 700), *(("sent", 10, x) for x in figures))
        assert log.shown() == (700, at(0))
        assert not log.in_both
        assert log.unsettled

    def test_figures_of_two_times_are_not_one_report(self) -> None:
        log = log_of(("read", 0, 700), ("sent", 10, 500), ("sent", 10.01, 311))
        assert log.shown() == (700, at(0))

    def test_rest_still_comes_first_for_its_time(self) -> None:
        pair: list[Event] = [("sent", 10, 500), ("sent", 10, 311)]
        assert shown(log_of(*pair, ("read", 10, 499))) == 499
        assert shown(log_of(*pair, ("read", 10, None))) is None


class TestAChargingRate:
    """Km until REST says otherwise, and never held against the last one."""

    @staticmethod
    def rate(*events: Event) -> RangeLog:
        log = RangeLog(rate=True)
        for kind, when, figure in events:
            getattr(log, {"sent": "streamed"}.get(kind, kind))(at(when), figure)
        return log

    def test_it_is_live_with_no_unit_learned(self) -> None:
        log = self.rate(("read", 0, 20), ("sent", 10, 40))
        assert log.shown() == (40, at(10))
        assert not log.unsettled
        # Down to what 20 is in miles: a rate that fell, on a car sending km.
        log.streamed(at(20), 12)
        assert log.shown() == (12, at(20))

    def test_one_sent_in_miles_alone_is_learned(self) -> None:
        log = self.rate(("read", 0, 20), ("sent", 0, 12), ("sent", 10, 5))
        assert log.in_miles is True
        assert log.shown() == (8.0, at(10))

    @pytest.mark.parametrize("figure", [0, -1])
    def test_none_at_all_is_said_at_once(self, figure: int) -> None:
        for pair in ([], [("sent", 5, 20), ("sent", 5, 12)]):
            log = self.rate(("read", 0, 20), *pair, ("sent", 10, figure))
            assert not log.is_alone(at(10))
            assert log.shown() == (figure, at(10))

    def test_the_last_of_two_that_are_not_one_rate_is_shown(self) -> None:
        assert self.rate(("sent", 5, 2), ("sent", 5, 0)).shown() == (0, at(5))
        assert self.rate(("sent", 5, 20), ("sent", 5, 31)).shown() == (31, at(5))

    @pytest.mark.parametrize("known", [True, False])
    @pytest.mark.parametrize(
        ("figures", "km"),
        [
            ((20, 5), 5),
            ((20, 19), 19),
            ((0, 5), 5),
            ((5, 0), 0),
            ((20, 31), 31),
            # A whole pair, and then a correction of it in one unit or in both.
            ((20, 12, 5), 5),
            ((20, 12, 19), 19),
            ((20, 12, 8, 5), 8),
            ((12, 20, 5, 8), 8),
            ((20, 12, 0), 0),
            # And the same again.
            ((20, 12, 8, 5, 8, 5), 8),
        ],
    )
    def test_a_correction_is_shown_whatever_the_car_has_sent_before(
        self, known: bool, figures: tuple[float, ...], km: float
    ) -> None:
        before: list[Event] = [("sent", 5, 20), ("sent", 5, 12)] if known else []
        log = self.rate(*before, *(("sent", 10, x) for x in figures))
        assert log.shown() == (km, at(10))
        assert not log.is_alone(at(10))

    @pytest.mark.parametrize("known", [True, False])
    @pytest.mark.parametrize("pair", [(20, 12), (12, 20), (9, 6), (6, 9), (2, 1)])
    def test_a_pair_is_used_up_by_the_rate_it_was(
        self, known: bool, pair: tuple[int, int]
    ) -> None:
        # Every correction of it, in km alone, then in both units either way.
        before: list[Event] = [("sent", 5, 30), ("sent", 5, 19)] if known else []
        sent: list[Event] = [*before, *(("sent", 10, x) for x in pair)]
        assert self.rate(*sent).shown() == (max(pair), at(10))
        for again in pair:
            log = self.rate(*sent, ("sent", 10, again))
            assert log.shown() == (max(pair), at(10))
        for km in range(41):
            if km not in pair:
                log = self.rate(*sent, ("sent", 10, km))
                assert log.shown() == (km, at(10)), km
            for miles in {int(km / KM_PER_MILE), round(km / KM_PER_MILE)} - {km}:
                if km in pair or miles == max(pair):
                    # The same figure again is a repeat, and nothing in it says
                    # that it was meant for a new pair.
                    continue
                for halves in ((km, miles), (miles, km)):
                    log = self.rate(*sent, *(("sent", 10, x) for x in halves))
                    assert log.shown() == (km, at(10)), halves
                    assert log.in_both

    @pytest.mark.parametrize(
        ("sent", "km"),
        [
            ((20, 12), 20),
            ((20, 12, 8), 8),
            ((20, 12, 0), 0),
            ((20, 12, 8, 5), 8),
            ((20, 12, 5, 8), 8),
            ((12, 20, 13, 8), 13),
            ((12, 20, 8, 13), 13),
            ((20, 12, 31, 19), 31),
            ((20, 12, 8, 5, 31, 19), 31),
            ((20, 12, 8, 5, 40), 40),
        ],
    )
    def test_a_message_sent_twice_changes_nothing(
        self, sent: tuple[int, ...], km: int
    ) -> None:
        # Any of them again, once or twice, at any point after it first came. A
        # second 12 had met the 8 of a correction, and left its 5 to be shown.
        assert self.rate(*(("sent", 10, x) for x in sent)).shown() == (km, at(10))
        for first, figure in enumerate(sent):
            for later in range(first + 1, len(sent) + 1):
                for times in (1, 2):
                    twice = [*sent[:later], *[figure] * times, *sent[later:]]
                    log = self.rate(*(("sent", 10, x) for x in twice))
                    assert log.shown() == (km, at(10)), twice

    @pytest.mark.parametrize("again", [(20, 12), (12, 20)])
    @pytest.mark.parametrize("correction", [(8,), (8, 5), (0,)])
    def test_a_whole_pair_sent_again_is_that_rate_again(
        self, again: tuple[int, int], correction: tuple[int, ...]
    ) -> None:
        sent = (20, 12, *correction, *again)
        log = self.rate(*(("sent", 10, x) for x in sent))
        assert log.shown() == (20, at(10))

    def test_a_correction_is_km_on_a_car_that_sends_both(self) -> None:
        # The read came between the two halves, and 12 beside 20 taught miles.
        log = self.rate(("sent", 0, 12), ("read", 0, 20))
        assert log.in_miles is True
        for minutes, figure in ((5, 20), (5, 12), (10, 20), (10, 5)):
            log.streamed(at(minutes), figure)
        assert log.shown() == (5, at(10))

    def test_half_of_a_pair_waits_once_a_pair_is_known(self) -> None:
        log = self.rate(("sent", 5, 20), ("sent", 5, 12), ("sent", 10, 12))
        assert log.shown() == (20, at(5))
        log.streamed(at(10), 20)
        assert log.shown() == (20, at(10))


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

    @pytest.mark.parametrize(
        ("seconds", "settled"), [(0, True), (0.8, True), (1, False), (5, False)]
    )
    def test_the_same_report_is_one_of_the_same_second(
        self, seconds: float, settled: bool
    ) -> None:
        # The stream's stamps may be whole seconds and REST's are not.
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

    def test_a_report_half_arrived_does_not_unsettle_a_known_unit(self) -> None:
        # Known to send km. Then two reports a second apart, of which only the
        # stream's first and REST's second have come: 4 km was shown as 6.4.
        second = 1 / 60
        for first, then in ((4, 6.4), (10, 16), (100, 161)):
            log = log_of(("sent", 0, 300), ("read", 0, 300))
            log.streamed(at(60), first)
            log.read(at(60 + second), then)
            assert log.in_miles is False
            log.streamed(at(60 + 2 * second), first)
            # As sent; or REST's, while it could be that one in miles.
            as_sent, as_read = (first, at(60 + 2 * second)), (then, at(60 + second))
            assert log.shown() == (as_sent if first == 4 else as_read)

    def test_two_figures_in_one_second_say_nothing(self) -> None:
        log = log_of(("sent", 0, 100), ("sent", 0.5 / 60, 161), ("read", 0, 161))
        assert log.in_miles is None

    def test_two_figures_for_one_time_say_nothing(self) -> None:
        # The second took the first one's place, and which was second made 4 km
        # into 6.4: a stamp of whole seconds can be on two reports.
        for one, two in ((4.0, 6.4), (100.0, 161.0), (60.0, 97.0)):
            events: list[Event] = [
                ("sent", 0, 300),
                ("read", 0, 300),
                ("sent", 60, one),
                ("sent", 60, two),
                ("read", 60, one),
                ("read", 60, two),
                ("sent", 90, 50),
            ]
            for order in permutations(events):
                log = log_of(*order)
                assert log.in_miles is False, order
                assert log.shown() == (50, at(90)), order

    def test_a_streamed_time_with_two_figures_is_passed_over(self) -> None:
        log = log_of(("sent", 0, 300), ("read", 0, 300), ("sent", 30, 280))
        for figures in ((250, 240), (240, 250)):
            for figure in figures:
                log.streamed(at(60), figure)
            assert log.shown() == (280, at(30))
            assert log.waiting

    def test_of_two_reads_of_one_time_the_last_is_shown(self) -> None:
        log = log_of(("read", 0, 300), ("read", 0, 320))
        assert log.shown() == (320, at(0))
        log.read(at(0), 300)
        assert log.shown() == (300, at(0))

    def test_the_same_figure_again_is_no_conflict(self) -> None:
        log = log_of(*[("sent", 0, 379), ("read", 0, 610)] * 3)
        assert log.in_miles is True

    def test_a_known_unit_takes_two_reports_running_to_change(self) -> None:
        log = log_of(("sent", 0, 610), ("read", 0, 610))
        log.streamed(at(60), 373)
        log.read(at(60), 600)
        assert log.in_miles is None
        # One that agrees with what was known starts the count again.
        log.streamed(at(120), 590)
        log.read(at(120), 590)
        assert log.in_miles is False
        log.streamed(at(180), 355)
        log.read(at(180), 571)
        assert log.in_miles is None
        log.streamed(at(240), 342)
        log.read(at(240), 550)
        assert log.in_miles is True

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

    @pytest.mark.parametrize(
        ("was", "sent", "read", "then"),
        # 355 is 571.3 km in miles, and was shown as 355; 350 km was 563.3.
        [((610, 610), 373, 600, 355), ((379, 610), 600, 600, 350)],
    )
    def test_between_the_two_rest_is_shown(
        self, was: tuple[float, float], sent: float, read: float, then: float
    ) -> None:
        log = log_of(("sent", 0, was[0]), ("read", 0, was[1]))
        log.streamed(at(60), sent)
        log.read(at(60), read)
        log.streamed(at(90), then)
        assert log.shown() == (read, at(60))
        assert log.waiting

    def test_a_distance_too_short_to_tell_says_nothing(self) -> None:
        assert log_of(("sent", 0, 4), ("read", 0, 5)).in_miles is None

    def test_a_figure_that_is_neither_says_nothing(self) -> None:
        assert log_of(("sent", 0, 379), ("read", 0, 480)).in_miles is None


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
        # REST's stamp of it is a moment too old to replace it.
        moment = 60 + 0.5 / 60
        log = log_of(("read", 0, 100), ("sent", moment, 373), ("read", 60, 600))
        assert log.shown() == (600.3, at(moment))

    def test_a_newer_read_stands_over_an_older_streamed_figure(self) -> None:
        log = log_of(*self.IN_MILES, ("sent", 30, 355), ("read", 40, 560))
        assert log.shown() == (560, at(40))
        log.streamed(at(35), 350)
        assert log.shown() == (560, at(40))

    def test_a_null_read_since_is_not_passed_by_for_an_older_figure(self) -> None:
        # The newest is set aside, two for one time, and 590 came back over
        # REST's later answer of nothing.
        events: list[Event] = [
            *self.IN_KM,
            ("sent", 30, 590),
            ("read", 40, None),
            ("sent", 50, 560),
            ("sent", 50, 570),
        ]
        for order in permutations(events[2:]):
            assert log_of(*events[:2], *order).shown() == (None, at(40)), order

    def test_for_one_time_rest_comes_first_then_a_label_that_is_right(self) -> None:
        # 500 gave way to 482.8, had the second come after it.
        kinds: list[Event] = [
            ("read", 30, 500),
            ("labelled", 30, 482.8),
            ("sent", 30, 470),
        ]
        for order in permutations(kinds):
            assert log_of(*self.IN_KM, *order).shown() == (500, at(30)), order
        for order in permutations(kinds[1:]):
            assert log_of(*self.IN_KM, *order).shown() == (482.8, at(30)), order

    def test_two_labelled_for_one_time_are_nothing_to_judge_by(self) -> None:
        # Whichever came second was what the next was held against, and 300 km
        # stayed at the 610 before it.
        for figures in ((482.8, 563.3), (563.3, 482.8)):
            log = log_of(("sent", 0, 610), ("read", 0, 610))
            for figure in figures:
                log.labelled(at(30), figure)
            log.streamed(at(60), 300)
            assert log.shown() == (300, at(60))

    def test_two_labelled_for_one_time_and_nothing_else_show_nothing(self) -> None:
        assert log_of(("labelled", 0, 482.8), ("labelled", 0, 563.3)).shown() is None

    def test_a_label_that_is_right_says_the_unit_too(self) -> None:
        log = log_of(("labelled", 0, 482.8), ("sent", 0, 300))
        assert log.in_miles is True
        # REST's figure for the same report is the one to go by.
        log.read(at(0), 483)
        assert log.in_miles is True
        assert log.shown() == (483, at(0))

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


def test_a_car_that_sends_both_is_right_after_every_message() -> None:
    """Each half in its own message, in any order, and REST in between."""
    for seed in range(200):
        rng = random.Random(seed)
        log = log_of(("sent", -5, 500), ("sent", -5, 311))
        true, late = {at(-5): 500.0}, []
        for (kind, minutes, figure), km in drive(rng, False, 60):
            true[at(minutes)] = km
            late.append((kind, minutes, figure))
            if kind == "sent":
                late.append((kind, minutes, float(round(km / KM_PER_MILE))))
            if rng.random() < 0.3:
                continue
            rng.shuffle(late)
            for what, when, x in late:
                (log.read if what == "read" else log.streamed)(at(when), x)
                now = log.shown()
                assert now is not None
                assert now[0] == pytest.approx(true[now[1]], abs=1.4)
            late.clear()


@pytest.mark.parametrize("in_miles", [True, False])
def test_a_car_that_changes_unit_is_right_from_the_first_report_of_it(
    in_miles: bool,
) -> None:
    changed = 0
    for seed in range(200):
        log, rng = RangeLog(), random.Random(seed)
        for event, _ in drive(rng, in_miles, 25):
            (log.read if event[0] == "read" else log.streamed)(at(event[1]), event[2])
            start = event[1]
        said = False
        true: dict[datetime, float] = {}
        for (kind, minutes, figure), km in drive(rng, not in_miles, 60):
            when = at(start + 60 + minutes)
            true[when] = km
            (log.read if kind == "read" else log.streamed)(when, figure)
            both = when in log._sent and when in log._read
            said = said or (both and km > 20)
            now = log.shown()
            if said and now is not None and now[1] in true:
                assert now[0] == pytest.approx(true[now[1]], abs=1.4)
        changed += log.in_miles is not in_miles and log.in_miles is not None
    assert changed == 200


# Each of these is another of them in the other unit, or close to it.
FIGURES = [4, 6.4, 300, 482.8, 350, 563.3, 379, 610, 373, 600]
# Those that are one distance in miles and in km.
PAIRS: list[set[float | None]] = [
    {4, 6.4},
    {300, 482.8},
    {350, 563.3},
    {379, 610},
    {373, 600},
]
KNOWN: list[list[Event]] = [
    [],
    [("sent", 0, 300), ("read", 0, 300)],
    [("sent", 0, 379), ("read", 0, 610)],
]


def any_events(rng: random.Random, count: int) -> list[Event]:
    """Few times and related figures, so that they meet and contradict."""
    second = 1 / 60
    times = rng.sample([0, second / 2, 1, 1 + second / 2, 60, 60 * 80], 3)
    events = set()
    for _ in range(count):
        kind = rng.choice(["sent", "read", "labelled"])
        null = kind == "read" and rng.random() < 0.3
        events.add((kind, rng.choice(times), None if null else rng.choice(FIGURES)))
    return sorted(events, key=str)


def test_any_figures_at_all_end_the_same_in_any_order() -> None:
    """Not only what a car could send: close together, short, and unrelated."""
    rng = random.Random(1)
    for _ in range(600):
        known, events = rng.choice(KNOWN), any_events(rng, 5)
        # Of two REST reads of one time the last is shown, so there the order
        # does matter; not to the unit.
        reads = [when for kind, when, _ in (*known, *events) if kind == "read"]
        reread = len(reads) > len({*reads})
        ends = {
            (log.in_miles, None if reread else (log.shown(), log.waiting))
            for log in (log_of(*known, *order) for order in permutations(events))
        }
        assert len(ends) == 1, (known, events)


def test_a_figure_set_aside_has_no_part_in_anything() -> None:
    """Two streamed for one time leave what there would be with neither.

    Unless they are one distance in both units, which is not set aside.
    """
    rng = random.Random(3)
    met = 0
    for _ in range(4000):
        events = [*rng.choice(KNOWN), *any_events(rng, 6)]
        given: dict[tuple[str, float], set[float | None]] = {}
        for kind, when, figure in events:
            given.setdefault((kind, when), set()).add(figure)
        aside = {
            of
            for of, figures in given.items()
            if of[0] != "read"
            and len(figures) > 1
            and not (of[0] == "sent" and figures in PAIRS)
        }
        rest = [event for event in events if event[:2] not in aside]
        if not aside or not rest:
            continue
        # Others of its kind in the same second then say no unit, rightly: any
        # of them may be the report REST has.
        if {(kind, int(when * 60)) for kind, when in aside} & {
            (kind, int(when * 60)) for kind, when, _ in rest
        }:
            continue
        met += 1
        log, without = log_of(*events), log_of(*rest)
        newest = max(when for _, when, _ in events)
        if newest > max(when for _, when, _ in rest) + 60:
            # Its time still counts to how long the others are held.
            continue
        assert (log.in_miles, log.shown()) == (
            without.in_miles,
            without.shown(),
        ), events
    assert met > 500


def test_what_is_held_is_the_same_in_any_order() -> None:
    """Including once there is more than is held for."""
    rng = random.Random(2)
    days = HELD_FOR.days * 24 * 60
    for _ in range(300):
        events: list[Event] = []
        for _ in range(30):
            minutes = rng.uniform(0, 2 * days)
            km = rng.choice([4, 6.4, 100, 161, 373, 600])
            sent = rng.choice([km, km / KM_PER_MILE])
            events += [("sent", minutes, sent), ("read", minutes, km)]
        rng.shuffle(events)
        log, other = log_of(*events), log_of(*sorted(events, key=lambda e: e[1]))
        assert (log._sent, log._read) == (other._sent, other._read)
        assert (log.in_miles, log.shown()) == (other.in_miles, other.shown())


def test_old_figures_are_let_go() -> None:
    log = log_of(("sent", 0, 379), ("read", 0, 610))
    for hours in range(1, 24 * (HELD_FOR.days + 2)):
        log.streamed(at(60 * hours), 379)
        log.read(at(60 * hours), 610)
    assert len(log._sent) == len(log._read) == 24 * HELD_FOR.days + 1
    assert log.in_miles is True
