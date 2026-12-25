import json

import pytest

from services.workflow.app.appcheck.launch import clean_compose
from services.workflow.app.appcheck.recipe import RecipeError, find_recipe


def write(tree, **files):
    for name, text in files.items():
        path = tree / name.replace("__", "/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if isinstance(text, str) else json.dumps(text))
    return tree


@pytest.mark.parametrize(
    ("files", "kind", "words"),
    [
        ({"package.json": {"scripts": {"dev": "vite", "build": "vite build"}}}, "node", ["npm install", "npm run dev"]),
        ({"package.json": {"scripts": {"start": "node x"}}, "pnpm-lock.yaml": ""}, "node", ["pnpm install", "pnpm run start"]),
        ({"package.json": {"main": "app.js"}, "app.js": ""}, "node", ["node app.js"]),
        ({"manage.py": "", "requirements.txt": "django"}, "python", ["migrate", "runserver"]),
        ({"api__main.py": "app = FastAPI()\n"}, "python", ["uvicorn api.main:app"]),
        ({"web.py": "site = Flask(__name__)\n"}, "python", ["flask --app web:site"]),
        ({"Procfile": "web: gunicorn shop.wsgi", "requirements.txt": ""}, "python", ["gunicorn shop.wsgi"]),
        ({"index.html": "<h1>hi</h1>"}, "static", ["http.server 8000"]),
    ],
)
def test_common_apps_need_no_setup(tmp_path, files, kind, words):
    recipe = find_recipe(write(tmp_path, **files))
    assert recipe.kind == kind
    assert all(word in recipe.generated for word in words), recipe.generated


def test_owner_settings_win_and_example_values_fill_the_environment(tmp_path):
    write(
        tmp_path,
        **{
            "octo.yaml": "start: ./go.sh\nport: 4000\nenv: {MODE: demo}\nflows: ['add  a recipe']\nnotes: a cookbook\n",
            ".env.example": 'SECRET_KEY="example" # change me\nMODE=prod\nEMPTY=\n',
            "Dockerfile": "FROM scratch",
        },
    )
    recipe = find_recipe(tmp_path)
    assert "./go.sh" in recipe.generated
    assert recipe.ports == (4000,)
    assert recipe.env == {"SECRET_KEY": "example", "MODE": "demo"}
    assert recipe.flows == ("add a recipe",)


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"README.md": "a library"}, "could not tell how to start"),
        ({"web__package.json": {"scripts": {"dev": "vite"}}}, "dir: web"),
        ({"octo.yaml": "dir: ../other"}, "inside the repo"),
        ({"octo.yaml": "strat: x"}, "unknown keys: strat"),
        ({"octo.yaml": "start: |\n  a\n  RUN evil\n"}, "one-line"),
    ],
)
def test_unclear_repos_say_what_the_owner_can_add(tmp_path, files, message):
    with pytest.raises(RecipeError, match=message):
        find_recipe(write(tmp_path, **files))


def test_compose_loses_everything_that_reaches_the_host(tmp_path):
    write(
        tmp_path,
        **{
            "compose.yaml": """
services:
  web:
    build: .
    image: postgres:16
    privileged: true
    network_mode: host
    pid: host
    cap_add: [SYS_ADMIN]
    devices: ["/dev/sda:/dev/sda"]
    ports: ["8000:80"]
    environment: [TOKEN, "MODE=dev"]
    volumes: ["./data:/data", "cache:/cache"]
  debug: {image: x, profiles: [debug]}
""",
            "data__a.txt": "a",
            ".env.example": "TOKEN=example",
        },
    )
    services, mounts = clean_compose(tmp_path, find_recipe(tmp_path))
    assert set(services) == {"web"}
    assert set(services["web"]) == {"build", "ports", "environment", "depends_on", "networks"}
    assert services["web"]["environment"] == {"TOKEN": "example", "MODE": "dev"}
    assert mounts == {"web": [(tmp_path / "data", "/data")]}


@pytest.mark.parametrize("source", ["/etc", "/var/run/docker.sock", "~/.ssh", "$HOME"])
def test_compose_cannot_mount_the_host(tmp_path, source):
    write(tmp_path, **{"compose.yaml": f"services: {{web: {{build: ., volumes: ['{source}:/x']}}}}"})
    with pytest.raises(RecipeError, match="won't do"):
        clean_compose(tmp_path, find_recipe(tmp_path))


def test_compose_cannot_leave_the_repo(tmp_path):
    write(tmp_path, **{"compose.yaml": "services: {web: {build: ../..}}"})
    with pytest.raises(RecipeError, match="outside the repo"):
        clean_compose(tmp_path, find_recipe(tmp_path))
