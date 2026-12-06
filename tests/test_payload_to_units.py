"""payload_to_units: validation of the LLM's JSON before anything is stored.

Offline: plain dicts in, dataclasses or ValueError out.
"""

import pytest

from layer2.extractor import payload_to_units
from layer2.models import Claim, Result

PID = "arxiv:2401.00001v1"


def valid_payload():
    return {
        "claims": [{"statement": "  X beats Y  ", "claim_type": "empirical",
                    "confidence": "explicit", "evidence": "Table 2",
                    "section": "Results"}],
        "methods": [{"name": "X", "role": "introduced"}],
        "datasets": [{"name": "ImageNet"}],
        "results": [{"metric": "accuracy", "value": "91.2", "dataset": "ImageNet",
                     "baseline": "  "}],
        "assumptions": [{"statement": "i.i.d. data", "basis": "stated"}],
        "limitations": [{"statement": "only English"}],
    }


def test_valid_payload_builds_every_unit_type():
    units = payload_to_units(valid_payload(), PID)
    assert {k: len(v) for k, v in units.items()} == {
        "claims": 1, "methods": 1, "datasets": 1, "results": 1,
        "assumptions": 1, "limitations": 1}
    claim = units["claims"][0]
    assert isinstance(claim, Claim)
    assert claim.paper_id == PID
    assert claim.statement == "X beats Y"       # whitespace stripped
    assert claim.section == "Results"
    result = units["results"][0]
    assert isinstance(result, Result)
    assert result.baseline is None              # blank optional -> None


def test_missing_lists_are_tolerated():
    units = payload_to_units({"claims": []}, PID)
    assert all(v == [] for v in units.values())


def test_top_level_must_be_an_object():
    with pytest.raises(ValueError, match="top-level JSON must be an object"):
        payload_to_units(["not", "a", "dict"], PID)


def test_wrong_list_type_is_reported():
    with pytest.raises(ValueError, match="'claims' must be a list"):
        payload_to_units({"claims": {"statement": "x"}}, PID)


def test_non_object_entries_are_reported():
    with pytest.raises(ValueError, match="every entry in 'methods' must be an object"):
        payload_to_units({"methods": ["just a string"]}, PID)


def test_enum_values_are_checked():
    payload = {"claims": [{"statement": "s", "claim_type": "anecdotal",
                           "confidence": "explicit"}]}
    with pytest.raises(ValueError, match="claims.claim_type must be one of"):
        payload_to_units(payload, PID)


def test_all_errors_are_reported_at_once():
    # the retry prompt shows the model every problem in one shot
    payload = {
        "claims": [{"statement": "", "claim_type": "bogus", "confidence": "explicit"}],
        "results": [{"metric": "accuracy"}],
        "limitations": [{"statement": 42}],
    }
    with pytest.raises(ValueError) as exc:
        payload_to_units(payload, PID)
    message = str(exc.value)
    assert "claims.statement must be a non-empty string" in message
    assert "claims.claim_type must be one of" in message
    assert "results.value must be a non-empty string" in message
    assert "limitations.statement must be a string" in message
