from pathlib import Path

import pytest
from pydantic import ValidationError

from crowsnest.config import ScanConfig, load_config, parse_duration


def test_parse_duration():
    assert parse_duration(15) == 15.0
    assert parse_duration("15s") == 15.0
    assert parse_duration("2m") == 120.0
    assert parse_duration("500ms") == 0.5
    with pytest.raises(ValueError):
        parse_duration("soon")


LABELS = {"region": "eu", "environment": "prod", "ecosystem": "shop", "zone": "a", "kind": "eks"}


def _config(**overrides):
    data = {"clusters": [{"name": "a", "kubeconfig": "~/kc/a.yaml"}]}
    data.update(overrides)
    data.setdefault("defaults", {}).setdefault("labels", {})
    data["defaults"]["labels"] = {**LABELS, **data["defaults"]["labels"]}
    return ScanConfig.model_validate(data)


def test_targets_merge_defaults():
    cfg = _config(
        defaults={"timeout": "5s", "labels": {"owner": "platform", "env": "x"}},
        clusters=[
            {"name": "a", "kubeconfig": "~/kc/a.yaml", "labels": {"env": "prod"}},
            {"name": "b", "timeout": "1m"},
        ],
    )
    a, b = cfg.targets()
    assert a.labels == {**LABELS, "owner": "platform", "env": "prod"}
    assert a.timeout == 5.0
    assert a.kubeconfig == Path("~/kc/a.yaml").expanduser()
    assert b.timeout == 60.0
    assert b.kubeconfig is None
    assert [t.name for t in cfg.targets(["b"])] == ["b"]
    with pytest.raises(ValueError, match="unknown clusters"):
        cfg.targets(["zzz"])


def test_duplicate_cluster_names_rejected():
    with pytest.raises(ValidationError, match="duplicate"):
        _config(clusters=[{"name": "a"}, {"name": "a"}])


def test_unknown_preset_and_fields_rejected():
    with pytest.raises(ValidationError, match="unknown presets"):
        _config(presets=["nope"])
    with pytest.raises(ValidationError):
        _config(defaults={"tiemout": "5s"})


def test_resource_selection():
    cfg = _config(
        presets=["core", "flux"],
        resources=[
            {"group": "monitoring.coreos.com", "kind": "ServiceMonitor"},
            {"group": "apps", "kind": "Deployment", "version": "v1"},  # pins a preset entry
        ],
        exclude=[
            {"kind": "ReplicaSet"},
            {"group": "fluxcd.controlplane.io", "kind": "ResourceSet"},
        ],
    )
    specs = {s.key: s for s in cfg.resource_specs()}
    assert ("monitoring.coreos.com", "ServiceMonitor") in specs
    assert specs[("apps", "Deployment")].version == "v1"
    assert ("apps", "ReplicaSet") not in specs
    assert ("fluxcd.controlplane.io", "ResourceSet") not in specs
    assert ("fluxcd.controlplane.io", "FluxInstance") in specs
    assert len(specs) == len(cfg.resource_specs())  # no duplicates


def test_relative_kubeconfig_resolves_against_config_file(tmp_path):
    (tmp_path / "kc").mkdir()
    cfg_file = tmp_path / "crowsnest.yaml"
    cfg_file.write_text("required_labels: []\nclusters:\n  - name: a\n    kubeconfig: kc/a.yaml\n")
    (target,) = load_config(cfg_file).targets()
    assert target.kubeconfig == tmp_path / "kc" / "a.yaml"


def test_example_config_is_valid():
    example = Path(__file__).parent.parent / "crowsnest.example.yaml"
    cfg = load_config(example)
    assert len(cfg.targets()) == 2


def test_required_labels_enforced():
    with pytest.raises(ValidationError, match=r"missing required labels: \['zone', 'kind'\]"):
        ScanConfig.model_validate(
            {
                "defaults": {"labels": {"region": "eu", "environment": "prod"}},
                "clusters": [{"name": "a", "labels": {"ecosystem": "shop"}}],
            }
        )
    # a custom list replaces the default one
    ScanConfig.model_validate(
        {"required_labels": ["team"], "clusters": [{"name": "a", "labels": {"team": "x"}}]}
    )


def test_targets_by_selector():
    from crowsnest.selector import Selector

    cfg = ScanConfig.model_validate(
        {
            "defaults": {"labels": {**LABELS, "region": "EMEA"}},
            "clusters": [
                {"name": "a", "labels": {"environment": "prod"}},
                {"name": "b", "labels": {"environment": "staging"}},
                {"name": "c", "labels": {"environment": "prod", "region": "APAC"}},
            ],
        }
    )
    names = lambda *sel: [t.name for t in cfg.targets(selector=Selector.parse(*sel))]  # noqa: E731
    assert names("region=EMEA") == ["a", "b"]
    assert names("region=EMEA,environment=prod") == ["a"]
    assert names("region=EMEA", "environment=prod") == ["a"]  # repeated -l: AND
    assert names("environment in (prod, staging)") == ["a", "b", "c"]
    assert names("region!=EMEA") == ["c"]
    assert [t.name for t in cfg.targets(["a", "c"], Selector.parse("environment=prod"))] == [
        "a",
        "c",
    ]
    with pytest.raises(ValueError, match="no clusters match"):
        cfg.targets(selector=Selector.parse("region=MARS"))


def test_parallel_default():
    assert _config().defaults.parallel == 8
    assert _config(defaults={"parallel": 3}).defaults.parallel == 3
    with pytest.raises(ValidationError):
        _config(defaults={"parallel": 0})
