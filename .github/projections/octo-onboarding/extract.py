"""Read Octo's onboarding entry points and their calls without importing Octo."""

import ast
from pathlib import Path

from projections import request, result

COMMON = "packages/common/agentteam_common"
COMMANDS = {
    "_run_detect": "detect",
    "_run_approve_manifest": "approve-manifest",
    "_run_plan_runtime": "plan-runtime",
}
FUNCTIONS = {
    "cli.py": COMMANDS,
    "detect_repo.py": {"detect_repository": "Scan committed source"},
    "manifest.py": {"compile_manifest": "Build manifest with provenance"},
    "manifest_approval.py": {
        "stage": "Stage pending digest",
        "approve": "Record approval for pending digest",
        "allows": "Check current approval",
    },
    "runtime_plan.py": {"compile_runtime_plan": "Compile offline runtime plan"},
}
APPROVAL_FILES = {
    "stage": {"pending.json": "stages", "approved.json": "revokes on change"},
    "approve": {"pending.json": "checks", "approved.json": "writes"},
    "allows": {"pending.json": "checks", "approved.json": "checks"},
}


def evidence(file, line):
    return [{"kind": "file", "source": file, "location": {"line": line}}]


def call_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def extract():
    if not request.subject_exists(f"{COMMON}/detect_repo.py"):
        result(entities={})
        return

    files = set(request.files())
    root = Path(request.root)
    functions = {}
    for filename, selected in FUNCTIONS.items():
        file = f"{COMMON}/{filename}"
        if file not in files:
            continue
        tree = ast.parse((root / file).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in selected:
                functions[node.name] = (node, file, selected[node.name])

    entities = {}
    relationships = {}
    for name, (node, file, label) in functions.items():
        is_command = name in COMMANDS
        entities[name] = {
            "kind": "CLI command" if is_command else "operation",
            "label": label if is_command else name,
            "data": {} if is_command else {"purpose": label},
            "evidence": evidence(file, node.lineno),
        }
        approval_files = APPROVAL_FILES.get(name, {})
        for expression in ast.walk(node):
            if isinstance(expression, ast.Call):
                target = call_name(expression.func)
                if target in functions:
                    relationships.setdefault(
                        f"{name}->{target}",
                        {
                            "kind": "calls",
                            "from": name,
                            "to": target,
                            "evidence": evidence(file, expression.lineno),
                        },
                    )
            if isinstance(expression, ast.Constant) and isinstance(
                expression.value, str
            ):
                filename = expression.value
                if filename in approval_files:
                    entities.setdefault(
                        filename,
                        {
                            "kind": "approval file",
                            "label": filename,
                            "evidence": evidence(file, expression.lineno),
                        },
                    )
                    relationships[f"{name}->{filename}"] = {
                        "kind": approval_files[filename],
                        "from": name,
                        "to": filename,
                        "evidence": evidence(file, expression.lineno),
                    }

    result(entities=entities, relationships=relationships)


extract()
