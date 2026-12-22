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
    """The same distance, allowing for each side's rounding."""
    return abs(first - second) <= 3 + 0.03 * abs(second)


class RangeLog:
    """One car's one range, as the stream and REST have given it."""

    def __init__(self) -> None:
        self._sent: dict[datetime, float] = {}
        self._read: dict[datetime, float] = {}
        # Whether the stream sends miles, None until it is known, and the time
        # of the report that said so.
        self.in_miles: bool | None = None
        self._settled: datetime | None = None

    @property
    def unsettled(self) -> bool:
        """Whether the stream sends this in a unit not known yet."""
        return bool(self._sent) and self.in_miles is None

    def streamed(self, when: datetime, figure: float) -> None:
        """A streamed figure, labelled km."""
        self._add(self._sent, when, figure)

    def read(self, when: datetime, km: float) -> None:
        """A REST figure, whose unit is right."""
        self._add(self._read, when, km)

    def _add(self, held: dict[datetime, float], when: datetime, figure: float) -> None:
        held[when] = figure
        while len(held) > KEEP:
            del held[min(held)]
        self._settle()

    def _settle(self) -> None:
        """The unit, from the newest report that both have and that tells."""
        for at, km in self._read.items():
            for when, figure in self._sent.items():
                if abs((at - when).total_seconds()) > SAME_REPORT:
                    continue
                as_km, as_miles = _near(figure, km), _near(figure * KM_PER_MILE, km)
                # Too short a distance to tell, or not the same figure at all.
                if as_km == as_miles:
                    continue
                report = max(at, when)
                if self._settled is None or report >= self._settled:
                    self._settled, self.in_miles = report, as_miles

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
