"""Versioned fictional training constants. Tuple order follows ANGLES."""
from fractions import Fraction

ANGLES = (-25, 0, 25)
LIGHT_VERSION = ELECTRICAL_VERSION = DISPATCH_VERSION = 1
UNSHADED = {
    'east': {'F': (6, 4, 2), 'R': (4, 6, 2)},
    'noon': {'F': (4, 6, 4), 'R': (4, 6, 4)},
    'west': {'F': (2, 4, 6), 'R': (2, 4, 6)},
}
SHADE = {'east': (2, 4, 6), 'noon': (4, 6, 4), 'west': (6, 4, 2)}
SEGMENTS = {row: tuple(f'{row}{i}' for i in range(1, 4)) for row in ('F', 'R')}
SEGMENT_V = 12
BYPASS_V = -1
MIN_V, MAX_V = 20, 36
EFFICIENCY = Fraction(19, 20)
AC_LIMIT = 160
STARTUP = 250
CAPACITY = 18000
CHARGE = Fraction(9, 10)
DISCHARGE = Fraction(4, 5)
# Maintenance-shift conduction training quota: in any 10 consecutive integer
# seconds a registered wiring segment may have its bypass diode conducting
# for at most 5 seconds.  Conduction is counted per whole second; outage time
# still advances the sliding window.
BYPASS_WINDOW = 10
BYPASS_MAX = 5
