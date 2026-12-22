"""SparkOS — компактный канон проекта вне контекста модели.

Чат остаётся архивом. ContinuityLedger хранит только то, что разрешено
переносить между свежими контекстами: ограничения, решения, отвергнутое,
находки с источником и состояние следующего шага.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from . import config

KINDS = {"constraint", "decision", "rejected", "finding", "question", "artifact"}
HARD_KINDS = {"constraint", "decision", "rejected"}
STATUSES = {"continue", "done", "blocked", "handoff"}
MAX_ITEM_CHARS = 4000
MAX_WHY_CHARS = 1200
MAX_SOURCE_CHARS = 1200
MAX_BRIEF_CHARS = 4200
MAX_ARTIFACT_CHARS = 500_000


class ContinuityError(ValueError):
    """Дельта состояния небезопасна или не соответствует схеме."""


def _safe_id(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "chat"))
    return value[:80] or "chat"


def _now() -> float:
    return time.time()


class ContinuityLedger:
    """Append-only журнал проекта и компилятор короткого брифинга."""

    def __init__(self, project_id: str):
        self.project_id = _safe_id(project_id)
        self.root = config.DATA_DIR / "continuity" / self.project_id
        self.artifacts_dir = self.root / "artifacts"
        self.ledger_path = self.root / "ledger.jsonl"
        self.passport_path = self.root / "passport.json"
        self.state_path = self.root / "state.json"
        self.ensure()

    def ensure(self) -> None:
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.ledger_path.touch(exist_ok=True)
        if not self.passport_path.exists():
            self._atomic_json(self.passport_path, {
                "project_id": self.project_id,
                "goal": "",
                "method": "",
                "terminology": [],
                "style": "",
                "created": _now(),
            })
        if not self.state_path.exists():
            self._atomic_json(self.state_path, {
                "status": "continue",
                "phase": "",
                "summary": "",
                "next_task": "",
                "criteria": "",
                "last_checkpoint": "",
                "updated": _now(),
            })

    @staticmethod
    def _atomic_json(path: Path, value: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1), "utf-8")
        tmp.replace(path)

    def passport(self) -> dict:
        try:
            value = json.loads(self.passport_path.read_text("utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def state(self) -> dict:
        try:
            value = json.loads(self.state_path.read_text("utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def ensure_goal(self, goal: str) -> None:
        """Записать первую цель как черновик паспорта, не выдавая её за решение."""
        goal = (goal or "").strip()[:MAX_ITEM_CHARS]
        if not goal:
            return
        passport = self.passport()
        if not passport.get("goal"):
            passport["goal"] = goal
            passport["updated"] = _now()
            self._atomic_json(self.passport_path, passport)

    def all(self) -> list[dict]:
        rows: list[dict] = []
        try:
            lines = self.ledger_path.read_text("utf-8").splitlines()
        except OSError:
            return rows
        for line in lines:
            try:
                item = json.loads(line)
                if isinstance(item, dict) and item.get("kind") in KINDS:
                    rows.append(item)
            except json.JSONDecodeError:
                # Повреждённая строка не затирает остальной канон.
                continue
        return rows

    def active(self) -> list[dict]:
        rows = self.all()
        superseded = {str(row.get("supersedes")) for row in rows if row.get("supersedes")}
        return [row for row in rows if str(row.get("id")) not in superseded]

    def _append(self, item: dict) -> dict:
        with self.ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")
            fh.flush()
        return item

    def _validate_item(self, raw: dict, existing: list[dict]) -> dict:
        if not isinstance(raw, dict):
            raise ContinuityError("элемент состояния должен быть объектом")
        kind = str(raw.get("kind") or "").strip()
        if kind not in KINDS:
            raise ContinuityError(f"неизвестный kind: {kind}")
        text = str(raw.get("text") or "").strip()
        if not text or len(text) > MAX_ITEM_CHARS:
            raise ContinuityError(f"{kind}: text пустой или слишком длинный")
        key = str(raw.get("key") or "").strip()[:160]
        why = str(raw.get("why") or "").strip()[:MAX_WHY_CHARS]
        source = str(raw.get("source") or "").strip()[:MAX_SOURCE_CHARS]
        confidence = raw.get("confidence", 1.0)
        try:
            confidence = float(confidence)
        except (TypeError, ValueError):
            raise ContinuityError(f"{kind}: confidence должен быть числом")
        if kind in {"decision", "rejected"} and not why:
            raise ContinuityError(f"{kind}: нужно указать why")
        if kind == "finding" and (not source or not 0 < confidence <= 1):
            raise ContinuityError("finding: нужны source и confidence от 0 до 1")
        if kind != "finding":
            confidence = max(0.0, min(1.0, confidence))
        supersedes = raw.get("supersedes")
        if supersedes is not None:
            supersedes = str(supersedes).strip()
            if not any(str(item.get("id")) == supersedes for item in existing):
                raise ContinuityError(f"supersedes не найден: {supersedes}")
        rejected_keys = {
            str(item.get("key")) for item in existing
            if item.get("kind") == "rejected" and item.get("key")
        }
        if kind == "decision" and key in rejected_keys and not supersedes:
            raise ContinuityError(f"решение воскрешает отвергнутое: {key}")
        return {
            "id": str(raw.get("id") or uuid.uuid4().hex[:10]),
            "kind": kind,
            "text": text,
            "key": key,
            "why": why,
            "source": source,
            "confidence": confidence,
            "supersedes": supersedes,
            "ts": _now(),
        }

    def commit(self, delta: dict) -> dict:
        """Проверить и записать checkpoint; при ошибке канон не меняется."""
        if not isinstance(delta, dict):
            raise ContinuityError("checkpoint должен быть объектом")
        status = str(delta.get("status") or "continue").strip()
        if status not in STATUSES:
            raise ContinuityError(f"неизвестный status: {status}")
        raw_items = delta.get("items") or []
        if not isinstance(raw_items, list) or len(raw_items) > 24:
            raise ContinuityError("items должен быть списком максимум из 24 элементов")

        existing = self.all()
        # Сохраняем порядок и позволяем supersedes ссылаться на элемент,
        # записанный раньше в этой же дельте.
        validated = []
        seen = list(existing)
        for raw in raw_items:
            item = self._validate_item(raw, seen)
            validated.append(item)
            seen.append(item)

        artifact = delta.get("artifact")
        artifact_name = artifact_text = ""
        if artifact:
            if not isinstance(artifact, dict):
                raise ContinuityError("artifact должен быть объектом")
            artifact_name = _safe_id(artifact.get("name") or "artifact")
            artifact_text = str(artifact.get("text") or "")
            if not artifact_text or len(artifact_text) > MAX_ARTIFACT_CHARS:
                raise ContinuityError("artifact пустой или слишком большой")

        for item in validated:
            self._append(item)

        artifact_item = None
        if artifact:
            name = artifact_name
            text = artifact_text
            artifact_path = self.artifacts_dir / f"{name}-{uuid.uuid4().hex[:8]}.md"
            tmp = artifact_path.with_suffix(".tmp")
            tmp.write_text(text, "utf-8")
            tmp.replace(artifact_path)
            artifact_item = self._append({
                "id": uuid.uuid4().hex[:10], "kind": "artifact",
                "text": f"актуальная версия: {artifact_path.name}",
                "key": name, "why": "", "source": str(artifact_path),
                "confidence": 1.0, "supersedes": None, "ts": _now(),
            })

        checkpoint_id = uuid.uuid4().hex[:10]
        state = self.state()
        state.update({
            "status": status,
            "summary": str(delta.get("summary") or "")[:1200],
            "next_task": str(delta.get("next_task") or "")[:1200],
            "criteria": str(delta.get("criteria") or "")[:1200],
            "last_checkpoint": checkpoint_id,
            "updated": _now(),
        })
        self._atomic_json(self.state_path, state)
        return {
            "checkpoint": checkpoint_id,
            "status": status,
            "committed": [item["id"] for item in validated]
                          + ([artifact_item["id"]] if artifact_item else []),
            "state": state,
        }

    def brief(self, task: str = "", max_chars: int = MAX_BRIEF_CHARS) -> str:
        """Собрать короткий брифинг без пересказа hard-слоя."""
        self.ensure_goal(task)
        passport = self.passport()
        state = self.state()
        rows = self.active()
        hard = [row for row in rows if row.get("kind") in HARD_KINDS]
        findings = [row for row in rows if row.get("kind") in {"finding", "question"}]
        query = set(re.findall(r"[\wА-Яа-я]{3,}", (task or "").lower()))

        lines = ["КАНОН ПРОЕКТА (источник правды вне чата):"]
        if passport.get("goal"):
            lines.append("Цель: " + str(passport["goal"]))
        if passport.get("method"):
            lines.append("Метод: " + str(passport["method"]))
        if passport.get("terminology"):
            lines.append("Термины: " + ", ".join(map(str, passport["terminology"][:20])))
        lines.append("\nИНВАРИАНТЫ, РЕШЕНИЯ И ОТВЕРГНУТОЕ — НЕ ПЕРЕСКАЗЫВАТЬ:")
        for row in hard:
            suffix = f" — почему: {row['why']}" if row.get("why") else ""
            lines.append(f"- [{row['kind']}] {row.get('key') or row['id']}: {row['text']}{suffix}")

        ranked = sorted(findings, key=lambda row: (
            1 if query and query & set(re.findall(r"[\wА-Яа-я]{3,}",
                                                   (row.get("text", "") + " " + row.get("key", "")).lower())) else 0,
            float(row.get("confidence", 0)),
        ), reverse=True)
        if ranked:
            lines.append("\nНАХОДКИ И ВОПРОСЫ (источник обязателен):")
            for row in ranked[:12]:
                source = row.get("source") or "источник не указан"
                lines.append(f"- [{row['kind']}; confidence={row.get('confidence', 0):.2f}] "
                             f"{row['text']} — источник: {source}")
        if state.get("summary") or state.get("next_task"):
            lines.append("\nТЕКУЩЕЕ СОСТОЯНИЕ:")
            if state.get("summary"):
                lines.append(str(state["summary"]))
            if state.get("next_task"):
                lines.append("Следующий шаг: " + str(state["next_task"]))
            if state.get("criteria"):
                lines.append("Критерий: " + str(state["criteria"]))

        text = "\n".join(lines)
        # Hard-слой не режем молча: если канон слишком велик, не выдаём
        # ложный «компактный» пересказ — модель должна попросить человека.
        hard_text = "\n".join(lines[:len(hard) + 5])
        if len(hard_text) > max_chars:
            raise ContinuityError("инварианты проекта не помещаются в брифинг")
        return text[:max_chars]


def ledger_for(project_id: str) -> ContinuityLedger:
    return ContinuityLedger(project_id)
