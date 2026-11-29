"""Exact comparison policy (no database needed). Each case is a changed or undecidable answer that must never count as equivalent."""
import sys
from decimal import Decimal as D
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from qcp_demo.compare import compare, exact_value, order_info, UnsupportedValue  # noqa: E402
from rq2_pipeline.verification import OutputSignature as Sig  # noqa: E402

INT = Sig(("a",), (23,))


def status(sql, a, b, sa=INT, sb=INT, **kw):
    return compare(sql, sa, a, sb, b, **kw)["status"]


def test_identical_results_are_equivalent():
    assert status("select a from t", [(1,), (2,)], [(2,), (1,)]) == "EQUIVALENT_ON_SNAPSHOT"      # no ORDER BY: multiset
    assert status("select a from t order by a", [(1,), (2,)], [(1,), (2,)]) == "EQUIVALENT_ON_SNAPSHOT"


@pytest.mark.parametrize("sql,a,b", [
    ("select a from t order by a", [(1,), (2,)], [(2,), (1,)]),                 # required order reversed
    ("select a from t order by a limit 1", [(1,)], [(2,)]),                     # changed top-k membership
    ("select a from t", [(1.0000000001,)], [(1.0000000002,)]),                  # tiny float difference: no rounding
    ("select a from t", [(D("123456789012345678901234567890"),)], [(D("123456789012345678901234567891"),)]),  # beyond decimal context
    ("select a from t", [(1,), (1,)], [(1,)]),                                  # duplicate counts
    ("select a from t", [(None,)], [(0,)]),                                     # NULL versus zero
    ("select a from t", [(1,)], [(1,), (1,)]),
])
def test_changed_answers_are_not_equivalent(sql, a, b):
    assert status(sql, a, b) == "NOT_EQUIVALENT"


def test_output_names_are_case_sensitive_and_types_are_checked():
    assert status("select a from t", [(1,)], [(1,)], INT, Sig(("A",), (23,))) == "NOT_EQUIVALENT"     # "A" is not a
    assert status("select a from t", [(1,)], [(1,)], INT, Sig(("a",), (20,))) == "NOT_EQUIVALENT"     # int4 versus int8
    assert status("select a from t", [(1,)], [(1,)], INT, Sig(("a", "b"), (23, 23))) == "NOT_EQUIVALENT"


def test_limit_without_order_is_undecidable():
    assert status("select a from t limit 3", [(1,)], [(1,)]) == "INCONCLUSIVE"
    assert status("select a from t fetch first 3 rows only", [(1,)], [(1,)]) == "INCONCLUSIVE"
    assert status("select a from t order by a limit 3", [(1,)], [(1,)]) == "EQUIVALENT_ON_SNAPSHOT"


def test_truncated_results_are_undecided():
    assert status("select a from t", [(1,)], [(1,)], truncated=True) == "INCONCLUSIVE"


def test_arrays_json_nan_are_handled_exactly_or_refused():
    assert status("select a from t", [([1, 2],)], [([1, 2],)]) == "EQUIVALENT_ON_SNAPSHOT"
    assert status("select a from t", [([1, 2],)], [([2, 1],)]) == "NOT_EQUIVALENT"
    assert status("select a from t", [({"k": [1]},)], [({"k": [1]},)]) == "EQUIVALENT_ON_SNAPSHOT"
    assert status("select a from t", [(float("nan"),)], [(float("nan"),)]) == "EQUIVALENT_ON_SNAPSHOT"
    with pytest.raises(UnsupportedValue):
        exact_value(object())
    assert status("select a from t", [(object(),)], [(object(),)]) == "INCONCLUSIVE"   # unsupported type: fail closed


def test_order_by_detection_is_top_level_only():
    assert order_info("select a from t order by a") == (True, False)
    assert order_info("select a from (select a from t order by a limit 5) s") == (False, False)   # inside parentheses
    assert order_info("with x as (select 1 order by 1) select * from x") == (False, False)
    assert order_info("select a from t union select a from u order by a limit 2") == (True, True)
