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

Unless one report brings a range twice. A Range Rover Sport PHEV sends each in km
and again in miles, both labelled km and stamped the same millisecond (500 and
311). Those two say it between them, with nothing to wait for.

Everything is judged on the car's own times, from what is held rather than from
what came last, so the order things arrive in makes no difference.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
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


def _both_units(figures: list[float]) -> float | None:
    """The km of a range given for one time in km and in miles, else None.

    Taken for two reports, and passed over, they left a car's unit unknown for
    good. Two figures that are not one distance may still be two reports. Each
    side rounds to a whole unit, so they are that close and no further: 2 km,
    or 1 km of nothing at all, as 0 and 2 were once taken for one distance.
    """
    if len(figures) != 2:
        return None
    miles, km = sorted(figures)
    if miles < 0:
        return None
    return km if abs(miles * KM_PER_MILE - km) <= (2 if miles else 1) else None


def _by_second(
    held: Mapping[datetime, Iterable[float | None]],
) -> defaultdict[datetime, set[float]]:
    """The figures of each clock second, without the nulls."""
    seconds: defaultdict[datetime, set[float]] = defaultdict(set)
    for when, figures in held.items():
        seconds[when.replace(microsecond=0)].update(x for x in figures if x is not None)
    return seconds


class RangeLog:
    """One car's one range, as the stream and REST have given it.

    All of it, each kind apart: what is shown is chosen here and nowhere else.
    A null and a labelled figure were once held outside, and when a streamed
    one was then set aside, what came back was an older figure than the null.
    """

    def __init__(self, *, rate: bool = False) -> None:
        # A charging rate, in distance per hour. It changes from one report to
        # the next and stops at nought, and no car has sent it in miles alone:
        # it is km until REST says otherwise, rather than nothing until REST
        # says, and of two for one time that are not one rate the last is a
        # correction.
        self._rate = rate
        # REST's, in km, None where it gave a null.
        self._read: dict[datetime, list[float | None]] = {}
        # Streamed with a label that is right, in km.
        self._labelled: Figures = {}
        # Streamed as km, or with no label, which may be miles.
        self._sent: Figures = {}
        # Whether those are miles, None until it is known.
        self.in_miles: bool | None = None
        # Whether any held came in km and again in miles. One alone may then be
        # either, whatever unit had been learned.
        self.in_both = False
        # Streamed times that may be half of a pair, whose other half has not
        # had time to come. Nothing is shown by them yet.
        self._held_back: set[datetime] = set()
        # For a rate, what each time's messages have come to: the pairs that were
        # one rate in both units, the one that stands last, a figure since then
        # with no match yet, and half of a pair that has come again.
        self._pairs: dict[datetime, list[list[float]]] = {}
        self._since: dict[datetime, float] = {}
        self._again: dict[datetime, float] = {}

    @property
    def unsettled(self) -> bool:
        """Whether the stream sends this in a unit not known yet."""
        return (
            bool(self._sent)
            and self.in_miles is None
            and not self.in_both
            and not self._rate
        )

    @property
    def waiting(self) -> bool:
        """Whether something streamed waits on REST to be shown."""
        if self.unsettled:
            return True
        now = self.shown()
        # One held back waits for its other half, a matter of seconds.
        streamed = max(({*self._sent, *self._labelled} - self._held_back), default=None)
        return streamed is not None and (now is None or streamed > now[1])

    def has_streamed(self, when: datetime) -> bool:
        """Whether a figure in doubt has come for this time."""
        return when in self._sent

    def is_alone(self, when: datetime) -> bool:
        """Whether a time has one streamed figure, which may be half of two.

        Not once the car is known to send both, when one alone is not shown at
        all, nor where a figure right in km settles it. Nor nought, the same in
        either unit, or less, which is how a rate says that it has none.
        """
        figures = self._sent.get(when, [])
        return (
            not self.in_both
            and len(figures) == 1
            and figures[0] > 0
            and when not in self._read
            and self._right(when) is None
        )

    def hold(self, when: datetime) -> None:
        """Keep a figure that is alone off show until ``release``."""
        self._held_back.add(when)

    def release(self, when: datetime) -> None:
        """Let a figure be shown alone: no other has come for its time."""
        self._held_back.discard(when)

    def streamed(self, when: datetime, figure: float) -> None:
        """A streamed figure whose unit is in doubt."""
        if self._rate:
            self._take_rate(when, figure)
        self._add(self._sent, when, figure)

    def _take_rate(self, when: datetime, figure: float) -> None:
        """One more message of a rate for a time that may have had others.

        Two that match are one rate, and are used up by it: the next begins
        another. Matched against the last figure whatever it was part of, an 8
        that corrected 20 and 12 was taken for the miles of that 12, and which
        of the two had come first decided what was shown.

        Half of a pair that comes again is JLR sending it twice, and begins
        nothing: a second 12 did, met the 8 of the 8 and 5 that followed, and
        left the 5 to be shown. Both halves again are that rate once more.

        So a pair that corrects another and shares a figure with it is misread
        until the next report: 20 and 12, then 20 and 13, shows 13. The messages
        do not say which it is, and no car has been seen to send either.
        """
        pairs = self._pairs.setdefault(when, [])
        again = self._again.pop(when, None)
        if any(figure in pair for pair in pairs):
            self._again[when] = figure
            for pair in pairs:
                if again != figure and again in pair and figure in pair:
                    pairs.remove(pair)
                    pairs.append(pair)
                    self._since.pop(when, None)
                    del self._again[when]
                    break
            return
        since = self._since.pop(when, None)
        halves = [] if since is None or since == figure else [since, figure]
        if _both_units(halves) is not None:
            pairs.append(halves)
        else:
            self._since[when] = figure

    def labelled(self, when: datetime, km: float) -> None:
        """A figure streamed in a unit that is right, in km."""
        self._add(self._labelled, when, km)

    def read(self, when: datetime, km: float | None) -> None:
        """A REST figure, whose unit is right, or its null."""
        self._add(self._read, when, km)

    def _add[T: float | None](
        self, held: dict[datetime, list[T]], when: datetime, figure: T
    ) -> None:
        figures = held.setdefault(when, [])
        if figure in figures:
            figures.remove(figure)
        figures.append(figure)
        since = max((*self._sent, *self._labelled, *self._read)) - HELD_FOR
        for kind in (
            self._sent,
            self._labelled,
            self._read,
            self._pairs,
            self._since,
            self._again,
        ):
            for old in [at for at in kind if at < since]:
                del kind[old]
        self.in_miles = self._unit()
        self.in_both = any(self._is_pair(when) for when in self._sent)

    def _pair(self, when: datetime) -> float | None:
        """The km of a time's figures, where they are one distance in two units."""
        if self._rate:
            pairs = self._pairs.get(when)
            return _both_units(pairs[-1]) if pairs else None
        return _both_units(self._sent.get(when, []))

    def _is_pair(self, when: datetime) -> bool:
        """Whether a time's streamed figures are one distance in both units.

        And REST does not say otherwise: where it gave two as well, or another
        distance, they are two reports that happen to be that far apart. Of a
        rate corrected since, REST's says nothing of the pair before.
        """
        km = self._pair(when)
        if self._rate and when in self._since:
            return km is not None
        read = {x for x in self._read.get(when, ()) if x is not None}
        return km is not None and (
            not read or (len(read) == 1 and _same(read.pop(), km))
        )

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
        labelled = _by_second(self._labelled)
        unit = last = None
        for second in sorted(sent):
            right = read[second] or labelled[second]
            if len(sent[second]) != 1 or len(right) != 1:
                continue
            (figure,), (km,) = sent[second], right
            as_km, as_miles = _same(figure, km), _same(figure * KM_PER_MILE, km)
            # Both is too short to tell, and neither is not one reading at all.
            if as_km == as_miles:
                continue
            if unit is None or last is as_miles:
                unit = as_miles
            last = as_miles
        return unit if last is unit else None

    def latest(self, count: int = 8) -> dict[str, list[tuple[str, float | None]]]:
        """The newest figures of each kind with the car's times, oldest first.

        For diagnostics. A plug-in's units stayed unknown over reads that
        brought the very report just streamed, and nothing said how far apart
        the two had stamped its ranges.
        """
        kinds: dict[str, Mapping[datetime, Iterable[float | None]]] = {
            "streamed": self._sent,
            "labelled": self._labelled,
            "read": self._read,
        }
        return {
            kind: [
                (when.isoformat(), figure)
                for when in sorted(held)[-count:]
                for figure in held[when]
            ]
            for kind, held in kinds.items()
            if held
        }

    def shown(self) -> tuple[float | None, datetime] | None:
        """The figure to show in km, and its time. None with nothing to show.

        The newest that can be believed. For one time REST's comes first, a
        null among them, then one labelled right, then one sent in both units,
        then one whose unit has been learned. Two that REST gave for one time
        are two answers, one after the other, and the last is what it says now.
        Any other two streamed for one time may be from two reports, and are
        passed over.
        """
        for when in sorted({*self._read, *self._labelled, *self._sent}, reverse=True):
            if when in self._read:
                return self._read[when][-1], when
            if (km := self._right(when)) is not None:
                return km, when
            if (km := self._streamed_km(when)) is not None:
                return km, when
        return None

    def _streamed_km(self, when: datetime) -> float | None:
        """What a time's figures in doubt come to in km, None if not to show."""
        sent, km = self._sent.get(when, []), self._pair(when)
        if self._rate:
            since = self._since.get(when)
            if since is None:
                return km
            sent = [since]
        elif km is not None:
            return km
        if len(sent) != 1 or when in self._held_back:
            return None
        return self._learned(sent[0], alone=len(self._sent[when]) == 1)

    def _right(self, when: datetime) -> float | None:
        """The figure for a time that is right in km, None without one.

        REST's, or one labelled right where REST has said nothing for it. Not
        one of two so labelled, here or as what others are judged by.
        """
        if when in self._read:
            return self._read[when][-1]
        labelled = self._labelled.get(when, ())
        return labelled[0] if len(labelled) == 1 else None

    def _learned(self, figure: float, *, alone: bool) -> float | None:
        """A figure of the doubtful kind in km, None if it is not to be shown.

        Which is while the unit is not known, and where it would be the last
        figure known right in the other unit: the same car's odometer has come
        in two units a day apart, and the next report that both have will say.

        Nor while the car sends each in both units: the two can come in two
        messages, and the first, taken in the unit learned before, went to
        643.7 between two readings of 400. It waits for the other, or for REST.
        Not nought: where both are, the two arrive as one figure, with no other
        to wait for, and it is within a kilometre of right as either.

        Nor a rate that came second and was no match for the first. That is a
        correction, and waiting for another left the old rate on show for good.
        """
        if figure <= 0 and (self.in_both or self._rate):
            return figure
        if (self.in_both and alone) or (self.in_miles is None and not self._rate):
            return None
        miles = round(figure * KM_PER_MILE, 1)
        km, other = (miles, figure) if self.in_miles else (figure, miles)
        if self._rate:
            # Which does fall by 38% from one report to the next. In miles only
            # on a car that sends nothing else: a read that met half of a pair
            # had taught that too.
            return figure if self.in_both else km
        times = sorted({*self._read, *self._labelled}, reverse=True)
        right = (self._right(when) for when in times)
        last = next((km for km in right if km is not None), None)
        if last is not None and _near(other, last) and not _near(km, last):
            return None
        return km
