from cartiq.parser import strip_item_prefix


def test_strips_an_item_number_prefix_separated_by_a_space():
    assert strip_item_prefix("123456 ARROZ JAZMIN", "123456") == "ARROZ JAZMIN"


def test_strips_an_item_number_prefix_separated_by_a_hyphen():
    assert strip_item_prefix("654321-ATUN EN AGUA", "654321") == "ATUN EN AGUA"


def test_keeps_a_description_that_does_not_start_with_the_item_number():
    assert strip_item_prefix("ARROZ JAZMIN", "123456") == "ARROZ JAZMIN"


def test_keeps_a_description_that_is_only_the_item_number():
    assert strip_item_prefix("123456", "123456") == "123456"
