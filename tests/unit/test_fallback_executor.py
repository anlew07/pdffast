from pathlib import Path
import json
import sys

import pytest

from pdffast.providers.base import ProviderPreflight, ProviderTask, RawProviderResult
from pdffast.fallback.executor import execute_provider_plan
from pdffast.fallback.router import CapabilityPlan


def _canonical(task_id: str, provider: str, text: str, status: str = "SUCCESS"):
    availability = "AVAILABLE" if status == "SUCCESS" else "NOT_EMITTED"
    return {
        "task_id": task_id,
        "provider": {"name": provider},
        "status": status,
        "text": {"availability": availability, "content": text},
        "tables": {"availability": "NOT_EMITTED", "items": []},
        "formulas": {"availability": "NOT_EMITTED", "items": []},
        "reading_blocks": {"availability": "NOT_EMITTED", "items": []},
        "relations": {"availability": "NOT_EMITTED", "items": []},
    }


class FakeProvider:
    def __init__(self, name: str, outputs: dict[str, dict | Exception]):
        self.name = name
        self.outputs = outputs
        self.initialized = 0
        self.closed = 0
        self.calls: list[str] = []

    def preflight(self) -> ProviderPreflight:
        return ProviderPreflight(provider=self.name, available=True)

    def initialize(self) -> None:
        self.initialized += 1

    def execute(self, task: ProviderTask) -> RawProviderResult:
        self.calls.append(task.task_id)
        output = self.outputs[task.task_id]
        if isinstance(output, Exception):
            raise output
        return RawProviderResult(
            provider=self.name,
            task_id=task.task_id,
            status="SUCCEEDED",
            payload=output,
        )

    def close(self) -> None:
        self.closed += 1


class FakeRegistry:
    def __init__(self, providers: dict[str, FakeProvider]):
        self.providers = providers

    def create(self, name: str, config: dict):
        return self.providers[name]


def _task(task_id: str, chain: list[str], *, terminal: bool = False) -> dict:
    task = {
        "task_id": task_id,
        "task_type": "REGION_FALLBACK",
        "page_number": 1,
        "source_id": f"source-{task_id}",
        "capability_route": "REGION_MULTIMODAL_PARSE",
        "input_image": f"{task_id}.png",
        "provider_chain": [{"provider": name} for name in chain],
        "output_contract": {
            "required": ["text"],
            "empty_text_requires_warning": True,
        },
    }
    if terminal:
        task["terminal_fallback"] = {"action": "PRESERVE_SOURCE_REGION_UNRESOLVED"}
    return task


@pytest.mark.parametrize("engine", ["indra", "mineru"])
def test_worker_imports_once_for_two_tasks_but_deployment_can_probe_separately(tmp_path, engine):
    from pdffast.fallback.policy import ProviderExecutionPlan
    from pdffast.providers.indra import IndraProvider
    from pdffast.providers.mineru import MinerUProvider
    from pdffast.providers.registry import ProviderRegistry

    name = f"{engine}_local"
    kind = f"{engine}_worker"
    provider_type = IndraProvider if engine == "indra" else MinerUProvider
    config = {"python_executable": sys.executable, "kind": kind, "runtime_enabled": True}
    launches = tmp_path / "imports"
    record_import = (
        "import os\n"
        f"with open({str(launches)!r}, 'a') as f: print(os.getpid(), file=f)\n"
    )
    worker_file = tmp_path / "worker.py"
    worker_file.write_text(record_import + """
import json, sys
from pathlib import Path
print(json.dumps({"status": "READY"}))
for line in sys.stdin:
    cmd = json.loads(line)
    if cmd["op"] == "close":
        print(json.dumps({"status": "BYE"}))
        break
    out = Path(__file__).with_name(cmd["task_id"] + ".md")
    out.write_text(cmd["task_id"])
    print(json.dumps({"status": "SUCCESS", "markdown_path": str(out)}))
""")

    def factory(name, config):
        provider = provider_type(name, config)
        provider.dependency_probe_code = record_import
        provider.worker_program = worker_file
        return provider

    probe = factory(name, config)
    try:
        assert probe.preflight().available
    finally:
        probe.close()
    assert len(launches.read_text().splitlines()) == 1

    plugins = json.loads(Path("configs/providers.json").read_text())["plugins"]
    result = execute_provider_plan(
        execution_plan=ProviderExecutionPlan({"tasks": [_task(t, [name]) for t in ("one", "two")]}),
        provider_configs={name: config},
        registry=ProviderRegistry(factories={kind: factory}, plugins=plugins),
        locked_routes={"REGION_MULTIMODAL_PARSE": [name]},
        normalizer=lambda raw, task, **kwargs: _canonical(raw.task_id, raw.provider, raw.markdown),
        output_dir=tmp_path,
    )
    assert [p["selected_canonical"]["text"]["content"] for p in result.selected_predictions] == ["one", "two"]
    assert len(launches.read_text().splitlines()) == 2  # one explicit check and one execution


def test_combined_import_and_startup_respects_shorter_preflight_budget(tmp_path):
    from pdffast.fallback.policy import ProviderExecutionPlan
    from pdffast.providers.mineru import MinerUProvider

    name = "mineru_local"
    config = {"kind": "mineru_worker", "runtime_enabled": True, "python_executable": sys.executable,
              "preflight_timeout_seconds": 0.25, "worker_init_timeout_seconds": 5}
    provider = MinerUProvider(name, config)
    provider.dependency_probe_code = "pass"
    program = tmp_path / "slow_worker.py"
    program.write_text('import time\ntime.sleep(0.8)\nprint(\'{"status": "INIT_FAILED"}\')\n')
    provider.worker_program = program
    with pytest.raises(TimeoutError):
        execute_provider_plan(
            execution_plan=ProviderExecutionPlan({"tasks": [_task("one", [name])]}),
            provider_configs={name: config},
            registry=FakeRegistry({name: provider}),
            locked_routes={"REGION_MULTIMODAL_PARSE": [name]},
            normalizer=lambda *args, **kwargs: pytest.fail("unexpected inference"),
            output_dir=tmp_path,
        )
    assert provider._worker._process is None


def test_subclass_dependency_probe_runs_even_if_builtin_worker_would_be_ready(tmp_path):
    from pdffast.providers.mineru import MinerUProvider

    class CustomMinerU(MinerUProvider):
        dependency_probe_code = "raise SystemExit('plugin dependency missing')"

    program = tmp_path / "ready.py"
    program.write_text('print(\'{"status":"READY"}\')\ninput()\nprint(\'{"status":"BYE"}\')\n')
    provider = CustomMinerU("custom", {"python_executable": sys.executable})
    provider.worker_program = program
    try:
        result = provider.preflight_for_execution()
        assert not result.available
        assert "plugin dependency missing" in result.detail
    finally:
        provider.close()


def test_worker_start_does_not_skip_a_plugins_additional_preflight(tmp_path):
    from pdffast.fallback.policy import ProviderExecutionPlan
    from pdffast.providers.mineru import MinerUProvider

    class CustomMinerU(MinerUProvider):
        def preflight(self):
            return ProviderPreflight(self.name, False, "additional check failed")

        def initialize(self):
            pytest.fail("the worker must not start after a failed preflight")

    name = "mineru_local"
    config = {"kind": "mineru_worker", "runtime_enabled": True}
    with pytest.raises(RuntimeError, match="additional check failed"):
        execute_provider_plan(
            execution_plan=ProviderExecutionPlan({"tasks": [_task("one", [name])]}),
            provider_configs={name: config},
            registry=FakeRegistry({name: CustomMinerU(name, config)}),
            locked_routes={"REGION_MULTIMODAL_PARSE": [name]},
            normalizer=lambda *args, **kwargs: pytest.fail("unexpected inference"),
            output_dir=tmp_path,
        )


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_spent_provider_released_before_next_group_in_same_wave(tmp_path, cleanup_fails):
    from pdffast.fallback.policy import ProviderExecutionPlan

    first, layout = "docling_local", "mineru_local"
    text_task = _task("text", [first, layout])
    page_task = dict(_task("page", [layout]), capability_route="PAGE_DOCUMENT_LAYOUT_PARSE")
    events = []

    class Tracked(FakeProvider):
        def initialize(self):
            super().initialize()
            events.append(("open", self.name))

        def close(self):
            super().close()
            events.append(("close", self.name))
            if cleanup_fails and self.name == first:
                raise RuntimeError("first cleanup failed")

    providers = {
        first: Tracked(first, {"text": _canonical("text", first, "正文")}),
        layout: Tracked(layout, {"page": _canonical("page", layout, "表格")}),
    }

    def run():
        return execute_provider_plan(
            execution_plan=ProviderExecutionPlan({"tasks": [text_task, page_task]}),
            provider_configs={
                first: {"kind": "docling_worker", "runtime_enabled": True},
                layout: {"kind": "mineru_worker", "runtime_enabled": True},
            },
            locked_routes={"REGION_MULTIMODAL_PARSE": [first, layout], "PAGE_DOCUMENT_LAYOUT_PARSE": [layout]},
            registry=FakeRegistry(providers), normalizer=lambda raw, task, **kwargs: raw.payload,
            output_dir=tmp_path,
        )

    if cleanup_fails:
        with pytest.raises(RuntimeError, match="first cleanup failed"):
            run()
        assert not (tmp_path / "production_execution_manifest.json").exists()
    else:
        result = run()
        assert [p["selected_provider"] for p in result.selected_predictions] == [first, layout]
    assert providers[layout].calls == ["page"]
    assert events == [("open", first), ("close", first), ("open", layout), ("close", layout)]


def test_cancel_during_early_close_stops_new_groups_and_reaps_pending_provider(tmp_path):
    from pdffast.errors import ParseCancelledError
    from pdffast.fallback.policy import ProviderExecutionPlan

    held, stopping, pending = "docling_local", "mineru_local", "rapidocr_ch_light"

    class CancelOnClose(FakeProvider):
        def close(self):
            super().close()
            raise ParseCancelledError("cancelled during shutdown")

    providers = {
        held: FakeProvider(held, {"a": _canonical("a", held, "正文")}),
        stopping: CancelOnClose(stopping, {"b": _canonical("b", stopping, "表格")}),
        pending: FakeProvider(pending, {"c": _canonical("c", pending, "标题")}),
    }
    tasks = [_task("a", [held]), _task("b", [stopping]), _task("c", [pending, held])]
    with pytest.raises(ParseCancelledError):
        execute_provider_plan(
            execution_plan=ProviderExecutionPlan({"tasks": tasks}),
            provider_configs={
                held: {"kind": "docling_worker", "runtime_enabled": True},
                stopping: {"kind": "mineru_worker", "runtime_enabled": True},
                pending: {"kind": "rapidocr", "runtime_enabled": True},
            },
            registry=FakeRegistry(providers), normalizer=lambda raw, task, **kwargs: raw.payload,
            output_dir=tmp_path,
        )
    assert providers[held].closed == providers[stopping].closed == 1
    assert providers[pending].initialized == 0


@pytest.mark.parametrize("needs_last_fallback", [False, True])
def test_release_only_when_no_task_can_still_reach_the_provider(tmp_path, needs_last_fallback):
    from pdffast.fallback.policy import ProviderExecutionPlan

    first, layout, text = "docling_local", "mineru_local", "rapidocr_ch_light"
    tasks = [_task("page", [first, layout, text]), _task("inline", [first, text, layout])]
    events = []

    class Tracked(FakeProvider):
        def initialize(self):
            events.append(("open", self.name))
            super().initialize()

        def execute(self, task):
            assert self.initialized == 1 and not self.closed
            events.append((task.task_id, self.name))
            return super().execute(task)

        def close(self):
            super().close()
            events.append(("close", self.name))

    providers = {
        first: Tracked(first, {key: _canonical(key, first, "") for key in ("page", "inline")}),
        layout: Tracked(layout, {key: _canonical(key, layout, "表格") for key in ("page", "inline")}),
        text: Tracked(text, {"inline": _canonical("inline", text, "" if needs_last_fallback else "正文")}),
    }
    result = execute_provider_plan(
        execution_plan=ProviderExecutionPlan({"tasks": tasks}),
        provider_configs={
            first: {"kind": "docling_worker", "runtime_enabled": True},
            layout: {"kind": "mineru_worker", "runtime_enabled": True},
            text: {"kind": "rapidocr", "runtime_enabled": True},
        },
        registry=FakeRegistry(providers), normalizer=lambda raw, task, **kwargs: raw.payload,
        output_dir=tmp_path,
    )
    assert events.index(("close", first)) < events.index(("open", layout))
    assert events.index(("close", layout)) > events.index(("inline", text))
    if needs_last_fallback:
        assert events.index(("close", text)) < events.index(("inline", layout))
    assert all(p.initialized == p.closed == 1 for p in providers.values())
    assert [p["selected_provider"] for p in result.selected_predictions] == [
        layout, layout if needs_last_fallback else text,
    ]


def test_early_cleanup_failure_closes_other_active_providers_once(tmp_path):
    from pdffast.fallback.policy import ProviderExecutionPlan

    layout, text = "mineru_local", "rapidocr_ch_light"
    tasks = [_task("one", [layout]), _task("two", [text, layout])]

    class BrokenClose(FakeProvider):
        def close(self):
            super().close()
            raise RuntimeError("unable to close text")

    first = FakeProvider(layout, {"one": _canonical("one", layout, "正文")})
    second = BrokenClose(text, {"two": _canonical("two", text, "")})
    with pytest.raises(RuntimeError, match="unable to close text"):
        execute_provider_plan(
            execution_plan=ProviderExecutionPlan({"tasks": tasks}),
            provider_configs={layout: {"kind": "mineru_worker", "runtime_enabled": True},
                              text: {"kind": "rapidocr", "runtime_enabled": True}},
            registry=FakeRegistry({layout: first, text: second}),
            normalizer=lambda raw, task, **kwargs: raw.payload, output_dir=tmp_path,
        )
    assert first.calls == ["one"]
    assert first.closed == second.closed == 1
    assert not (tmp_path / "production_execution_manifest.json").exists()


def test_executor_accepts_and_escalates_by_wave(tmp_path: Path) -> None:
    from pdffast.fallback.executor import execute_fallback

    p1 = FakeProvider(
        "rapidocr_ch_light",
        {
            "accept": _canonical("accept", "rapidocr_ch_light", "first"),
            "escalate": _canonical("escalate", "rapidocr_ch_light", ""),
        },
    )
    p2 = FakeProvider(
        "mineru_local",
        {"escalate": _canonical("escalate", "mineru_local", "second")},
    )
    tasks = [
        _task("accept", ["rapidocr_ch_light", "mineru_local"]),
        _task("escalate", ["rapidocr_ch_light", "mineru_local"]),
    ]

    manifest = execute_fallback(
        policy={"source_file": "fixture.pdf", "tasks": tasks},
        plan={"tasks": tasks},
        provider_configs={
            "rapidocr_ch_light": {
                "kind": "rapidocr",
                "runtime_enabled": True,
                "benchmark_enabled": True,
            },
            "mineru_local": {
                "kind": "mineru_worker",
                "runtime_enabled": True,
                "benchmark_enabled": False,
            },
        },
        registry=FakeRegistry(
            {"rapidocr_ch_light": p1, "mineru_local": p2}
        ),
        normalizer=lambda raw, task, **kwargs: raw.payload,
        output_dir=tmp_path,
    )

    assert manifest["summary"]["accepted_task_count"] == 2
    assert manifest["summary"]["escalated_count"] == 1
    assert manifest["summary"]["selected_provider_counts"] == {
        "rapidocr_ch_light": 1,
        "mineru_local": 1,
    }
    assert p1.calls == ["accept", "escalate"]
    assert p2.calls == ["escalate"]
    assert p1.initialized == p1.closed == 1
    assert p2.initialized == p2.closed == 1
    assert (tmp_path / "selected_predictions/accept.json").exists()
    assert (tmp_path / "selected_predictions/escalate.json").exists()
    selected = __import__("json").loads(
        (tmp_path / "selected_predictions/accept.json").read_text(encoding="utf-8")
    )
    assert selected["selected_canonical"]["text"]["content"] == "first"
    assert selected["canonical_prediction"] == selected["attempts"][-1]["canonical"]


def test_compact_selection_stores_one_copy_and_preserves_rejected_evidence(tmp_path: Path) -> None:
    from pdffast.application.parser_provenance import collect_execution_statistics
    from pdffast.fallback.executor import execute_provider_plan
    from pdffast.fallback.policy import ProviderExecutionPlan

    first, second = "rapidocr_ch_light", "mineru_local"
    rejected = _canonical("recovered", first, "")
    accepted = _canonical("recovered", second, "恢复后的正文")
    terminal_rejection = _canonical("preserved", first, "", status="ERROR")
    tasks = [_task("recovered", [first, second]), _task("preserved", [first], terminal=True)]
    plan = ProviderExecutionPlan({"tasks": tasks, "summary": {"task_count": 2}})
    result = execute_provider_plan(
        execution_plan=plan,
        provider_configs={
            first: {"kind": "rapidocr", "runtime_enabled": True},
            second: {"kind": "mineru_worker", "runtime_enabled": True},
        },
        registry=FakeRegistry({
            first: FakeProvider(first, {"recovered": rejected, "preserved": terminal_rejection}),
            second: FakeProvider(second, {"recovered": accepted}),
        }),
        normalizer=lambda raw, task, **kwargs: raw.payload,
        output_dir=tmp_path,
        compact_selected_predictions=True,
    )

    selected_dir = tmp_path / "selected_predictions"
    recovered = json.loads((selected_dir / "recovered.json").read_text(encoding="utf-8"))
    preserved = json.loads((selected_dir / "preserved.json").read_text(encoding="utf-8"))
    assert result.selected_predictions == [recovered, preserved]
    assert (selected_dir / "recovered.json").read_text(encoding="utf-8") == (
        json.dumps(recovered, ensure_ascii=False, separators=(",", ":")) + "\n"
    )
    assert "canonical_prediction" not in recovered and "canonical_prediction" not in preserved
    assert recovered["selected_canonical"] == accepted
    assert recovered["attempts"][0]["canonical"] == rejected
    assert recovered["attempts"][1]["accepted"] is True
    assert "canonical" not in recovered["attempts"][1]
    assert preserved["selected_canonical"] is None
    assert preserved["attempts"][0]["canonical"] == terminal_rejection
    stats = collect_execution_statistics(plan, result, (first, second), output_dir=tmp_path)
    assert stats["attempted_provider_counts"] == {first: 2, second: 1}
    assert stats["selected_provider_counts"] == {second: 1}
    assert stats["terminal_preserve_count"] == 1


def test_executor_applies_terminal_or_pipeline_failure(tmp_path: Path) -> None:
    from pdffast.fallback.executor import execute_fallback

    provider = FakeProvider(
        "rapidocr_ch_light",
        {
            "terminal": _canonical(
                "terminal", "rapidocr_ch_light", "", status="ERROR"
            ),
            "failure": _canonical(
                "failure", "rapidocr_ch_light", "", status="ERROR"
            ),
        },
    )
    tasks = [
        _task("terminal", ["rapidocr_ch_light"], terminal=True),
        _task("failure", ["rapidocr_ch_light"]),
    ]

    manifest = execute_fallback(
        policy={"source_file": "fixture.pdf", "tasks": tasks},
        plan={"tasks": tasks},
        provider_configs={
            "rapidocr_ch_light": {
                "kind": "rapidocr",
                "runtime_enabled": True,
                "benchmark_enabled": True,
            }
        },
        registry=FakeRegistry({"rapidocr_ch_light": provider}),
        normalizer=lambda raw, task, **kwargs: raw.payload,
        output_dir=tmp_path,
    )

    assert manifest["status"] == "COMPLETED_WITH_PIPELINE_FAILURES"
    assert manifest["summary"]["terminal_preserve_count"] == 1
    assert manifest["summary"]["pipeline_failure_count"] == 1
    assert provider.closed == 1


def test_executor_records_provider_and_normalizer_exceptions_then_escalates(
    tmp_path: Path,
) -> None:
    from pdffast.fallback.executor import execute_fallback

    p1 = FakeProvider(
        "rapidocr_ch_light",
        {
            "execute-error": RuntimeError("engine crashed"),
            "normalize-error": _canonical(
                "normalize-error", "rapidocr_ch_light", "raw"
            ),
        },
    )
    p2 = FakeProvider(
        "mineru_local",
        {
            "execute-error": _canonical(
                "execute-error", "mineru_local", "recovered"
            ),
            "normalize-error": _canonical(
                "normalize-error", "mineru_local", "recovered"
            ),
        },
    )
    tasks = [
        _task("execute-error", ["rapidocr_ch_light", "mineru_local"]),
        _task("normalize-error", ["rapidocr_ch_light", "mineru_local"]),
    ]

    def normalize(raw: RawProviderResult, task: dict, **kwargs) -> dict:
        if (
            raw.provider == "rapidocr_ch_light"
            and task["task_id"] == "normalize-error"
        ):
            raise ValueError("bad provider payload")
        return raw.payload

    manifest = execute_fallback(
        policy={"source_file": "fixture.pdf", "tasks": tasks},
        plan={"tasks": tasks},
        provider_configs={
            "rapidocr_ch_light": {
                "kind": "rapidocr",
                "runtime_enabled": True,
                "benchmark_enabled": True,
            },
            "mineru_local": {
                "kind": "mineru_worker",
                "runtime_enabled": True,
                "benchmark_enabled": False,
            },
        },
        registry=FakeRegistry(
            {"rapidocr_ch_light": p1, "mineru_local": p2}
        ),
        normalizer=normalize,
        output_dir=tmp_path,
    )

    assert manifest["summary"]["accepted_task_count"] == 2
    assert manifest["summary"]["escalated_count"] == 2
    assert p1.initialized == p1.closed == 1
    assert p2.initialized == p2.closed == 1
    exceptions = [
        item["attempts"][0]["canonical"]["exception"]
        for item in (
            __import__("json").loads(path.read_text(encoding="utf-8"))
            for path in sorted((tmp_path / "selected_predictions").glob("*.json"))
        )
    ]
    assert exceptions == [
        "RuntimeError: engine crashed",
        "ValueError: bad provider payload",
    ]


def test_executor_validates_complete_runtime_closure_before_resolving_or_writing(
    tmp_path: Path,
) -> None:
    from pdffast.fallback.executor import execute_fallback
    from pdffast.providers.registry import ProviderClosureError

    class RegistryMustNotRun:
        def create(self, name: str, config: dict):
            raise AssertionError("registry resolution happened before closure validation")

    task = _task("missing-provider", ["mineru_local"])
    output_dir = tmp_path / "must-not-exist"

    with pytest.raises(ProviderClosureError, match="mineru_local.*missing"):
        execute_fallback(
            policy={"source_file": "fixture.pdf", "tasks": [task]},
            plan={"tasks": [task]},
            provider_configs={},
            registry=RegistryMustNotRun(),
            normalizer=lambda raw, metadata, **kwargs: raw.payload,
            output_dir=output_dir,
        )

    assert not output_dir.exists()


def test_capability_plan_builds_execution_plan_without_provider_plan_json(
    tmp_path: Path,
) -> None:
    from pdffast.fallback.policy import (
        ProviderExecutionPlan,
        create_provider_execution_plan,
        run_runtime_policy,
        write_provider_execution_plan,
    )

    task = _task("one", ["rapidocr_ch_light"])
    task.update(status="ROUTED", route_hints={})
    capability = CapabilityPlan({
        "stage": 9, "name": "provider_router", "version": "0.2.1",
        "status": "ROUTED_PROVIDER_UNBOUND", "source_file": "fixture.pdf",
        "tasks": [task],
    })
    candidates = Path("configs/frozen/stage9_route_candidates_prod_v001.json")
    plan_path = tmp_path / "provider_plan.json"
    object_dir = tmp_path / "policy"
    assert not plan_path.exists()

    execution_plan = create_provider_execution_plan(capability, candidates)
    assert isinstance(execution_plan, ProviderExecutionPlan)
    assert execution_plan.data["tasks"][0]["provider_chain"][0]["provider"] == "rapidocr_ch_light"
    write_provider_execution_plan(execution_plan, object_dir)
    original = {
        path.name: path.read_bytes()
        for path in object_dir.iterdir() if path.is_file()
    }
    plan_path.write_text(json.dumps(capability.data), encoding="utf-8")
    run_runtime_policy(
        provider_plan_path=plan_path,
        route_candidates_path=candidates,
        output_dir=object_dir,
    )
    assert {path.name: path.read_bytes() for path in object_dir.iterdir() if path.is_file()} == original


def test_object_executor_needs_neither_plan_nor_policy_json_and_matches_wrapper(
    tmp_path: Path,
) -> None:
    from pdffast.fallback.executor import execute_fallback, execute_provider_plan
    from pdffast.fallback.policy import ProviderExecutionPlan

    task = _task("one", ["rapidocr_ch_light"])
    plan = ProviderExecutionPlan({"source_file": "fixture.pdf", "tasks": [task]})
    configs = {"rapidocr_ch_light": {"kind": "rapidocr", "runtime_enabled": True}}
    output_dir = tmp_path / "execution"
    provider = FakeProvider("rapidocr_ch_light", {"one": _canonical("one", "rapidocr_ch_light", "text")})
    result = execute_provider_plan(
        execution_plan=plan, provider_configs=configs,
        registry=FakeRegistry({"rapidocr_ch_light": provider}),
        normalizer=lambda raw, task, **kwargs: raw.payload, output_dir=output_dir,
    )
    assert result.manifest["summary"]["accepted_task_count"] == 1
    assert provider.initialized == provider.closed == 1
    assert provider.calls == ["one"]
    assert not (tmp_path / "provider_plan.json").exists()
    assert not (tmp_path / "runtime_policy.json").exists()
    artifacts = {path.relative_to(output_dir): path.read_bytes() for path in output_dir.rglob("*.json")}

    second = FakeProvider("rapidocr_ch_light", {"one": _canonical("one", "rapidocr_ch_light", "text")})
    execute_fallback(
        policy=plan.data, plan={"tasks": [task]}, provider_configs=configs,
        registry=FakeRegistry({"rapidocr_ch_light": second}),
        normalizer=lambda raw, task, **kwargs: raw.payload, output_dir=output_dir,
    )
    assert {path.relative_to(output_dir): path.read_bytes() for path in output_dir.rglob("*.json")} == artifacts


def test_object_executor_preserves_escalation_and_unresolved_terminal(tmp_path: Path) -> None:
    from pdffast.fallback.executor import execute_provider_plan
    from pdffast.fallback.policy import ProviderExecutionPlan

    first = FakeProvider("rapidocr_ch_light", {
        "escalate": _canonical("escalate", "rapidocr_ch_light", ""),
        "terminal": _canonical("terminal", "rapidocr_ch_light", ""),
    })
    second = FakeProvider("mineru_local", {
        "escalate": _canonical("escalate", "mineru_local", "recovered"),
    })
    tasks = [
        _task("escalate", ["rapidocr_ch_light", "mineru_local"]),
        _task("terminal", ["rapidocr_ch_light"], terminal=True),
    ]
    result = execute_provider_plan(
        execution_plan=ProviderExecutionPlan({"source_file": "fixture.pdf", "tasks": tasks}),
        provider_configs={
            "rapidocr_ch_light": {"kind": "rapidocr", "runtime_enabled": True},
            "mineru_local": {"kind": "mineru_worker", "runtime_enabled": True},
        },
        registry=FakeRegistry({"rapidocr_ch_light": first, "mineru_local": second}),
        normalizer=lambda raw, task, **kwargs: raw.payload,
        output_dir=tmp_path,
    )

    assert result.manifest["summary"]["escalated_count"] == 1
    assert result.manifest["summary"]["terminal_preserve_count"] == 1
    assert result.manifest["summary"]["pipeline_failure_count"] == 0
    assert result.selected_predictions[1]["terminal_fallback_action"] == "PRESERVE_SOURCE_REGION_UNRESOLVED"
    assert first.initialized == first.closed == 1
    assert second.initialized == second.closed == 1

@pytest.mark.parametrize("phase", ["already-expired", "preflight", "initialize", "execute", "normalize"])
def test_execution_deadline_stops_further_dispatch_even_for_allowed_terminal_tasks(
    tmp_path: Path, monkeypatch, phase: str,
) -> None:
    from pdffast.errors import ProviderExecutionError
    from pdffast.fallback import executor
    from pdffast.fallback.policy import ProviderExecutionPlan

    name = "rapidocr_ch_light"
    now = 5.0 if phase == "already-expired" else 0.0
    events = []

    def advance_after(boundary):
        nonlocal now
        events.append(boundary)
        if phase == boundary:
            now = 5.0

    class DeadlineProvider(FakeProvider):
        def set_deadline(self, value):
            assert value == 5.0

        def preflight(self):
            advance_after("preflight")
            return super().preflight()

        def initialize(self):
            advance_after("initialize")
            super().initialize()

        def execute(self, task):
            assert task.deadline == 5.0
            advance_after("execute")
            return super().execute(task)

    provider = DeadlineProvider(name, {
        "first": _canonical("first", name, "正文"),
        "second": _canonical("second", name, "正文"),
    })

    def normalize(raw, task, **kwargs):
        advance_after("normalize")
        return raw.payload

    monkeypatch.setattr(executor, "monotonic", lambda: now, raising=False)
    from pdffast.errors import ExecutionTimeoutError

    with pytest.raises(ExecutionTimeoutError, match="运行时限"):
        executor.execute_provider_plan(
            execution_plan=ProviderExecutionPlan({"tasks": [
                _task("first", [name], terminal=True),
                _task("second", [name], terminal=True),
            ]}),
            provider_configs={name: {"kind": "rapidocr", "runtime_enabled": True}},
            registry=FakeRegistry({name: provider}),
            normalizer=normalize,
            output_dir=tmp_path,
            deadline=5.0,
        )

    stages = ["preflight", "initialize", "execute", "normalize"]
    assert events == (stages[:stages.index(phase) + 1] if phase in stages else [])
    assert provider.calls == (["first"] if phase in {"execute", "normalize"} else [])
    assert provider.closed == (0 if phase == "already-expired" else 1)
    assert not (tmp_path / "production_execution_manifest.json").exists()


def test_execution_deadline_preserves_normal_terminal_policy_within_budget(tmp_path: Path, monkeypatch) -> None:
    from pdffast.fallback import executor
    from pdffast.fallback.policy import ProviderExecutionPlan

    name = "rapidocr_ch_light"
    provider = FakeProvider(name, {"region": _canonical("region", name, "", status="ERROR")})
    monkeypatch.setattr(executor, "monotonic", lambda: 0.0, raising=False)

    result = executor.execute_provider_plan(
        execution_plan=ProviderExecutionPlan({"tasks": [_task("region", [name], terminal=True)]}),
        provider_configs={name: {"kind": "rapidocr", "runtime_enabled": True}},
        registry=FakeRegistry({name: provider}),
        normalizer=lambda raw, task, **kwargs: raw.payload,
        output_dir=tmp_path,
        deadline=5.0,
    )

    assert result.manifest["summary"]["terminal_preserve_count"] == 1
    assert result.manifest["summary"]["pipeline_failure_count"] == 0
    assert result.selected_predictions[0]["terminal_fallback_applied"] is True
    assert len(result.selected_predictions[0]["attempts"]) == 1


@pytest.mark.parametrize("duration", [0, -1, float("nan"), float("inf"), True, "5", None, 10**500])
def test_parser_rejects_invalid_wall_seconds(duration) -> None:
    from pdffast import PDFFastParser
    from pdffast.config import ParserConfig
    from pdffast.errors import ConfigurationError

    with pytest.raises(ConfigurationError, match="max_wall_seconds"):
        ParserConfig(max_wall_seconds=duration)
    with pytest.raises(ConfigurationError, match="max_wall_seconds"):
        PDFFastParser(max_wall_seconds=duration)._resolved_config()


def test_explicit_parser_config_owns_wall_seconds() -> None:
    from pdffast import PDFFastParser
    from pdffast.config import ParserConfig

    assert PDFFastParser()._resolved_config().max_wall_seconds == 1800.0
    assert PDFFastParser(max_wall_seconds=5)._resolved_config().max_wall_seconds == 5
    parser = PDFFastParser(config=ParserConfig(max_wall_seconds=10), max_wall_seconds=5)
    assert parser._resolved_config().max_wall_seconds == 10


@pytest.mark.parametrize("phase", ["create", "preflight", "initialize"])
def test_ordinary_startup_failure_advances_chain_without_retrying_startup(tmp_path, phase):
    from pdffast.fallback.policy import ProviderExecutionPlan

    first, second = "rapidocr_ch_light", "mineru_local"
    tasks = [_task(task, [first, second]) for task in ("first", "second")]

    class Unavailable(FakeProvider):
        def preflight(self):
            if phase == "preflight":
                return ProviderPreflight(provider=self.name, available=False, detail="fixture")
            return super().preflight()

        def initialize(self):
            if phase == "initialize":
                raise RuntimeError("fixture init failure")
            super().initialize()

    failed = Unavailable(first, {})
    healthy = FakeProvider(second, {task["task_id"]: _canonical(task["task_id"], second, "恢复正文") for task in tasks})
    calls = []

    class Registry(FakeRegistry):
        def create(self, name, config):
            calls.append(name)
            if name == first and phase == "create":
                raise ImportError("fixture import failure")
            return super().create(name, config)

    result = execute_provider_plan(
        execution_plan=ProviderExecutionPlan({"tasks": tasks}),
        provider_configs={first: {"runtime_enabled": True, "kind": "rapidocr"},
                          second: {"runtime_enabled": True, "kind": "mineru_worker"}},
        registry=Registry({first: failed, second: healthy}),
        normalizer=lambda raw, *args, **kwargs: raw.payload,
        output_dir=tmp_path,
    )
    assert calls == [first, second]
    assert failed.closed == int(phase != "create") and not failed.calls
    assert result.manifest["summary"]["selected_provider_counts"] == {second: 2}
    for prediction in result.selected_predictions:
        assert prediction["attempts"][0]["escalation_triggers"] == ["PROVIDER_STARTUP_FAILED"]


def test_ten_candidates_can_reach_terminal_preservation(tmp_path):
    from pdffast.fallback.policy import ProviderExecutionPlan

    providers = {
        name: FakeProvider(name, {"region": _canonical("region", name, "", status="ERROR")})
        for name in [f"fixture_{i}" for i in range(10)]
    }

    class Registry(FakeRegistry):
        def supports(self, name, kind):
            return name in self.providers

    result = execute_provider_plan(
        execution_plan=ProviderExecutionPlan({"tasks": [_task("region", list(providers), terminal=True)]}),
        provider_configs={name: {"kind": "rapidocr", "runtime_enabled": True} for name in providers},
        registry=Registry(providers),
        normalizer=lambda raw, *args, **kwargs: raw.payload,
        output_dir=tmp_path,
    )
    prediction = result.selected_predictions[0]
    assert len(prediction["attempts"]) == 10
    assert prediction["terminal_fallback_applied"] is True


def test_input_is_prepared_at_dispatch_after_validation_and_only_once_per_task(tmp_path):
    from pdffast.fallback.policy import ProviderExecutionPlan

    first, second = "rapidocr_ch_light", "mineru_local"
    events = []
    inputs = {}

    class ProviderWithInput(FakeProvider):
        def execute(self, task):
            events.append(("execute", self.name, task.task_id))
            assert inputs[task.task_id].is_file()
            return super().execute(task)

    def materialize(task_id):
        events.append(("render", task_id))
        path = tmp_path / f"{task_id}.png"
        assert not path.exists()
        path.touch()
        inputs[task_id] = path

    tasks = [_task(name, [first, second]) for name in ("one", "two")]
    for task in tasks:
        task["input_image"] = str(tmp_path / f"{task['task_id']}.png")
    plan = ProviderExecutionPlan({"tasks": tasks})
    registry = FakeRegistry({
        first: ProviderWithInput(first, {
            "one": _canonical("one", first, "", status="ERROR"),
            "two": _canonical("two", first, "正文"),
        }),
        second: ProviderWithInput(second, {"one": _canonical("one", second, "补充正文")}),
    })
    configs = {first: {"kind": "rapidocr", "runtime_enabled": True},
               second: {"kind": "mineru_worker", "runtime_enabled": True}}
    with pytest.raises(ValueError):
        execute_provider_plan(
            execution_plan=plan, provider_configs={first: configs[first]}, registry=registry,
            normalizer=lambda raw, *args, **kwargs: raw.payload, output_dir=tmp_path,
            materialize_input=materialize,
        )
    assert not events
    execute_provider_plan(
        execution_plan=plan, provider_configs=configs, registry=registry,
        normalizer=lambda raw, *args, **kwargs: raw.payload, output_dir=tmp_path,
        materialize_input=materialize,
    )
    assert events == [
        ("render", "one"), ("execute", first, "one"), ("render", "two"), ("execute", first, "two"),
        ("execute", second, "one"),
    ]


@pytest.mark.parametrize("variant, expected", [
    ("photo", "SOURCE_IMAGE"), ("later_text", "text"), ("earlier_text", "text"),
    ("not_photo", None), ("empty", None), ("error", None), ("hidden_table", None),
    ("mixed_blocks", None), ("required_structure", None), ("only_one_attempt", None),
    ("empty_block", None), ("caption", None), ("earlier_raw_text", None),
    ("unsafe_reference", None), ("non_image_reference", None), ("raw_text", None),
    ("raw_image_link_only", None), ("degraded_output", None),
])
def test_source_photo_needs_healthy_full_chain_and_positive_image_block(tmp_path, variant, expected):
    from pdffast.fallback.policy import ProviderExecutionPlan

    primary, last = "rapidocr_ch_light", "mineru_local"
    chain = [last] if variant == "only_one_attempt" else [primary, last]
    task = _task("region", chain, terminal=True)
    task["source_hints"] = {"source_photo_candidate": variant != "not_photo"}
    task["output_contract"]["scope"] = "region"
    if variant == "required_structure":
        task["output_contract"]["required_structure_channels_any"] = ["reading_blocks"]
    first = _canonical("region", primary, "A1" if variant == "earlier_text" else "")
    if variant == "earlier_raw_text":
        first["text"]["raw_content"] = "unreconciled label"
    if variant == "error":
        first = RuntimeError("recognizer unavailable")
    final = _canonical("region", last, "A1" if variant == "later_text" else "")
    block = {"kind": "image", "image_id": "img1", "path": "images/crop.jpg", "text": ""}
    final["reading_blocks"] = {"availability": "AVAILABLE", "items": [block]}
    if variant == "empty":
        final["reading_blocks"]["items"] = []
    elif variant == "mixed_blocks":
        final["reading_blocks"]["items"].append({"kind": "table"})
    elif variant == "hidden_table":
        final["tables"] = {"availability": "AVAILABLE", "items": [{"text": "123"}]}
    elif variant == "empty_block":
        final["reading_blocks"]["items"] = [{"kind": "image"}]
    elif variant == "caption":
        block["text"] = "Figure 1"
    elif variant == "unsafe_reference":
        block["path"] = "../photo.jpg"
    elif variant == "non_image_reference":
        block["path"] = "images/note.txt"
    elif variant == "raw_text":
        final["text"]["raw_content"] = "Figure 1"
    elif variant == "raw_image_link_only":
        final["text"]["raw_content"] = "![](images/crop.jpg)"
        final["reading_blocks"] = {"availability": "NOT_EMITTED", "items": []}
    elif variant == "degraded_output":
        final["warnings"] = ["PARTIALLY_READ"]
    workers = {primary: FakeProvider(primary, {"region": first}), last: FakeProvider(last, {"region": final})}
    result = execute_provider_plan(
        execution_plan=ProviderExecutionPlan({"source_file": "fixture.pdf", "tasks": [task]}),
        provider_configs={
            primary: {"kind": "rapidocr", "runtime_enabled": True},
            last: {"kind": "mineru_worker", "runtime_enabled": True},
        },
        registry=FakeRegistry(workers), normalizer=lambda raw, task, **kwargs: raw.payload,
        output_dir=tmp_path, compact_selected_predictions=True,
    )
    wrapper = result.selected_predictions[0]
    if expected == "SOURCE_IMAGE":
        assert wrapper.get("selection_kind") == "SOURCE_IMAGE"
        assert wrapper["selected_provider"] == last
        assert [a["accepted"] for a in wrapper["attempts"]] == [False, True]
        assert result.manifest["summary"]["accepted_task_count"] == 1
    elif expected == "text":
        assert "selection_kind" not in wrapper
        assert wrapper["selected_canonical"]["text"]["content"] == "A1"
    else:
        assert wrapper["terminal_fallback_applied"] is True
        assert wrapper["selected_canonical"] is None


@pytest.mark.parametrize("signal", [
    {"action": "USE_VERIFIED_MACHINE_CODE_DECODE", "decoded_values": ["0123456789"]},
    {"action": "SUPPRESS_UNVERIFIED_MACHINE_CODE_OCR", "provider_probe_status": "DETECTED_UNDECODED"},
    {"action": "SUPPRESS_UNVERIFIED_MACHINE_CODE_OCR", "provider_probe_status": "BARCODE_LIKE"},
    {"action": "SUPPRESS_AMBIGUOUS_LONG_NUMERIC_OCR", "long_numeric_candidates": ["12345678", "87654321"]},
    {"action": "NONE", "decoded_values": ["0123456789"]},
    {"action": "NONE", "provider_probe": {"status": "DETECTED_UNDECODED"}},
])
@pytest.mark.parametrize("signaled_attempt", ["first", "last"])
def test_machine_code_evidence_vetoes_source_photo_in_any_attempt(signal, signaled_attempt):
    from pdffast.fallback.predictions import can_select_source_image

    task = _task("photo", ["rapidocr_ch_light", "mineru_local"], terminal=True)
    task["source_hints"] = {"source_photo_candidate": True}
    task["output_contract"]["scope"] = "region"
    first = _canonical("photo", "rapidocr_ch_light", "")
    last = _canonical("photo", "mineru_local", "")
    last["reading_blocks"] = {"availability": "AVAILABLE", "items": [
        {"kind": "image", "image_id": "image_001", "text": "", "path": "images/crop.jpg"},
    ]}
    previous = [{"accepted": False, "escalation_triggers": ["EMPTY_TEXT_WHEN_REQUIRED"], "canonical": first}]
    first["diagnostics"] = {"machine_code": {"action": "NONE", "provider_probe": {}, "decoded_values": []}}
    assert can_select_source_image(task, previous, last)
    (first if signaled_attempt == "first" else last)["diagnostics"] = {"machine_code": signal}
    assert not can_select_source_image(task, previous, last)
