"""The unit of a streamed range, which its label does not give.

JLR's stream labels every range km. A Range Rover Sport PHEV sent miles under
that label, so its total range and its battery range each dropped to 62% of
what they were until the next REST read (#75). Other cars do send km.

Working the unit out from the figure took eight rounds of review and was still
wrong: a range can honestly fall by 38%, a tank can be filled, and the
stream and REST each arrive late. So nothing is worked out. The stream and REST
carry the same reports, each stamped by the car, and a figure REST gives for a
report the stream also sent says which unit the stream sent it in. Until one
has, REST's figures are the ones shown.

Everything is judged on the car's own times, from what is held rather than from
what came last, so the order things arrive in makes no difference.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta

KM_PER_MILE = 1.609344
# How long a figure is held, by the car's own time and back from its newest
# report: what is held is then the same whatever order it came in. REST is read
# at least hourly, so a car that is used says its unit well within it.
HELD_FOR = timedelta(days=3)
# Every different figure given for a time, the last given last. Nearly always
# one: two mean the stamp does not say which report is which.
Figures = dict[datetime, list[float]]


def _near(first: float, second: float) -> bool:
    """About the same distance."""
    return abs(first - second) <= 3 + 0.03 * abs(second)


def _same(figure: float, km: float) -> bool:
    """One reading given twice, allowing only for how each side rounds it."""
    return abs(figure - km) <= 2.5 + 0.005 * abs(km)


def _by_second(held: Figures) -> dict[datetime, set[float]]:
    """The figures of each clock second."""
    seconds = defaultdict(set)
    for when, figures in held.items():
        seconds[when.replace(microsecond=0)].update(figures)
    return seconds


class RangeLog:
    """One car's one range, as the stream and REST have given it."""

    def __init__(self) -> None:
        self._sent: Figures = {}
        self._read: Figures = {}
        # Whether the stream sends miles, None until it is known.
        self.in_miles: bool | None = None

    @property
    def unsettled(self) -> bool:
        """Whether the stream sends this in a unit not known yet."""
        return bool(self._sent) and self.in_miles is None

    @property
    def waiting(self) -> bool:
        """Whether something streamed waits on REST to be shown."""
        if self.unsettled:
            return True
        now = self.shown()
        return bool(self._sent) and (now is None or max(self._sent) > now[1])

    def streamed(self, when: datetime, figure: float) -> None:
        """A streamed figure, labelled km."""
        self._add(self._sent, when, figure)

    def read(self, when: datetime, km: float) -> None:
        """A REST figure, or one streamed in a unit that is right."""
        self._add(self._read, when, km)

    def _add(self, held: Figures, when: datetime, figure: float) -> None:
        figures = held.setdefault(when, [])
        if figure in figures:
            figures.remove(figure)
        figures.append(figure)
        since = max((*self._sent, *self._read)) - HELD_FOR
        self._sent = {at: x for at, x in self._sent.items() if at >= since}
        self._read = {at: x for at, x in self._read.items() if at >= since}
        self.in_miles = self._unit()

    def _unit(self) -> bool | None:
        """The unit, from the reports both have, oldest first.

        One report is one clock second: the stream's stamps may have lost their
        milliseconds. Those a second or more apart may be two, and taken as one
        they matched the first report's figure with the second's. A unit once
        known takes two reports running to change, and after the first of them
        is not known, until the next says which. And it is worked out afresh
        each time, so nothing outlasts the figures it came from.
        """
        sent, read = _by_second(self._sent), _by_second(self._read)
        unit = last = None
        for second in sorted(sent.keys() & read.keys()):
            if len(sent[second]) > 1 or len(read[second]) > 1:
                continue
            (figure,), (km,) = sent[second], read[second]
            as_km, as_miles = _same(figure, km), _same(figure * KM_PER_MILE, km)
            # Both is too short to tell, and neither is not one reading at all.
            if as_km == as_miles:
                continue
            if unit is None or last is as_miles:
                unit = as_miles
            last = as_miles
        return unit if last is unit else None

    def shown(self) -> tuple[float, datetime] | None:
        """The figure to show in km, and its time. None with nothing to show.

        The newest streamed figure where the unit is known, else REST's. One
        that would be REST's own figure in the other unit is passed over: the
        same car's odometer has come in two units a day apart, and the next
        report that both have will say. So are two streamed for one time, which
        may be from two reports. Two that REST gave for one time are not alike:
        it is read one answer after another, and the last is what it says now.
        """
        latest = max(self._read, default=None)
        if self.in_miles is not None:
            for when in sorted(self._sent, reverse=True):
                if latest is not None and when <= latest:
                    break
                if len(self._sent[when]) > 1:
                    continue
                (figure,) = self._sent[when]
                miles = round(figure * KM_PER_MILE, 1)
                km, other = (miles, figure) if self.in_miles else (figure, miles)
                if latest is not None:
                    read = self._read[latest][-1]
                    if _near(other, read) and not _near(km, read):
                        continue
                return km, when
        return None if latest is None else (self._read[latest][-1], latest)
