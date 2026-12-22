"""
SparkOS — безопасный runtime для агентского цикла.

Здесь нет модели и HTTP: только ограничения выполнения, повторяемый граф
шагов и единая точка входа для инструментов. Благодаря этому агент не может
бесконечно повторять один вызов, запускать бесконечный цикл или незаметно
перерасти в неограниченный оркестратор.
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Iterable

from . import config, tools


@dataclass(frozen=True)
class RunLimits:
    """Жёсткие пределы одного агентского запуска."""

    max_steps: int = 8
    max_tool_calls: int = 12
    max_seconds: float = 180.0
    repeat_limit: int = 2

    @classmethod
    def from_config(cls) -> "RunLimits":
        try:
            c = config.load_config()
            return cls(
                max_steps=max(1, min(int(c.get("agent_max_steps") or 8), 32)),
                max_tool_calls=max(1, min(int(c.get("agent_max_tool_calls") or 12), 64)),
                max_seconds=max(10.0, min(float(c.get("agent_max_seconds") or 180), 900.0)),
                repeat_limit=max(1, min(int(c.get("agent_repeat_limit") or 2), 5)),
            )
        except (TypeError, ValueError, OSError):
            return cls()


@dataclass
class GraphNode:
    id: str
    kind: str
    label: str
    depends_on: list[str] = field(default_factory=list)
    status: str = "running"  # running | ok | error | stopped
    detail: str = ""
    started: float = field(default_factory=time.time)
    finished: float | None = None


class ExecutionGraph:
    """Небольшой DAG-трекер выполнения.

    Сейчас агент работает последовательно, поэтому граф получается линейным.
    Но зависимости уже явные: следующий planner/parallel runner сможет
    добавлять независимые узлы без переписывания формата событий и журнала.
    """

    def __init__(self) -> None:
        self.nodes: list[GraphNode] = []
        self._ids: set[str] = set()

    def add(self, kind: str, label: str,
            depends_on: Iterable[str] = ()) -> GraphNode:
        deps = list(dict.fromkeys(depends_on))
        missing = [x for x in deps if x not in self._ids]
        if missing:
            raise ValueError(f"граф: неизвестная зависимость {missing[0]}")
        node_id = f"n{len(self.nodes) + 1:03d}"
        node = GraphNode(node_id, kind, label[:120], deps)
        self.nodes.append(node)
        self._ids.add(node_id)
        return node

    def finish(self, node: GraphNode, status: str, detail: str = "") -> None:
        node.status = status if status in {"ok", "error", "stopped"} else "error"
        node.detail = (detail or "")[:500]
        node.finished = time.time()

    def snapshot(self) -> list[dict]:
        return [
            {
                "id": n.id,
                "kind": n.kind,
                "label": n.label,
                "depends_on": n.depends_on,
                "status": n.status,
                "detail": n.detail,
                "seconds": (round((n.finished or time.time()) - n.started, 2)),
            }
            for n in self.nodes
        ]

    def has_cycle(self) -> bool:
        """Проверить зависимости, чтобы будущий DAG не застрял в цикле."""
        deps = {n.id: set(n.depends_on) for n in self.nodes}
        done: set[str] = set()
        while deps:
            ready = [node_id for node_id, parents in deps.items() if not parents - done]
            if not ready:
                return True
            for node_id in ready:
                done.add(node_id)
                deps.pop(node_id, None)
        return False


class PlanError(ValueError):
    """План нельзя безопасно проверить или выполнить."""


@dataclass
class PlanNode:
    id: str
    tool: str
    args: dict
    depends_on: list[str] = field(default_factory=list)
    status: str = "pending"  # pending | running | ok | error | skipped
    detail: str = ""


class PlanGraph:
    """Проверяемый DAG инструментальных шагов.

    План не исполняет команды сам: он только описывает узлы. Фактический
    вызов проходит через AgentHarness, поэтому лимиты и права остаются едиными
    для обычного tool-call и для плана.
    """

    def __init__(self, nodes: list[PlanNode]) -> None:
        self.nodes = nodes
        self.by_id = {node.id: node for node in nodes}

    @classmethod
    def from_payload(cls, payload: object, max_nodes: int = 16) -> "PlanGraph":
        if isinstance(payload, dict):
            raw_nodes = payload.get("steps") or payload.get("nodes")
        else:
            raw_nodes = payload
        if not isinstance(raw_nodes, list) or not raw_nodes:
            raise PlanError("план должен содержать непустой список steps")
        if len(raw_nodes) > max_nodes:
            raise PlanError(f"в плане слишком много шагов: максимум {max_nodes}")

        allowed = {spec["name"] for spec in tools.spec_for()}
        nodes: list[PlanNode] = []
        seen: set[str] = set()
        for index, raw in enumerate(raw_nodes, 1):
            if not isinstance(raw, dict):
                raise PlanError(f"шаг {index}: нужен объект")
            node_id = str(raw.get("id") or f"step{index}").strip()
            if not node_id or len(node_id) > 40 or not node_id.replace("_", "").replace("-", "").isalnum():
                raise PlanError(f"шаг {index}: неправильный id")
            if node_id in seen:
                raise PlanError(f"повторный id шага: {node_id}")
            seen.add(node_id)
            tool = str(raw.get("tool") or "").strip()
            if tool not in allowed:
                raise PlanError(f"шаг {node_id}: инструмент «{tool}» недоступен")
            args = raw.get("args") or raw.get("arguments") or {}
            if not isinstance(args, dict):
                raise PlanError(f"шаг {node_id}: args должен быть объектом")
            if len(json.dumps(args, ensure_ascii=False)) > 4000:
                raise PlanError(f"шаг {node_id}: аргументы слишком большие")
            deps = raw.get("depends_on") or raw.get("depends") or []
            if isinstance(deps, str):
                deps = [deps]
            if not isinstance(deps, list) or not all(isinstance(x, str) for x in deps):
                raise PlanError(f"шаг {node_id}: depends_on должен быть списком")
            nodes.append(PlanNode(node_id, tool, args,
                                  list(dict.fromkeys(x.strip() for x in deps))))
        plan = cls(nodes)
        plan.validate()
        return plan

    def validate(self) -> None:
        ids = set(self.by_id)
        for node in self.nodes:
            missing = [dep for dep in node.depends_on if dep not in ids]
            if missing:
                raise PlanError(f"шаг {node.id}: неизвестная зависимость «{missing[0]}»")
            if node.id in node.depends_on:
                raise PlanError(f"шаг {node.id}: зависимость от самого себя")
        if self.has_cycle():
            raise PlanError("в плане обнаружен цикл зависимостей")

    def has_cycle(self) -> bool:
        deps = {node.id: set(node.depends_on) for node in self.nodes}
        done: set[str] = set()
        while deps:
            ready = [node_id for node_id, parents in deps.items() if not parents - done]
            if not ready:
                return True
            for node_id in ready:
                done.add(node_id)
                deps.pop(node_id, None)
        return False

    def ready(self, completed: set[str], failed: set[str]) -> list[PlanNode]:
        out = []
        for node in self.nodes:
            if node.status != "pending":
                continue
            if any(dep in failed for dep in node.depends_on):
                node.status = "skipped"
                node.detail = "зависимость завершилась ошибкой"
                continue
            if all(dep in completed for dep in node.depends_on):
                out.append(node)
        return out

    def finish(self, node: PlanNode, status: str, detail: str = "") -> None:
        node.status = status if status in {"ok", "error", "skipped"} else "error"
        node.detail = (detail or "")[:500]

    def snapshot(self) -> list[dict]:
        return [{
            "id": node.id,
            "tool": node.tool,
            "args": node.args,
            "depends_on": node.depends_on,
            "status": node.status,
            "detail": node.detail,
        } for node in self.nodes]


class AgentHarness:
    """Ограничитель и единая точка выполнения инструментов."""

    def __init__(self, limits: RunLimits | None = None) -> None:
        self.limits = limits or RunLimits.from_config()
        self.started = time.monotonic()
        self.steps = 0
        self.tool_calls = 0
        self.repeats: dict[str, int] = {}
        self.graph = ExecutionGraph()
        self.last_node: str | None = None
        self._lock = threading.RLock()

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started

    def _budget_error(self, what: str) -> tools.ToolResult:
        return tools.ToolResult(
            False,
            f"Агент остановлен: достигнут лимит {what}. "
            "Сформулируй задачу короче или раздели её на несколько запусков.",
            {"harness": "limit", "limit": what},
        )

    def begin_step(self) -> dict | None:
        """Начать шаг модели или вернуть событие остановки."""
        with self._lock:
            if self.elapsed >= self.limits.max_seconds:
                return {"type": "harness_stop", "reason": "время", "message":
                        self._budget_error("времени").text}
            if self.steps >= self.limits.max_steps:
                return {"type": "harness_stop", "reason": "шаги", "message":
                        self._budget_error("шагов").text}
            self.steps += 1
            node = self.graph.add("llm", f"модель · шаг {self.steps}",
                                  [self.last_node] if self.last_node else [])
            self.last_node = node.id
            return {"type": "step", "step": self.steps,
                    "max_steps": self.limits.max_steps, "node": node.id}

    def call_tool(self, name: str, args: dict | None = None,
                  depends_on: list[str] | None = None,
                  update_tail: bool = True) -> tools.ToolResult:
        """Вызвать инструмент после проверки бюджета и повторов.

        `depends_on` и `update_tail=False` нужны для независимых веток DAG:
        несколько вызовов могут ссылаться на один LLM-узел, а затем join-узел
        связывает их перед следующим шагом модели.
        """
        args = args or {}
        signature = name + "|" + json.dumps(args, sort_keys=True, ensure_ascii=False)
        with self._lock:
            count = self.repeats.get(signature, 0) + 1
            self.repeats[signature] = count
            if self.elapsed >= self.limits.max_seconds:
                return self._budget_error("времени")
            if self.tool_calls >= self.limits.max_tool_calls:
                return self._budget_error("вызовов инструментов")
            if count > self.limits.repeat_limit:
                return self._budget_error(f"повторов инструмента «{name}»")
            self.tool_calls += 1
            deps = list(depends_on) if depends_on is not None else \
                ([self.last_node] if self.last_node else [])
            node = self.graph.add("tool", name, deps)

        try:
            result = tools.call(name, args)
        except Exception as exc:  # инструменты не должны ронять агентский цикл
            result = tools.ToolResult(False, f"Ошибка инструмента «{name}»: {exc}")

        with self._lock:
            self.graph.finish(node, "ok" if result.ok else "error", result.text)
            result.meta = dict(result.meta or {})
            result.meta["harness_node"] = node.id
            if update_tail:
                self.last_node = node.id
        return result

    def join_nodes(self, node_ids: list[str]) -> str | None:
        """Соединить завершившиеся параллельные ветки перед следующим LLM-шагом."""
        ids = list(dict.fromkeys(x for x in node_ids if x))
        if not ids:
            return None
        with self._lock:
            if len(ids) == 1:
                self.last_node = ids[0]
                return ids[0]
            node = self.graph.add("join", "ожидание независимых веток", ids)
            self.graph.finish(node, "ok", f"веток: {len(ids)}")
            self.last_node = node.id
            return node.id

    def graph_event(self) -> dict:
        with self._lock:
            return {"type": "graph", "nodes": self.graph.snapshot(),
                    "steps": self.steps, "tool_calls": self.tool_calls}

    def stopped_event(self, reason: str) -> dict:
        with self._lock:
            return {"type": "harness_stop", "reason": reason,
                    "message": self._budget_error(reason).text,
                    "graph": self.graph.snapshot()}
