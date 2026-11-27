"""Instant Cycle 5 / D7: the prepared Azure Container Apps configuration for the scheduler and the
separate maintenance jobs (deploy/azure/). Static checks only: nothing is deployed, and Azure's
own validation (`az deployment group what-if`) needs a subscription and is not run here."""

import json
import re
from datetime import timedelta
from pathlib import Path

import pytest

from app.core.config import Settings
from app.payments import ops as payment_ops
from app.scheduler import runner

ROOT = Path(__file__).resolve().parents[1]
AZURE = ROOT / "deploy" / "azure"
SCHEDULER = AZURE / "scheduler" / "scheduler.containerapp.json"
EXAMPLE = AZURE / "scheduler" / "scheduler.parameters.example.json"
JOBS = AZURE / "maintenance" / "maintenance.jobs.json"
README = AZURE / "README_scheduler.md"

SECRET_NAMES = ("DATABASE_URL", "PASSWORD", "SECRET", "PEPPER", "KEY", "TOKEN", "CONNECTION")


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _strings(node):
    if isinstance(node, dict):
        for k, v in node.items():
            yield k
            yield from _strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from _strings(v)
    elif isinstance(node, str):
        yield node


@pytest.fixture(scope="module")
def scheduler() -> dict:
    return _load(SCHEDULER)


@pytest.fixture(scope="module")
def app_resource(scheduler) -> dict:
    (resource,) = scheduler["resources"]
    return resource


@pytest.fixture(scope="module")
def jobs() -> dict:
    return _load(JOBS)


def test_one_scheduler_app(scheduler, app_resource):
    assert len(scheduler["resources"]) == 1
    assert app_resource["type"] == "Microsoft.App/containerApps"
    assert app_resource["properties"]["configuration"]["activeRevisionsMode"] == "Single"
    (container,) = app_resource["properties"]["template"]["containers"]
    assert container["command"] == ["python", "-m", "app.scheduler"]
    assert container["args"] == ["run"]


def test_exactly_one_replica(app_resource):
    scale = app_resource["properties"]["template"]["scale"]
    assert scale["minReplicas"] == 1
    assert scale["maxReplicas"] == 1
    assert scale["rules"] == []


def test_no_ingress(app_resource):
    configuration = app_resource["properties"]["configuration"]
    assert "ingress" not in configuration
    assert "ingress" not in json.dumps(app_resource).lower()
    (container,) = app_resource["properties"]["template"]["containers"]
    assert "probes" not in container


def test_flag_off_deploys_nothing(scheduler, app_resource):
    flag = scheduler["parameters"]["instantSchedulerEnabled"]
    assert flag["defaultValue"] == "false"
    assert app_resource["condition"] == "[equals(parameters('instantSchedulerEnabled'), 'true')]"
    # The process refuses to run with the flag off (exit 2) — the reason the app is not created then.
    assert runner.EXIT_DISABLED == 2


# --- A minimal evaluator for the ARM expressions the scheduler's env uses (Cycle 5 / D7 clarification) ---


_TOKEN = re.compile(r"\s*(?:(?P<str>'(?:[^']|'')*')|(?P<num>\d+)|(?P<id>[A-Za-z_]\w*)|(?P<p>[(),.\[\]]))")


def _tokens(text: str) -> list[tuple[str, str]]:
    out, pos = [], 0
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        assert m, f"cannot tokenize at {text[pos:]!r}"
        kind = m.lastgroup
        out.append((kind, m.group(kind)))
        pos = m.end()
        while pos < len(text) and text[pos].isspace():
            pos += 1
    return out


def _parse(tokens: list[tuple[str, str]], i: int = 0):  # type: ignore[no-untyped-def]
    kind, value = tokens[i]
    if kind == "str":
        node, i = ("lit", value[1:-1].replace("''", "'")), i + 1
    elif kind == "num":
        node, i = ("lit", int(value)), i + 1
    else:
        assert kind == "id" and tokens[i + 1] == ("p", "("), tokens[i:]
        args, i = [], i + 2
        while tokens[i] != ("p", ")"):
            arg, i = _parse(tokens, i)
            args.append(arg)
            if tokens[i] == ("p", ","):
                i += 1
        node, i = ("call", value, args), i + 1
    while i < len(tokens) and tokens[i] in (("p", "."), ("p", "[")):
        if tokens[i] == ("p", "."):
            node, i = ("prop", node, tokens[i + 1][1]), i + 2
        else:
            index, i = _parse(tokens, i + 1)
            assert tokens[i] == ("p", "]")
            node, i = ("index", node, index), i + 1
    return node, i


class _Arm:
    """Evaluates `[...]` expressions with the given parameter values (defaults from the template)."""

    def __init__(self, template: dict, params: dict) -> None:
        self.template = template
        self.params = {k: v.get("defaultValue") for k, v in template["parameters"].items()} | params

    def value(self, raw, lambdas=None, copy=None):  # type: ignore[no-untyped-def]
        if isinstance(raw, str) and raw.startswith("[") and raw.endswith("]"):
            node, end = _parse(_tokens(raw[1:-1]))
            return self.eval(node, lambdas or {}, copy or {})
        if isinstance(raw, dict):
            return {k: self.value(v, lambdas, copy) for k, v in raw.items()}
        if isinstance(raw, list):
            return [self.value(v, lambdas, copy) for v in raw]
        return raw

    def variable(self, name: str):  # type: ignore[no-untyped-def]
        variables = self.template["variables"]
        for loop in variables.get("copy", []):
            if loop["name"] == name:
                count = self.value(loop["count"])
                return [self.value(loop["input"], copy={name: i}) for i in range(count)]
        return self.value(variables[name])

    def eval(self, node, lambdas, copy):  # type: ignore[no-untyped-def]
        kind = node[0]
        if kind == "lit":
            return node[1]
        if kind == "prop":
            return self.eval(node[1], lambdas, copy)[node[2]]
        if kind == "index":
            return self.eval(node[1], lambdas, copy)[self.eval(node[2], lambdas, copy)]
        _, name, args = node
        if name == "lambda":
            var = self.eval(args[0], lambdas, copy)
            return lambda x: self.eval(args[1], {**lambdas, var: x}, copy)
        ev = [self.eval(a, lambdas, copy) for a in args]
        functions = {
            "parameters": lambda n: self.params[n], "variables": self.variable,
            "lambdaVariables": lambda n: lambdas[n], "copyIndex": lambda n: copy[n],
            "concat": lambda *xs: [y for x in xs for y in x] if isinstance(xs[0], list) else "".join(xs),
            "filter": lambda xs, f: [x for x in xs if f(x)], "not": lambda x: not x,
            "equals": lambda a, b: a == b, "toUpper": lambda s: s.upper(), "empty": lambda x: len(x) == 0,
            "length": len,
            "createArray": lambda *xs: list(xs), "if": lambda c, a, b: a if c else b,
            "createObject": lambda *kv: dict(zip(kv[::2], kv[1::2], strict=True)),
        }
        return functions[name](*ev)


def _container_env(scheduler: dict, **params) -> list[dict]:  # type: ignore[no-untyped-def]
    arm = _Arm(scheduler, {"keyVaultSecrets": [
        {"env": "DATABASE_URL", "secret": "database-url",
         "keyVaultUrl": "https://example.vault.azure.net/secrets/database-url"}]} | params)
    (resource,) = scheduler["resources"]
    return arm.value(resource["properties"]["template"]["containers"][0]["env"])


def _flag_entries(env: list[dict]) -> list[dict]:
    return [e for e in env if e["name"].upper() == "INSTANT_SCHEDULER_ENABLED"]


def test_a_deployed_scheduler_always_starts_with_the_flag_on(scheduler):
    """However the API's settings are copied in, the container gets exactly one flag entry: true."""
    for settings in (
        [],
        [{"name": "INSTANT_SCHEDULER_ENABLED", "value": "false"}],
        [{"name": "instant_scheduler_enabled", "value": "false"}],  # settings are case-insensitive
        [{"name": "Instant_Scheduler_Enabled", "value": "0"}, {"name": "INSTANT_SCHEDULER_ENABLED", "value": "no"}],
    ):
        env = _container_env(scheduler, settings=[{"name": "APP_ENV", "value": "test"}, *settings,
                                                  {"name": "LOG_LEVEL", "value": "INFO"}])
        assert _flag_entries(env) == [{"name": "INSTANT_SCHEDULER_ENABLED", "value": "true"}], settings
        names = [e["name"] for e in env]
        assert names[:2] == ["APP_ENV", "LOG_LEVEL"]  # every other setting is kept, in order
        assert {"name": "DATABASE_URL", "secretRef": "database-url"} in env


def test_a_key_vault_entry_cannot_switch_the_flag_off(scheduler):
    env = _container_env(scheduler, keyVaultSecrets=[
        {"env": "DATABASE_URL", "secret": "database-url", "keyVaultUrl": "https://v.vault.azure.net/secrets/db"},
        {"env": "INSTANT_SCHEDULER_ENABLED", "secret": "flag", "keyVaultUrl": "https://v.vault.azure.net/secrets/f"},
    ])
    assert _flag_entries(env) == [{"name": "INSTANT_SCHEDULER_ENABLED", "value": "true"}]


def test_the_fcm_file_is_added_only_when_configured(scheduler):
    assert not [e for e in _container_env(scheduler) if e["name"] == "FCM_CREDENTIALS_FILE"]
    env = _container_env(scheduler, fcmCredentialsKeyVaultUrl="https://v.vault.azure.net/secrets/fcm")
    assert {"name": "FCM_CREDENTIALS_FILE", "value": "/mnt/fcm/fcm-service-account.json"} in env


def test_the_evaluated_env_enables_the_process(scheduler, monkeypatch):
    """The env the template produces, read by the real Settings: the scheduler is enabled, so `run` never
    takes its exit-2 path (which a min-1 app would turn into a restart loop)."""
    assert Settings.model_config.get("case_sensitive", False) is False  # hence the case-insensitive filter
    env = _container_env(scheduler, settings=[{"name": "INSTANT_SCHEDULER_ENABLED", "value": "false"}])
    for entry in env:
        monkeypatch.setenv(entry["name"], entry.get("value", "postgresql+psycopg://u:p@127.0.0.1:1/x"))
    monkeypatch.setenv("APP_ENV", "test")
    assert Settings(_env_file=None).instant_scheduler_enabled is True  # type: ignore[call-arg]


def test_main_exits_2_only_when_the_flag_is_off(monkeypatch):
    """The exit-2 path the template rules out: `run` with the flag off does nothing and exits 2."""
    from tests.conftest import make_settings

    monkeypatch.setattr("app.core.config.get_settings", lambda: make_settings(instant_scheduler_enabled=False))
    assert runner.main(["run", "--once"]) == runner.EXIT_DISABLED


def test_turning_off_is_documented_as_delete_not_flag_false():
    text = README.read_text(encoding="utf-8")
    assert "does **not** remove an existing app" in text
    assert "Do **not** set the flag to false on the app" in text


def test_intervals_unchanged():
    """No SCHEDULER_* override anywhere: the code defaults stay (60/60/30/60 s)."""
    for path in (SCHEDULER, EXAMPLE, JOBS):
        # Any SCHEDULER_<NAME> variable (the descriptions' "SCHEDULER_*" wording aside).
        assert not re.search(r"(?<!INSTANT_)SCHEDULER_[A-Z]", path.read_text(encoding="utf-8")), path
    fields = Settings.model_fields
    assert fields["scheduler_dispatch_interval_seconds"].default == 60
    assert fields["scheduler_offer_expiry_interval_seconds"].default == 60
    assert fields["scheduler_deliver_interval_seconds"].default == 30
    assert fields["scheduler_escalation_interval_seconds"].default == 60


def test_crash_lease_stays_15_minutes_and_shutdown_waits_for_the_task(app_resource):
    assert runner.LEASE_MARGIN == timedelta(minutes=10)
    source = (ROOT / "app" / "scheduler" / "runner.py").read_text(encoding="utf-8")
    budgets = re.findall(r"max_minutes=(\d+)", source)
    assert budgets and set(budgets) == {"5"}  # 5 min budget + 10 min margin = 15 min lease
    grace = app_resource["properties"]["template"]["terminationGracePeriodSeconds"]
    assert 5 * 60 < grace <= 600  # SIGTERM finishes the current task; Azure's maximum is 600 s


def test_secrets_are_key_vault_references_only(scheduler, jobs):
    for template in (scheduler, jobs):
        kv = template["parameters"]["keyVaultSecrets"]
        assert "defaultValue" not in kv and kv["minLength"] == 1
        secrets = template["variables"]["copy"][0]
        assert secrets["name"] == "kvSecrets"
        assert set(secrets["input"]) == {"name", "keyVaultUrl", "identity"}
        assert "value" not in json.dumps(secrets)
    secrets_expr = next(iter(_strings(scheduler["resources"][0]["properties"]["configuration"]["secrets"])))
    assert "'keyVaultUrl'" in secrets_expr and "'value'" not in secrets_expr


def test_fcm_credentials_are_a_mounted_secret_file(app_resource):
    template = app_resource["properties"]["template"]
    assert "'storageType', 'Secret'" in template["volumes"]
    assert "'FCM_CREDENTIALS_FILE'" in template["containers"][0]["env"]


def test_no_secret_values_anywhere():
    for path in (SCHEDULER, EXAMPLE, JOBS):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"postgres(ql)?(\+\w+)?://", text), path
        assert "BEGIN PRIVATE KEY" not in text and "private_key" not in text
        assert not re.search(r"\brzp_(live|test)_", text)
    example = _load(EXAMPLE)["parameters"]
    for setting in example["settings"]["value"]:
        assert not any(word in setting["name"].upper() for word in SECRET_NAMES), setting
        assert setting["name"] != "INSTANT_SCHEDULER_ENABLED"
    for ref in example["keyVaultSecrets"]["value"]:
        assert set(ref) == {"env", "secret", "keyVaultUrl"}
        assert ref["keyVaultUrl"].startswith("https://") and ".vault.azure.net/secrets/" in ref["keyVaultUrl"]
    assert example["instantSchedulerEnabled"]["value"] == "false"


def test_registry_and_identity_without_passwords(app_resource, jobs):
    for resource in [app_resource, *jobs["resources"]]:
        assert resource["identity"]["type"] == "UserAssigned"
        text = json.dumps(resource)
        assert "passwordSecretRef" not in text and "adminUser" not in text


def test_example_parameters_cover_every_required_parameter(scheduler):
    example = _load(EXAMPLE)["parameters"]
    required = {name for name, p in scheduler["parameters"].items() if "defaultValue" not in p}
    assert required <= set(example)
    assert set(example) <= set(scheduler["parameters"])


def _job(jobs: dict, suffix: str) -> dict:
    (job,) = [r for r in jobs["resources"] if r["name"].endswith(f"-{suffix}')]")]
    return job


def test_maintenance_tasks_are_separate_scheduled_jobs(jobs, app_resource):
    assert {r["type"] for r in jobs["resources"]} == {"Microsoft.App/jobs"}
    assert len(jobs["resources"]) == 3
    for job in jobs["resources"]:
        configuration = job["properties"]["configuration"]
        assert configuration["triggerType"] == "Schedule"
        assert configuration["scheduleTriggerConfig"]["parallelism"] == 1
        assert configuration["scheduleTriggerConfig"]["replicaCompletionCount"] == 1
        assert configuration["replicaRetryLimit"] == 0
        assert "ingress" not in configuration
    # None of them runs inside the scheduler app.
    assert "app.evidence.ops" not in json.dumps(app_resource)
    assert "app.payments.ops" not in json.dumps(app_resource)


@pytest.mark.parametrize(("suffix", "cron", "args", "timeout", "budget_minutes"), [
    ("evidence-cleanup-raw", "0 * * * *",
     ["cleanup-raw", "--confirm", "--batch", "500", "--max-minutes", "15"], 1800, 15),
    ("evidence-integrity-check", "30 21 * * *",
     ["integrity-check", "--resume", "--limit", "5000", "--max-minutes", "30"], 3600, 30),
])
def test_evidence_jobs_match_phase_2_7(jobs, suffix, cron, args, timeout, budget_minutes):
    job = _job(jobs, suffix)
    assert job["condition"] == "[parameters('deployEvidenceJobs')]"
    configuration = job["properties"]["configuration"]
    assert configuration["scheduleTriggerConfig"]["cronExpression"] == cron
    assert configuration["replicaTimeout"] == timeout
    assert timeout > (budget_minutes + 10) * 60
    (container,) = job["properties"]["template"]["containers"]
    assert container["command"] == ["python", "-m", "app.evidence.ops"]
    assert container["args"] == args


def test_expire_unpaid_is_off_by_default_and_its_cadence_is_a_parameter(jobs):
    assert jobs["parameters"]["deployEvidenceJobs"]["defaultValue"] is False
    assert jobs["parameters"]["deployExpireUnpaid"]["defaultValue"] is False
    assert jobs["parameters"]["expireUnpaidCron"]["defaultValue"] == "* * * * *"
    job = _job(jobs, "payments-expire-unpaid")
    assert job["condition"] == "[parameters('deployExpireUnpaid')]"
    configuration = job["properties"]["configuration"]
    assert configuration["scheduleTriggerConfig"]["cronExpression"] == "[parameters('expireUnpaidCron')]"
    assert payment_ops.LEASE_MARGIN == timedelta(minutes=10)
    assert configuration["replicaTimeout"] >= (5 + 10) * 60
    (container,) = job["properties"]["template"]["containers"]
    assert container["command"] == ["python", "-m", "app.payments.ops"]
    # Cycle 5 / D7 clarification: a normal concurrency skip exits 0; an overdue lease still exits 3.
    assert container["args"] == ["expire-unpaid", "--batch", "200", "--max-minutes", "5", "--in-progress-skip-ok"]
    assert jobs["parameters"]["expireUnpaidCron"]["defaultValue"] == "* * * * *"  # every minute, confirmed


def test_the_job_commands_exist():
    from app.evidence import ops as evidence_ops

    for module, command in ((evidence_ops, "cleanup-raw"), (evidence_ops, "integrity-check"),
                            (payment_ops, "expire-unpaid")):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert f'"{command}"' in source, (module.__name__, command)
    for flag in ("--confirm", "--batch", "--max-minutes"):
        assert flag in Path(evidence_ops.__file__).read_text(encoding="utf-8")


def test_expressions_are_balanced():
    for path in (SCHEDULER, JOBS):
        for s in _strings(_load(path)):
            if s.startswith("[") and s.endswith("]"):
                body = re.sub(r"'[^']*'", "''", s[1:-1])
                depth = 0
                for ch in body:
                    depth += {"(": 1, ")": -1}.get(ch, 0)
                    assert depth >= 0, s
                assert depth == 0, s


def test_readme_says_prepared_only_and_lists_no_executed_command():
    text = README.read_text(encoding="utf-8")
    assert "**Prepared only.**" in text
    assert "NOT run" in text
