import pytest

from crowsnest.selector import Selector

LABELS = {"region": "EMEA", "environment": "prod", "kind": "eks", "tier": "1"}


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("region=EMEA", True),
        ("region==EMEA", True),
        ("region=APAC", False),
        ("region!=APAC", True),
        ("missing!=x", True),
        ("environment in (prod,staging)", True),
        ("environment in (dev)", False),
        ("kind notin (kind, k3s)", True),
        ("missing notin (x)", True),
        ("tier", True),
        ("!tier", False),
        ("!missing", True),
        ("region=EMEA,environment=prod", True),
        ("region=EMEA,environment in (dev,staging)", False),
        ("", True),
    ],
)
def test_matches(expr, expected):
    assert Selector.parse(expr).matches(LABELS) is expected


@pytest.mark.parametrize("bad", ["region=EM EA", "=x", "region in prod", "a b"])
def test_invalid(bad):
    with pytest.raises(ValueError, match="invalid label selector"):
        Selector.parse(bad)


def test_str_and_bool():
    s = Selector.parse("region=EMEA", "environment in (prod,staging)")
    assert str(s) == "region=EMEA,environment in (prod,staging)"
    assert s and not Selector.parse()
