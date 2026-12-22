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

from datetime import datetime

KM_PER_MILE = 1.609344
# The most seconds between two stamps of one report. Over ten days of two cars a
# REST read brought a newer time for a report already streamed once, by a second.
# Too little for anything to be driven, filled up or charged.
SAME_REPORT = 5.0
# Of each kind, the figures held. A handful of reports a drive is what cars
# send, and REST is read at least hourly.
KEEP = 16


def _near(first: float, second: float) -> bool:
    """About the same distance."""
    return abs(first - second) <= 3 + 0.03 * abs(second)


def _same(figure: float, km: float) -> bool:
    """One reading given twice, allowing only for how each side rounds it."""
    return abs(figure - km) <= 2.5 + 0.005 * abs(km)


def _nearest(when: datetime, others: dict[datetime, float]) -> list[datetime]:
    """Of the others' reports, the nearest in time if it can be the same one.

    Two when they are as near before as after it.
    """
    gaps = {other: abs((other - when).total_seconds()) for other in others}
    least = min(gaps.values(), default=SAME_REPORT + 1)
    return [o for o, gap in gaps.items() if gap == least <= SAME_REPORT]


class RangeLog:
    """One car's one range, as the stream and REST have given it."""

    def __init__(self) -> None:
        self._sent: dict[datetime, float] = {}
        self._read: dict[datetime, float] = {}
        # Whether the stream sends miles, None until it is known, and what was
        # known when the figures held first had to make room.
        self.in_miles: bool | None = None
        self._remembered: bool | None = None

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
        """A REST figure, whose unit is right."""
        self._add(self._read, when, km)

    def _add(self, held: dict[datetime, float], when: datetime, figure: float) -> None:
        held[when] = figure
        if len(held) > KEEP:
            self._remembered = self.in_miles
            del held[min(held)]
        self.in_miles = self._unit()

    def _unit(self) -> bool | None:
        """The unit, from the newest report both have that tells.

        Each figure is compared only with the other side's nearest in time, and
        only if it is that one's nearest too. Any two within the few seconds
        were once compared, and of two reports close together the first figure
        was matched with the second. Worked out afresh each time: what looked
        like a pair may not be one once the rest have arrived.
        """
        for at in sorted(self._read, reverse=True):
            said = set()
            for when in _nearest(at, self._sent):
                if at not in _nearest(when, self._read):
                    continue
                figure, km = self._sent[when], self._read[at]
                said.add((_same(figure, km), _same(figure * KM_PER_MILE, km)))
            # Not both, too short to tell, nor neither, not one reading at all.
            if said == {(False, True)}:
                return True
            if said == {(True, False)}:
                return False
        return self._remembered

    def shown(self) -> tuple[float, datetime] | None:
        """The figure to show in km, and its time. None with nothing to show.

        The newest streamed figure where the unit is known, else REST's. One
        that would be REST's own figure in the other unit is passed over: the
        same car's odometer has come in two units a day apart, and the next
        report that both have will say.
        """
        latest = max(self._read, default=None)
        if self.in_miles is not None:
            for when in sorted(self._sent, reverse=True):
                if latest is not None and when <= latest:
                    break
                figure = self._sent[when]
                miles = round(figure * KM_PER_MILE, 1)
                km, other = (miles, figure) if self.in_miles else (figure, miles)
                if latest is not None:
                    read = self._read[latest]
                    if _near(other, read) and not _near(km, read):
                        continue
                return km, when
        return None if latest is None else (self._read[latest], latest)
