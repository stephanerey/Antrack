from antrack.gui.widgets.multi_track_card import (
    PASTEL_BLUE,
    PASTEL_GREEN,
    PASTEL_RED,
    card_background_color,
    format_current_azimuth,
    format_elevation_summary,
    load_fixed_references,
)


def test_format_elevation_summary_displays_current_and_maximum_elevation():
    payload = {"el_now_deg": 45.678, "max_el_deg": 67.891}

    assert format_elevation_summary(payload) == "45.7° / max: 67.9°"


def test_format_elevation_summary_falls_back_to_payload_elevation():
    payload = {"el": -5.67, "max_el_deg": 42.34}

    assert format_elevation_summary(payload) == "-5.7° / max: 42.3°"


def test_elevation_summary_marks_missing_values():
    assert format_elevation_summary({"el": 10.0}) == "10.0° / max: -"
    assert format_elevation_summary({"max_el_deg": 20.0}) == "- / max: 20.0°"


def test_format_current_azimuth():
    assert format_current_azimuth({"az": 123.456}) == "123.5°"
    assert format_current_azimuth({}) == "-"


def test_card_is_red_when_target_is_below_horizon():
    payload = {"az": 100.0, "el": -1.0, "visible_now": False}

    assert card_background_color(payload, [(325.0, 352.0)], [(-10.0, 0.0)]) == PASTEL_RED


def test_card_is_red_when_target_is_on_horizon():
    payload = {"az": 100.0, "el": 0.0, "visible_now": True}

    assert card_background_color(payload, [], []) == PASTEL_RED


def test_card_is_green_when_visible_target_is_reachable():
    payload = {"az": 100.0, "el": 30.0, "visible_now": True}

    assert card_background_color(payload, [(325.0, 352.0)], [(85.0, 100.0)]) == PASTEL_GREEN


def test_card_is_blue_when_visible_target_is_in_forbidden_azimuth_zone():
    payload = {"az": 330.0, "el": 30.0, "visible_now": True}

    assert card_background_color(payload, [(325.0, 352.0)], [(85.0, 100.0)]) == PASTEL_BLUE


def test_card_is_blue_when_visible_target_is_in_forbidden_elevation_zone():
    payload = {"az": 100.0, "el": 90.0, "visible_now": True}

    assert card_background_color(payload, [(325.0, 352.0)], [(85.0, 100.0)]) == PASTEL_BLUE


def test_load_fixed_references_reads_numbered_slots_and_normalizes_azimuth():
    settings = {
        "REFERENCES": {
            "reference_1_name": "Mont Blanc",
            "reference_1_description": "Repeated mountain measurement",
            "reference_1_azimuth": 361.5,
            "reference_1_elevation": 4.25,
            "reference_2_name": "Incomplete",
            "reference_2_description": "Missing coordinates",
            "reference_2_azimuth": "",
            "reference_2_elevation": "",
        }
    }

    assert load_fixed_references(settings) == [
        {
            "name": "Mont Blanc",
            "description": "Repeated mountain measurement",
            "azimuth": 1.5,
            "elevation": 4.25,
        }
    ]


def test_load_fixed_references_never_reads_more_than_nine_slots():
    section = {}
    for index in range(1, 11):
        section[f"reference_{index}_name"] = f"Reference {index}"
        section[f"reference_{index}_azimuth"] = index * 10.0
        section[f"reference_{index}_elevation"] = index

    references = load_fixed_references({"REFERENCES": section})

    assert len(references) == 9
    assert references[-1]["name"] == "Reference 9"
