from crowsnest.sanitize import LAST_APPLIED, sanitize


def test_strips_managed_fields_and_last_applied():
    obj = {
        "metadata": {
            "name": "x",
            "managedFields": [{"manager": "kubectl"}],
            "annotations": {LAST_APPLIED: "{...}", "keep": "me"},
        }
    }
    sanitize(obj, "apps", "Deployment")
    assert "managedFields" not in obj["metadata"]
    assert obj["metadata"]["annotations"] == {"keep": "me"}


def test_drops_empty_annotations():
    obj = {"metadata": {"annotations": {LAST_APPLIED: "{}"}}}
    sanitize(obj, "", "ConfigMap")
    assert "annotations" not in obj["metadata"]


def test_secret_values_redacted_keys_kept():
    obj = {
        "metadata": {"name": "s"},
        "type": "Opaque",
        "data": {"password": "aHVudGVyMg=="},
        "stringData": {"token": "plain"},
    }
    sanitize(obj, "", "Secret")
    assert obj["data"] == {"password": "<redacted>"}
    assert obj["stringData"] == {"token": "<redacted>"}
    assert obj["type"] == "Opaque"


def test_non_secret_data_untouched():
    obj = {"metadata": {}, "data": {"k": "v"}}
    sanitize(obj, "", "ConfigMap")
    assert obj["data"] == {"k": "v"}


def test_env_values_redacted_everywhere_refs_kept():
    container = {
        "name": "app",
        "env": [
            {"name": "DB_PASSWORD", "value": "hunter2"},
            {"name": "TOKEN", "valueFrom": {"secretKeyRef": {"name": "s", "key": "t"}}},
        ],
    }
    cronjob = {
        "metadata": {},
        "spec": {"jobTemplate": {"spec": {"template": {"spec": {"containers": [container]}}}}},
    }
    sanitize(cronjob, "batch", "CronJob")
    env = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["env"]
    assert env[0] == {"name": "DB_PASSWORD", "value": "<redacted>"}
    assert env[1]["valueFrom"]["secretKeyRef"]["name"] == "s"


def test_flux_values_and_substitutions_redacted():
    hr = {"metadata": {}, "spec": {"values": {"password": "x", "replicas": 2}}}
    sanitize(hr, "helm.toolkit.fluxcd.io", "HelmRelease")
    assert hr["spec"]["values"] == {"password": "<redacted>", "replicas": "<redacted>"}

    ks = {"metadata": {}, "spec": {"postBuild": {"substitute": {"API_KEY": "abc"}}}}
    sanitize(ks, "kustomize.toolkit.fluxcd.io", "Kustomization")
    assert ks["spec"]["postBuild"]["substitute"] == {"API_KEY": "<redacted>"}
