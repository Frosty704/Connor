"""Hand-frame deadzone: the photo rect is shrunk inward so the user's hands aren't in it."""
from connor.vr.projection import inset_rect


def test_inset_rect_deadzone():
    assert inset_rect((0.0, 0.0, 1.0, 2.0), 0.1) == (0.1, 0.2, 0.9, 1.8)
    assert inset_rect((0.0, 0.0, 1.0, 1.0), 0) == (0.0, 0.0, 1.0, 1.0)
    x0, y0, x1, y1 = inset_rect((0.0, 0.0, 1.0, 1.0), 0.9)          # clamped to 40 % per side
    assert round(x1 - x0, 6) == 0.2
