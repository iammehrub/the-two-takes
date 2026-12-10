"""Regression tests for the weekly Two Takes upload cadence."""

from publishing_schedule import short_publish_offsets


def test_tuesday_episode_supplies_wednesday_short():
    assert short_publish_offsets(1) == (1,)


def test_saturday_episode_supplies_sunday_short():
    assert short_publish_offsets(5) == (1,)


def test_no_shorts_are_allocated_to_non_episode_days():
    for weekday in (0, 2, 3, 4, 6):
        assert short_publish_offsets(weekday) == ()


def test_invalid_weekday_is_rejected():
    for weekday in (-1, 7, 1.5, "Tuesday"):
        try:
            short_publish_offsets(weekday)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Expected ValueError for {weekday!r}")


if __name__ == "__main__":
    test_tuesday_episode_supplies_wednesday_short()
    test_saturday_episode_supplies_sunday_short()
    test_no_shorts_are_allocated_to_non_episode_days()
    test_invalid_weekday_is_rejected()
    print("Weekly publishing schedule tests passed.")
