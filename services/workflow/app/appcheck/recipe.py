"""Work out how to run a repository. Nothing here starts a process.

Order: the owner's `octo.yaml`, a compose file, a Dockerfile, then the usual
ways to start a Node, Python or static app.
"""

from __future__ import annotations

import json
import re
from base64 import b64encode
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from agentteam_common import is_safe_relative_path

COMPOSE_NAMES = (
    "compose.yaml",
    "compose.yml",
    "docker-compose.yaml",
    "docker-compose.yml",
)
CONFIG_NAME = "octo.yaml"
_CONFIG_KEYS = {
    "dir", "dockerfile", "install", "build", "start", "port", "env", "notes", "flows",
}
_SKIP_DIRS = {"node_modules", ".git", "dist", "build", ".venv", "venv", "docs", "tests", "test"}
_LINE_BREAK = re.compile(r"[\r\n]")


class RecipeError(ValueError):
    """The repo cannot be started without more information from its owner."""


@dataclass(frozen=True)
class Recipe:
    kind: str
    root: str = "."
    dockerfile: str = ""  # path inside the tree
    generated: str = ""  # Dockerfile text, when octo writes its own
    compose_file: str = ""
    # The compose file only starts databases and the like; the app runs beside it.
    sidecars_only: bool = False
    ports: tuple[int, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    flows: tuple[str, ...] = ()
    notes: str = ""


# Serves a built single-page app the way a static host does: files, and the front page
# for any other address. Nothing here answers a form or an API call.
_STATIC_SERVER = """
const fs = require('fs'), http = require('http'), path = require('path');
const root = ['dist', 'build', 'out'].flatMap((name) => [name, ...(fs.existsSync(name) ? fs.readdirSync(name, {recursive: true}).map((sub) => path.join(name, sub)) : [])])
  .find((name) => fs.existsSync(path.join(name, 'index.html')));
if (process.argv[2] === 'find') process.exit(root ? 0 : 1);
const types = {'.html': 'text/html', '.js': 'text/javascript', '.mjs': 'text/javascript', '.css': 'text/css', '.json': 'application/json', '.svg': 'image/svg+xml', '.wasm': 'application/wasm'};
http.createServer((request, response) => {
  if (!['GET', 'HEAD'].includes(request.method)) { response.writeHead(405); response.end(); return; }
  const wanted = path.join(root, path.normalize('/' + decodeURIComponent(request.url.split('?')[0])));
  const file = [wanted, path.join(wanted, 'index.html')].find((name) => fs.existsSync(name) && fs.statSync(name).isFile());
  if (!file && path.extname(wanted)) { response.writeHead(404); response.end(); return; }
  const served = file || path.join(root, 'index.html');
  response.writeHead(200, {'Content-Type': types[path.extname(served)] || 'application/octet-stream'});
  fs.createReadStream(served).pipe(response);
}).listen(Number(process.argv[2]), '0.0.0.0');
"""
# Dev servers that only serve a page. If the script also starts a backend, the built
# page alone would not be the whole app.
_PAGE_ONLY = re.compile(
    r"(?:npx\s+)?(?:vite(?:\s+(?:dev|serve))?|react-scripts start|vue-cli-service serve|ng serve|astro dev"
    r"|parcel(?:\s+serve)?|webpack(?:-dev-server|\s+serve))(?:\s+[^&|;]*)?"
)


def production_recipe(tree: Path) -> Recipe | None:
    """The same app as its visitors get it, when `find_recipe` runs its dev server."""
    recipe = find_recipe(tree)
    config = _read_config(tree)
    if recipe.kind != "node" or "start" in config:
        return None
    base = tree / recipe.root
    scripts = _package(base).get("scripts")
    if not isinstance(scripts, dict) or "build" not in scripts:
        return None
    # Hosts give these to the build. They are the repo's own example values.
    settings = "".join(
        f"ENV {key}={json.dumps(value).replace('$', chr(92) + '$')}\n" for key, value in recipe.env.items()
    )
    proxied = "proxy" in _package(base) or any(
        "proxy" in path.read_text(encoding="utf-8", errors="replace") for path in base.glob("*.config.*") if path.is_file()
    )
    if _PAGE_ONLY.fullmatch(str(scripts.get("dev", scripts.get("start", ""))).strip()):
        if proxied:
            return None
        text = _node_dockerfile(base, {**config, "start": "true", "build": config.get("build") or _script(base, "build")})
        port = recipe.ports[0] if recipe.ports else 8000
        server = b64encode(_STATIC_SERVER.encode()).decode()
        text = text.rsplit("CMD ", 1)[0] + (
            f"RUN echo {server} | base64 -d > /octo-serve.cjs && node /octo-serve.cjs find\n"
            + _command(f"node /octo-serve.cjs {port}")
        )
        ports: tuple[int, ...] = (port,)
    elif "dev" in scripts and "start" in scripts:
        text = _node_dockerfile(
            base, {**config, "start": _script(base, "start"), "build": config.get("build") or _script(base, "build")}
        )
        ports = recipe.ports
    else:
        return None
    return replace(recipe, generated=text.replace("COPY . .\n", f"{settings}COPY . .\n", 1), ports=ports)


def find_recipe(tree: Path) -> Recipe:
    config = _read_config(tree)
    root = str(config.get("dir", "."))
    base = tree if root == "." else tree / root
    if not base.is_dir():
        raise RecipeError(f"{CONFIG_NAME}: dir {root} does not exist")
    port = config.get("port")
    env = {**_example_env(base), **config.get("env", {})}
    common: dict[str, Any] = {
        "env": env,
        "flows": tuple(config.get("flows", ())),
        "notes": str(config.get("notes", ""))[:1000],
    }
    ports = (port,) if port else ()

    if "dockerfile" in config:
        path = _join(root, config["dockerfile"])
        if not (tree / path).is_file():
            raise RecipeError(f"{CONFIG_NAME}: {path} does not exist")
        return Recipe("dockerfile", root, dockerfile=path, ports=ports, **common)
    for name in COMPOSE_NAMES:
        if not (base / name).is_file():
            continue
        has_app = _compose_has_app(base / name)
        if has_app and "start" not in config:
            return Recipe("compose", root, compose_file=_join(root, name), ports=ports, **common)
        if has_app is False:
            common |= {"compose_file": _join(root, name), "sidecars_only": True}
        break
    if "start" not in config and (base / "Dockerfile").is_file():
        return Recipe("dockerfile", root, dockerfile=_join(root, "Dockerfile"), ports=ports, **common)
    if (base / "package.json").is_file():
        text = _node_dockerfile(base, config)
        if text:
            return Recipe("node", root, generated=text, ports=ports, **common)
    if any((base / name).is_file() for name in ("requirements.txt", "pyproject.toml", "manage.py", "Pipfile")) or (
        "start" in config and not (base / "package.json").is_file()
    ) or _python_start(base):
        return Recipe("python", root, generated=_python_dockerfile(base, config), ports=ports, **common)
    if (base / "index.html").is_file():
        text = "FROM python:3.12-slim\nWORKDIR /app\nCOPY . .\n" + _command("python -m http.server 8000")
        return Recipe("static", root, generated=text, ports=ports or (8000,), **common)
    if root == ".":
        nested = _nested_app(tree)
        if nested:
            raise RecipeError(
                f"the app seems to live in {nested}/. Add an {CONFIG_NAME} with `dir: {nested}`"
            )
    raise RecipeError(
        f"octo could not tell how to start this app. Add an {CONFIG_NAME} with `start:` "
        "(the command that starts it) or a Dockerfile"
    )


def _read_config(tree: Path) -> dict[str, Any]:
    path = tree / CONFIG_NAME
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, UnicodeDecodeError) as error:
        raise RecipeError(f"{CONFIG_NAME} is not valid YAML") from error
    if not isinstance(data, dict):
        raise RecipeError(f"{CONFIG_NAME} must be a mapping")
    unknown = sorted(str(key) for key in data.keys() - _CONFIG_KEYS)
    if unknown:
        raise RecipeError(f"{CONFIG_NAME} has unknown keys: {', '.join(unknown)}")
    for key in ("dir", "dockerfile"):
        if key in data and not (
            isinstance(data[key], str) and (data[key] == "." or is_safe_relative_path(data[key]))
        ):
            raise RecipeError(f"{CONFIG_NAME}: {key} must be a path inside the repo")
    for key in ("install", "build", "start"):
        if key in data and (
            not isinstance(data[key], str) or not data[key].strip() or _LINE_BREAK.search(data[key])
        ):
            raise RecipeError(f"{CONFIG_NAME}: {key} must be a one-line command")
    port = data.get("port")
    if port is not None and (type(port) is not int or not 1 <= port <= 65535):
        raise RecipeError(f"{CONFIG_NAME}: port must be a port number")
    env = data.get("env", {})
    if not isinstance(env, dict) or any(
        not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(key)) for key in env
    ):
        raise RecipeError(f"{CONFIG_NAME}: env must map names to values")
    data["env"] = {str(key): "" if value is None else str(value) for key, value in env.items()}
    flows = data.get("flows", [])
    if not isinstance(flows, list) or any(not isinstance(flow, str) or not flow.strip() for flow in flows):
        raise RecipeError(f"{CONFIG_NAME}: flows must be a list of sentences")
    data["flows"] = [" ".join(flow.split())[:300] for flow in flows]
    return data


def _join(root: str, name: str) -> str:
    return PurePosixPath(root, name).as_posix()


def _command(start: str) -> str:
    return f"CMD {json.dumps(['sh', '-c', start])}\n"


def _example_env(base: Path) -> dict[str, str]:
    """Example values the repo itself ships. They are placeholders, not secrets."""
    for name in (".env.example", ".env.sample", "env.example"):
        path = base / name
        if not path.is_file():
            continue
        values = {}
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            matched = re.fullmatch(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)", line)
            if matched:
                value = matched[2].strip()
                quoted = re.match(r"""(["'])(.*?)\1""", value)
                value = quoted[2] if quoted else re.split(r"\s+#", value)[0].strip()
                if value:
                    values[matched[1]] = value
        return values
    return {}


def _compose_has_app(path: Path) -> bool | None:
    """False when it only starts databases and the like, None when unreadable."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError):
        return None
    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, dict):
        return None
    return any(
        isinstance(service, dict) and service.get("build") for service in services.values()
    )


def _package(base: Path) -> dict[str, Any]:
    try:
        data = json.loads((base / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise RecipeError("package.json is not valid JSON") from error
    return data if isinstance(data, dict) else {}


def _node_tool(base: Path) -> tuple[str, str]:
    """The package manager the repo uses, and its lock file."""
    lock = next(
        (name for name in ("pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb", "package-lock.json")
         if (base / name).is_file()),
        "",
    )
    return {"pnpm-lock.yaml": "pnpm", "yarn.lock": "yarn", "bun.lock": "bun", "bun.lockb": "bun"}.get(lock, "npm"), lock


def _script(base: Path, name: str) -> str:
    return f"{_node_tool(base)[0]} run {name}"


def _node_dockerfile(base: Path, config: dict[str, Any]) -> str:
    package = _package(base)
    scripts = package.get("scripts") if isinstance(package.get("scripts"), dict) else {}
    tool, lock = _node_tool(base)
    install = config.get("install") or {
        "pnpm": "pnpm install --frozen-lockfile",
        "yarn": "yarn install --immutable || yarn install --frozen-lockfile",
        "bun": "bun install --frozen-lockfile",
        "npm": "npm ci" if lock else "npm install",
    }[tool]
    build = config.get("build")
    start = config.get("start")
    if not start:
        # The dev server is what the owner runs, needs no build and keeps
        # readable errors, so prefer it when a start script needs a build.
        if "start" in scripts and "build" not in scripts:
            start = f"{tool} run start"
        elif "dev" in scripts:
            start = f"{tool} run dev"
        elif "start" in scripts:
            start = f"{tool} run start"
            build = build or f"{tool} run build"
        else:
            main = next(
                (name for name in (package.get("main"), "server.js", "app.js", "index.js", "src/server.js", "src/index.js")
                 if isinstance(name, str) and is_safe_relative_path(name) and (base / name).is_file()),
                None,
            )
            if main is None:
                return ""
            start = f"node {main}"
    lines = [
        "FROM node:22-bookworm-slim",
        "WORKDIR /app",
        "ENV CI=1 NEXT_TELEMETRY_DISABLED=1",
    ]
    if tool in {"pnpm", "yarn"}:
        lines += ["ENV COREPACK_ENABLE_DOWNLOAD_PROMPT=0", "RUN corepack enable"]
    elif tool == "bun":
        lines.append("RUN npm install -g bun")
    lines += ["COPY . .", f"RUN {install}"]
    if build:
        lines.append(f"RUN {build}")
    return "\n".join(lines) + "\n" + _command(start)


def _python_start(base: Path) -> str:
    procfile = base / "Procfile"
    if procfile.is_file():
        matched = re.search(r"^web:\s*(.+)$", procfile.read_text(encoding="utf-8", errors="replace"), re.MULTILINE)
        if matched:
            return matched[1].strip()
    if (base / "manage.py").is_file():
        return "python manage.py migrate --noinput && python manage.py runserver 0.0.0.0:8000"
    candidates = [
        path
        for path in sorted(base.rglob("*.py"), key=lambda item: (len(item.parts), item.name))
        if not _SKIP_DIRS & set(path.relative_to(base).parts[:-1]) and not path.name.startswith("test_")
    ][:200]
    for path in candidates:
        text = path.read_text(encoding="utf-8", errors="replace")
        relative = path.relative_to(base)
        module = ".".join(relative.with_suffix("").parts).removesuffix(".__init__")
        if "import streamlit" in text and len(relative.parts) == 1:
            return f"streamlit run {relative} --server.port 8000 --server.headless true"
        matched = re.search(r"^(\w+)\s*(?::\s*\w+\s*)?=\s*(FastAPI|Starlette|Flask)\(", text, re.MULTILINE)
        if matched and matched[2] == "Flask":
            return f"python -m flask --app {module}:{matched[1]} run --host 0.0.0.0 --port 8000"
        if matched:
            return f"python -m uvicorn {module}:{matched[1]} --host 0.0.0.0 --port 8000"
        if re.search(r"^def create_app\(", text, re.MULTILINE) and "Flask(" in text:
            return f"python -m flask --app {module} run --host 0.0.0.0 --port 8000"
    for path in candidates:
        relative = path.relative_to(base)
        text = path.read_text(encoding="utf-8", errors="replace")
        if len(relative.parts) == 1 and "__main__" in text and re.search(r"http\.server|\.run\(|serve", text):
            return f"python {relative}"
    return ""


def _python_dockerfile(base: Path, config: dict[str, Any]) -> str:
    start = config.get("start") or _python_start(base)
    if not start:
        raise RecipeError(
            f"octo could not find how this Python app starts. Add an {CONFIG_NAME} with `start:`"
        )
    install = config.get("install")
    if not install:
        if (base / "requirements.txt").is_file():
            install = "pip install --no-cache-dir -r requirements.txt"
        elif (base / "uv.lock").is_file():
            install = "pip install --no-cache-dir uv && uv export --frozen --no-emit-project -o /tmp/requirements.txt && pip install --no-cache-dir -r /tmp/requirements.txt"
        elif (base / "pyproject.toml").is_file():
            install = "pip install --no-cache-dir ."
        elif (base / "Pipfile").is_file():
            install = "pip install --no-cache-dir pipenv && pipenv install --system --skip-lock"
    server = "uvicorn" if "uvicorn" in start and not config.get("start") else ""
    lines = ["FROM python:3.12-slim", "WORKDIR /app", "ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app", "COPY . ."]
    if install:
        lines.append(f"RUN {install}")
    if server:
        lines.append(f"RUN python -c 'import {server}' || pip install --no-cache-dir {server}")
    if config.get("build"):
        lines.append(f"RUN {config['build']}")
    return "\n".join(lines) + "\n" + _command(start)


def _nested_app(tree: Path) -> str:
    for path in sorted(tree.glob("*/")):
        if path.name not in _SKIP_DIRS and any(
            (path / name).is_file() for name in ("Dockerfile", "package.json", "manage.py", "index.html")
        ):
            return path.name
    return ""
