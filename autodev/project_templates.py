"""Local, reusable project policy templates."""

from dataclasses import dataclass
import json
from pathlib import Path
from uuid import uuid4

from .model_failover import atomic_write_json
from .opencode_models import model_preferences, validate_ranking
from .routing import desktop_lock

MAX_TEMPLATES = 100


@dataclass(frozen=True)
class ProjectTemplates:
    data: Path

    @property
    def path(self) -> Path:
        return self.data / "project-templates.json"

    def read(self) -> dict:
        try:
            result = json.loads(self.path.read_bytes())
        except FileNotFoundError:
            return {}
        if not isinstance(result, dict):
            raise ValueError("The local project templates could not be read.")
        return result

    def list(self) -> list[dict]:
        return sorted(({"id": key, "name": item["name"]} for key, item in self.read().items()),
                      key=lambda item: item["name"].casefold())

    def load(self, identifier: str) -> dict:
        if not isinstance(identifier, str) or identifier not in (templates := self.read()):
            raise ValueError("Choose an existing project template.")
        return templates[identifier]

    def save(self, name: str, project: dict, root: Path) -> dict:
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
            raise ValueError("Enter a template name of up to 80 characters.")
        opencode = project["opencode"]
        settings = opencode["settings"]
        models = model_preferences(root, project["id"], defaults=project.get("initial_model_preferences"))
        rankings = dict(models["rankings"])
        if settings.get("model_preferred"):
            rankings.setdefault("", validate_ranking(settings["model_preferred"], opencode["provider"]))
        template = {
            "name": name.strip(),
            "provider": opencode["provider"],
            "plan": project.get("approved_readonly_plan", []),
            "publish_worker_answer": project.get("publish_worker_answer") is True,
            "allow_dynamic_code_corrections": project.get("allow_dynamic_code_corrections") is True,
            "allow_dynamic_readonly_corrections": project.get("allow_dynamic_readonly_corrections") is True,
            "model_preferences": {"rankings": rankings,
                                  "ollama_fallback": models["ollama_fallback"] or settings.get("ollama_fallback") is True},
        }
        if project.get("publish_changes") is True:
            template["code_policy"] = {"paths": project.get("approved_code_paths", []),
                                       "checks": project.get("approved_checks", [])}
        with desktop_lock(self.data / "project-templates.lock"):
            stored = self.read()
            if len(stored) >= MAX_TEMPLATES:
                raise ValueError("AutoDev has reached the local template limit.")
            if any(item["name"].casefold() == template["name"].casefold() for item in stored.values()):
                raise ValueError("A template already uses that name.")
            key = uuid4().hex
            atomic_write_json(self.path, {**stored, key: template})
        return {"id": key, "name": template["name"]}


def project_model_defaults(template: dict, project: dict) -> dict:
    preferences = template["model_preferences"]
    provider = project["opencode"]["provider"]
    if template["provider"] != provider:
        raise ValueError("Use the template's model provider or clear the selected template.")
    tasks = {entry["task_id"] for entry in project.get("approved_readonly_plan", [])}
    return {"rankings": {key: validate_ranking(models, provider)
                         for key, models in preferences["rankings"].items() if key == "" or key in tasks},
            "ollama_fallback": preferences["ollama_fallback"] is True}
