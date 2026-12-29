import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from capture_address_video import clear_field, choose_suggestion, find_checkout_postcode, legacy_cart_verified, normalize_house_number, normalize_street, record_address, suggestion_matches


def test_covered_field_is_not_clicked_or_cleared():
    page = MagicMock()
    page.mouse.move = AsyncMock()
    page.mouse.click = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    page.keyboard.press = AsyncMock()
    field = MagicMock()
    field.evaluate = AsyncMock(side_effect=[True, False])
    field.bounding_box = AsyncMock(return_value={"x": 10, "y": 10, "width": 100, "height": 30})

    with pytest.raises(RuntimeError, match="covered or moved"):
        asyncio.run(clear_field(page, field, [0, 0]))

    page.mouse.click.assert_not_awaited()
    page.keyboard.press.assert_not_awaited()


def test_unfocused_field_is_not_cleared():
    page = MagicMock()
    page.mouse.move = AsyncMock()
    page.mouse.click = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    page.keyboard.press = AsyncMock()
    field = MagicMock()
    field.evaluate = AsyncMock(side_effect=[True, True, False, False])
    field.bounding_box = AsyncMock(return_value={"x": 10, "y": 10, "width": 100, "height": 30})

    with pytest.raises(RuntimeError, match="did not receive focus"):
        asyncio.run(clear_field(page, field, [0, 0]))

    page.keyboard.press.assert_not_awaited()


def test_visible_field_does_not_scroll():
    page = MagicMock()
    page.mouse.move = AsyncMock()
    page.mouse.click = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    page.keyboard.press = AsyncMock()
    field = MagicMock()
    field.evaluate = AsyncMock(side_effect=[True, True, False, True])
    field.bounding_box = AsyncMock(return_value={"x": 10, "y": 10, "width": 100, "height": 30})

    asyncio.run(clear_field(page, field, [0, 0]))

    assert all("scrollIntoView" not in call.args[0] for call in field.evaluate.await_args_list)
    assert page.mouse.move.await_count == 35


def test_covered_field_scrolls_smoothly_before_click():
    page = MagicMock()
    page.mouse.move = AsyncMock()
    page.mouse.click = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    page.keyboard.press = AsyncMock()
    field = MagicMock()
    field.evaluate = AsyncMock(side_effect=[False, None, True, False, True])
    field.bounding_box = AsyncMock(return_value={"x": 10, "y": 10, "width": 100, "height": 30})

    asyncio.run(clear_field(page, field, [0, 0]))

    scroll_code = field.evaluate.await_args_list[1].args[0]
    assert "behavior: 'smooth'" in scroll_code
    page.mouse.click.assert_awaited_once()


def test_street_suggestion_with_abbreviation_and_city():
    assert suggestion_matches("Bahnhofstr., Framersheim", "Bahnhofstraße", city="Framersheim")
    assert not suggestion_matches("Bahnhofstr., Mainz", "Bahnhofstraße", city="Framersheim")
    assert not suggestion_matches("Hauptstr., Framersheim", "Bahnhofstraße", city="Framersheim")
    assert normalize_street("Bahnhofstr. 101") == normalize_street("Bahnhofstraße 101")
    assert normalize_street("Kirchstr. 19A") == normalize_street("Kirchstraße 19 A")
    assert normalize_street("Schramberger Str. 25") == normalize_street("Schrambergerstrasse 25")
    assert normalize_house_number("19 A") == normalize_house_number("19A")
    assert normalize_house_number("19 20") != normalize_house_number("1920")


def test_stops_typing_if_extension_autofills_the_city():
    page = MagicMock()
    page.keyboard.type = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    page.locator.return_value.count = AsyncMock(return_value=0)
    field = MagicMock()
    field.input_value = AsyncMock(return_value="Framersheim")

    with patch("capture_address_video.clear_field", new_callable=AsyncMock):
        result = asyncio.run(choose_suggestion(page, field, "Framersheim", [0, 0]))

    assert result == "autofilled"
    page.keyboard.type.assert_awaited_once_with("F")


def test_legacy_cart_requires_product_in_same_site_cart():
    page = MagicMock()
    page.url = "https://shop.example/checkout/onepage/"
    link = MagicMock()
    link.count = AsyncMock(return_value=1)
    link.get_attribute = AsyncMock(return_value="/checkout/cart/")
    page.locator.return_value.first = link
    response = MagicMock()
    response.ok = True
    response.text = AsyncMock(return_value='<table id="shopping-cart-table"><tbody><tr><td><h2 class="product-name">Item</h2></td></tr></tbody></table>')
    page.request.get = AsyncMock(return_value=response)
    assert asyncio.run(legacy_cart_verified(page)) is True

    link.get_attribute.return_value = "https://other.example/checkout/cart/"
    page.request.get.reset_mock()
    assert asyncio.run(legacy_cart_verified(page)) is False
    page.request.get.assert_not_awaited()


def test_legacy_checkout_activates_guest_address_form():
    page = MagicMock()
    guest, button, postcode = MagicMock(), MagicMock(), MagicMock()
    guest.count = AsyncMock(return_value=1)
    guest.is_visible = AsyncMock(return_value=True)
    guest.check = AsyncMock()
    button.count = AsyncMock(return_value=1)
    button.click = AsyncMock()
    postcode.first.wait_for = AsyncMock()
    page.locator.side_effect = [guest, button, postcode]
    with patch("capture_address_video.first_visible", new_callable=AsyncMock,
               side_effect=[RuntimeError("not visible"), postcode]):
        assert asyncio.run(find_checkout_postcode(page)) == postcode
    guest.check.assert_awaited_once()
    button.click.assert_awaited_once()


def test_recording_preserves_correct_address_fields(tmp_path):
    page = MagicMock()
    page.evaluate = AsyncMock()
    page.mouse.move = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    page.screencast.start = AsyncMock()
    page.screencast.stop = AsyncMock()
    postcode, city, street, country, house = [MagicMock() for _ in range(5)]
    postcode.scroll_into_view_if_needed = AsyncMock()
    for field, value in [(postcode, "48155"), (city, "Münster"),
                         (street, "Am Mittelhafen"), (country, "DE"), (house, "56")]:
        field.input_value = AsyncMock(return_value=value)
    house.is_visible = AsyncMock(return_value=True)
    house_locator = MagicMock()
    house_locator.count = AsyncMock(return_value=1)
    house_locator.first = house
    page.locator.return_value = house_locator
    row = {"postcode": "48155", "city": "Münster", "street": "Am Mittelhafen", "house_no": "56"}

    with patch("capture_address_video.first_visible", new_callable=AsyncMock,
               side_effect=[postcode, city, street, country]), \
         patch("capture_address_video.clear_field", new_callable=AsyncMock) as clear, \
         patch("capture_address_video.choose_suggestion", new_callable=AsyncMock) as choose, \
         patch("capture_address_video.type_humanly", new_callable=AsyncMock) as type_text:
        result = asyncio.run(record_address(page, row, tmp_path / "test.webm", 1280, 720))

    assert result == (False, True, False)
    clear.assert_not_awaited()
    choose.assert_not_awaited()
    type_text.assert_not_awaited()
