"""Project Octo's declared Compose services and named volumes."""

from pathlib import Path
from urllib.parse import urlsplit

import yaml
from projections import request, result

COMPOSE = "deploy/compose.yaml"
EVIDENCE = [{"kind": "file", "source": COMPOSE}]


def environment_entries(environment):
    if isinstance(environment, dict):
        return environment.items()
    return (entry.split("=", 1) for entry in environment if "=" in entry)


def service_references(service, services):
    for key, value in environment_entries(service.get("environment") or {}):
        if not isinstance(value, str) or "${" in value:
            continue
        if key.endswith("_URL") and value.startswith(("http://", "https://")):
            target = urlsplit(value).hostname
        elif key.endswith("_HOST"):
            target = value
        else:
            continue
        if target in services:
            yield key, target


def extract():
    if not request.subject_exists(COMPOSE):
        result(schema="architecture/v0", entities={}, relationships={})
        return

    compose = yaml.safe_load((Path(request.root) / COMPOSE).read_text(encoding="utf-8"))
    services = compose.get("services") or {}
    volumes = compose.get("volumes") or {}
    entities = {}
    relationships = {}

    def relate(kind, source, target, label, data=None):
        relationships[f"{kind}:{source}->{target}:{label}"] = {
            "kind": kind,
            "from": source,
            "to": target,
            "label": label,
            "data": data or {},
            "evidence": EVIDENCE,
        }

    for name in volumes:
        entities[f"volume:{name}"] = {
            "kind": "named volume",
            "label": name,
            "evidence": EVIDENCE,
        }

    for name, service in services.items():
        service_id = f"service:{name}"
        data = {}
        if isinstance(service.get("build"), dict):
            data["dockerfile"] = service["build"].get("dockerfile", "Dockerfile")
        if "image" in service:
            data["image"] = service["image"]
        if "profiles" in service:
            data["profiles"] = ", ".join(service["profiles"])
        entities[service_id] = {
            "kind": "service",
            "label": name,
            "data": data,
            "evidence": EVIDENCE,
        }

        dependencies = service.get("depends_on") or []
        for dependency in dependencies:
            condition = None
            if isinstance(dependencies, dict):
                condition = dependencies[dependency].get("condition")
            relate(
                "starts after",
                service_id,
                f"service:{dependency}",
                "starts after",
                {"condition": condition} if condition else None,
            )

        for key, target in service_references(service, services):
            relate("configures connection", service_id, f"service:{target}", key)

        for mount in service.get("volumes") or []:
            if isinstance(mount, str):
                volume, _, target = mount.partition(":")
                target = target.split(":", 1)[0]
            else:
                volume, target = mount.get("source"), mount.get("target")
            if volume in volumes:
                relate("mounts", service_id, f"volume:{volume}", target)

    result(schema="architecture/v0", entities=entities, relationships=relationships)


extract()
