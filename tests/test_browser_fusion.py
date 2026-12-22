"""OCR/DOM/source fusion, ambiguity, irreversible-click rules and grid cells (app/services/browser/fusion.py)."""


from __future__ import annotations

import pytest

from app.services.browser import fusion


def el(i, kind, text, box, **extra):
    base = {"id": i, "dom": i - 1, "kind": kind, "text": text, "label": "", "placeholder": "", "name": "",
            "id_attr": "", "href": None, "action_url": None, "box": box, "visible": True, "in_viewport": True,
            "covered": False, "disabled": False, "sources": ["dom", "source"], "line": 10}
    base.update(extra)
    return base


def ocr(text, box, conf=0.95, level="line"):
    return {"text": text, "box": box, "conf": conf, "level": level, "engines": ["rapidocr"]}


def test_text_similarity_for_ui_labels():
    assert fusion.text_similarity("Create repository", "Create repository") == 1.0
    assert fusion.text_similarity("create repository", "Create repository →") == 1.0  # punctuation ignored
    assert fusion.text_similarity("New", "New repository") > 0.7
    assert fusion.text_similarity("Create repository", "Import repository") < 0.75
    assert fusion.text_similarity("x", "Close dialog") == 0.0
    assert fusion.text_similarity("", "anything") == 0.0


def test_geometry():
    assert fusion.iou([0, 0, 10, 10], [0, 0, 10, 10]) == 1.0
    assert fusion.iou([0, 0, 10, 10], [20, 20, 5, 5]) == 0.0
    assert 0.1 < fusion.iou([0, 0, 10, 10], [5, 5, 10, 10]) < 0.2
    assert fusion.inside_ratio([2, 2, 4, 4], [0, 0, 10, 10]) == 1.0
    assert fusion.center([10, 20, 30, 40]) == (25, 40)
    assert fusion.quad_to_box([[15, 28], [213, 30], [212, 69], [15, 66]]) == [15, 28, 198, 41]


def test_dom_and_ocr_agree_wins_with_high_confidence():
    elements = [el(1, "link", "New repository", [20, 100, 140, 24]),
                el(2, "button", "New", [600, 100, 60, 24]),
                el(3, "link", "Import repository", [20, 140, 150, 24])]
    boxes = [ocr("New repository", [24, 104, 130, 16]), ocr("New", [606, 104, 40, 16]),
             ocr("Import repository", [24, 144, 140, 16])]
    cands = fusion.fuse("New repository", elements, boxes)
    best = cands[0]
    assert best.element_id == 1 and best.agree
    assert "ocr" in best.sources and best.evidence["ocr"]["text"] == "New repository"
    assert fusion.confidence(best) >= 0.9
    assert not fusion.is_ambiguous(cands)
    assert "DOM+OCR agree" in fusion.describe(best)
    assert best.public()["grid_cell"] == fusion.cell_of(*best.point)


def test_ocr_only_candidate_for_canvas_text():
    elements = [el(1, "link", "Home", [10, 10, 50, 20])]
    boxes = [ocr("Create repository", [400, 500, 160, 20], conf=0.9)]
    cands = fusion.fuse("Create repository", elements, boxes)
    assert cands and cands[0].element_id is None and cands[0].sources == ["ocr"]
    assert cands[0].point == (480, 510)
    assert "OCR only" in fusion.describe(cands[0])


def test_hidden_and_covered_elements_rank_lower():
    elements = [el(1, "button", "Save", [10, 10, 60, 20], visible=False, in_viewport=False),
                el(2, "button", "Save", [100, 10, 60, 20], covered=True),
                el(3, "button", "Save", [200, 10, 60, 20])]
    cands = fusion.fuse("Save", elements, [])
    assert [c.element_id for c in cands] == [3, 2, 1]


def test_purpose_type_prefers_fields():
    elements = [el(1, "button", "Repository name", [10, 10, 100, 20]),
                el(2, "field", "", [10, 40, 300, 30], placeholder="Repository name")]
    cands = fusion.fuse("Repository name", elements, [], purpose="type")
    assert cands[0].element_id == 2


def test_ambiguity_triggers_when_candidates_are_close_or_weak():
    elements = [el(1, "button", "Delete", [10, 10, 60, 20]), el(2, "button", "Delete", [10, 60, 60, 20])]
    cands = fusion.fuse("Delete", elements, [])
    assert fusion.is_ambiguous(cands)
    weak = fusion.fuse("Repository settings page", [el(1, "link", "Settings", [0, 0, 10, 10])], [])
    assert not weak or fusion.is_ambiguous(weak)
    assert not fusion.is_ambiguous([])


def test_source_only_items_keep_their_link():
    elements = [el(7, "link", "Archived projects", None, visible=False, in_viewport=False, dom=None,
                   sources=["source"], href="https://example.com/archive")]
    cands = fusion.fuse("Archived projects", elements, [])
    assert cands[0].href == "https://example.com/archive" and cands[0].point is None


@pytest.mark.parametrize("text,expected", [
    ("Create repository", "creates a repository"),
    ("Commit changes", "commits changes"),
    ("Delete this repository", "deletes something"),
    ("Close account", "deletes something"),
    ("Buy now", "spends money"),
    ("Place your order", "spends money"),
    ("Send", "sends or publishes something"),
    ("Sign up", "creates an account"),
])
def test_irreversible_clicks(text, expected):
    verdict = fusion.irreversible_reason(text)
    assert verdict is not None and verdict[0] == expected


@pytest.mark.parametrize("text", ["Accept all cookies", "Sign in to comment", "Search", "Next", "New repository",
                                  "uploading an existing file", "Cancel", ""])
def test_harmless_clicks(text):
    assert fusion.irreversible_reason(text) is None


def test_destructive_form_without_text_is_flagged():
    verdict = fusion.irreversible_reason("", kind="submit", form_action="https://shop/checkout/pay", form_method="post")
    assert verdict and verdict[1] == "high"


def test_grid_cells_round_trip():
    assert fusion.col_name(0) == "A" and fusion.col_name(25) == "Z" and fusion.col_name(26) == "AA"
    assert fusion.cell_of(100, 450) == "C12"
    assert fusion.cell_center("C12") == (100, 460)
    assert fusion.cell_of(*fusion.cell_center("AB7")) == "AB7"
    with pytest.raises(ValueError):
        fusion.cell_center("12C")


def test_descriptor_words_do_not_hide_the_label_regression():
    """'History section link' must pick the off-screen TOC link 'History', not a visible 'Kyoto Station' link
    (found live on Wikipedia: descriptor words dragged the right match below the ambiguity floor)."""
    from app.services.browser import fusion

    elements = [
        {"id": 1, "kind": "link", "text": "Kyoto Station", "box": [887, 621, 84, 16], "visible": True,
         "in_viewport": True, "sources": ["dom", "source"]},
        {"id": 2, "kind": "link", "text": "History", "box": [20, 1400, 60, 16], "visible": True,
         "in_viewport": False, "sources": ["dom", "source"], "href": "#History"},
        {"id": 3, "kind": "link", "text": "Historic Monuments of Ancient Kyoto", "box": [300, 500, 240, 16],
         "visible": True, "in_viewport": True, "sources": ["dom"]},
    ]
    cands = fusion.fuse("History section link", elements, [])
    assert cands[0].element_id == 2
    assert fusion.is_ambiguous(cands) is False  # near-exact unique label: no need to ask vision
    core, hints = fusion.clean_target("Click the Create repository button")
    assert core == "create repository" and "button" in hints


def test_exact_label_beats_partial_when_both_hit_the_cap_regression():
    """Live Wikipedia case: 'History' (TOC link) must beat 'View history' even though both score very high."""
    from app.services.browser import fusion

    elements = [
        {"id": 12, "kind": "link", "text": "View history", "box": [877, 130, 75, 32], "visible": True,
         "in_viewport": True, "sources": ["dom", "source"]},
        {"id": 22, "kind": "link", "text": "History", "box": [60, 228, 164, 28], "visible": True,
         "in_viewport": True, "sources": ["dom", "source"], "href": "#History"},
    ]
    ocr = [{"text": "View history", "box": [880, 135, 70, 20], "conf": 0.95},
           {"text": "History", "box": [62, 232, 60, 20], "conf": 0.95}]
    cands = fusion.fuse("History section link", elements, ocr)
    assert cands[0].element_id == 22
    assert cands[0].public()["score"] <= 1.0


def test_char_overlap_and_word_boxes_cannot_fake_a_match_regression():
    """Live Wikipedia: 'JSTOR' scored 0.6 for 'history' (shared letters) and the OCR word box 'history' inside
    'View history' faked an exact match - together they made vision pick JSTOR."""
    from app.services.browser import fusion

    assert fusion.text_similarity("history", "JSTOR") < 0.4
    elements = [
        {"id": 12, "kind": "link", "text": "View history", "box": [877, 130, 75, 32], "visible": True,
         "in_viewport": True, "sources": ["dom", "source"]},
        {"id": 22, "kind": "link", "text": "History", "box": [60, 228, 164, 28], "visible": True,
         "in_viewport": True, "sources": ["dom"]},
        {"id": 42, "kind": "link", "text": "JSTOR", "box": [800, 363, 44, 15], "visible": True,
         "in_viewport": True, "sources": ["dom", "source"]},
    ]
    ocr = [{"text": "View", "box": [880, 135, 30, 20], "conf": 1.0},
           {"text": "history", "box": [912, 135, 40, 20], "conf": 1.0},
           {"text": "History", "box": [62, 232, 60, 20], "conf": 1.0},
           {"text": "JSTOR", "box": [801, 364, 40, 13], "conf": 1.0}]
    cands = fusion.fuse("History section link", elements, ocr)
    assert cands[0].element_id == 22
    assert all(c.element_id != 42 for c in cands)  # JSTOR is not even a candidate
    assert fusion.is_ambiguous(cands) is False


def test_hidden_duplicate_label_is_not_ambiguous():
    from app.services.browser import fusion

    elements = [
        {"id": 22, "kind": "link", "text": "History", "box": [60, 228, 164, 28], "visible": True, "in_viewport": True,
         "sources": ["dom"]},
        {"id": 602, "kind": "link", "text": "2 History", "box": None, "visible": False, "in_viewport": False,
         "sources": ["source"]},
    ]
    cands = fusion.fuse("History section link", elements, [])
    assert cands[0].element_id == 22 and fusion.is_ambiguous(cands) is False
