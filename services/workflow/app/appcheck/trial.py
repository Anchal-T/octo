"""Try a model on an app before the live backend uses it. Prints what it found and what it cost.

    uv run --env-file .env python -m services.workflow.app.appcheck.trial \\
        gpt-6-luna path/to/app --price-in 0.10 --price-out 0.50

Needs Docker, the octo-tools image, and the token and address of the Neon AI Gateway in
NEON_AI_GATEWAY_TOKEN and NEON_AI_GATEWAY_BASE_URL. All four roles use the model. Nothing is
pushed: fixes are written to a folder, as `appcheck.local` does.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

import httpx
from agentteam_contracts import ModelCallRequest, ModelOutcome

from .local import _model_client, check_folder

ROLES = ("TRIAGER", "REPRODUCER", "FIXER", "TESTER")
MAX_TOKENS = 8000  # a reasoning model thinks inside this too


def reported_name(http: httpx.Client, base_url: str, token: str, model: str) -> tuple[str, int, int]:
    """The name the gateway puts on this model's answers, and the tokens in and out that asking took.

    octo refuses answers from any other name.
    """
    response = http.post(
        f"{base_url}/chat/completions", headers={"Authorization": f"Bearer {token}"}, timeout=60,
        json={"model": model, "messages": [{"role": "user", "content": "Say ok."}], "max_tokens": 1000},
    )
    if response.status_code != 200:
        raise SystemExit(f"Neon answered {response.status_code}: {response.text[:300]}")
    answer = response.json()
    usage = answer.get("usage") or {}
    return str(answer["model"]), usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)


def cost(tokens_in: int, tokens_out: int, price_in: float | None, price_out: float | None) -> str:
    if price_in is None or price_out is None:
        return "cost not known: give --price-in and --price-out"
    return f"${(tokens_in * price_in + tokens_out * price_out) / 1_000_000:.3f}"


def pool_file(base_url: str, model: str, reported: str) -> str:
    name = json.dumps(model)
    return f"""\
[pools.neon]
base_url = {json.dumps(base_url)}
key_env = "NEON_AI_GATEWAY_TOKEN"
allowed_models = [{name}]
adapter = "neon"
[pools.neon.reported_as]
{name} = {json.dumps(reported)}
[pools.neon.limits]
tpm = 150000
[pools.neon.omit_sampling]
{name} = ["temperature", "top_p"]
"""


def settings_for(folder: Path, base_url: str, model: str, reported: str) -> dict[str, str]:
    pools = folder / "pools.toml"
    pools.write_text(pool_file(base_url, model, reported), encoding="utf-8")
    values = {
        "MODEL_POOLS_FILE": str(pools),
        "MODELS_SQLITE_PATH": str(folder / "models.sqlite"),
        "MODELS_ALLOWED_HOSTS": f"https://api.groq.com,{base_url.removesuffix('/v1')}",
    }
    for role in ROLES:
        values |= {f"{role}_POOL": "neon", f"{role}_MODEL": model, f"{role}_MAX_TOKENS": str(MAX_TOKENS)}
    return values


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("model")
    parser.add_argument("folder", type=Path)
    parser.add_argument("--out", type=Path, default=Path("octo-findings"))
    parser.add_argument("--price-in", type=float, help="dollars per million tokens read")
    parser.add_argument("--price-out", type=float, help="dollars per million tokens written")
    options = parser.parse_args()
    if not (options.folder / ".git").exists():
        parser.error(f"{options.folder} is not a git repository")
    token = os.environ.get("NEON_AI_GATEWAY_TOKEN", "").strip()
    base_url = os.environ.get("NEON_AI_GATEWAY_BASE_URL", "").strip().rstrip("/")
    if not token or not base_url.startswith("https://"):
        parser.error("set NEON_AI_GATEWAY_TOKEN and NEON_AI_GATEWAY_BASE_URL")
    base_url = f"{base_url.removesuffix('/v1')}/v1"

    with httpx.Client() as http:
        reported, asked_in, asked_out = reported_name(http, base_url, token, options.model)
    os.environ.pop("MODELS_FREE_HOSTS", None)
    os.environ |= settings_for(Path(tempfile.mkdtemp(prefix="octo-trial-")), base_url, options.model, reported)
    call = _model_client()
    spent = {"calls": 1, "failed": 0, "in": asked_in, "out": asked_out}  # asking for the name is a paid call too

    def counted(request: ModelCallRequest) -> ModelOutcome:
        outcome = call(request)
        spent["calls"] += 1
        spent["failed"] += outcome.outcome == "failed"
        spent["in"] += outcome.tokens_in
        spent["out"] += outcome.tokens_out
        return outcome

    result = asyncio.run(
        check_folder(
            options.folder, model=counted, flows=[], out=options.out,
            say=lambda line: print(line, file=sys.stderr, flush=True),
        )
    )
    print(f"\n{options.model}: {result.status}" + (f" ({result.reason})" if result.reason else ""))
    for finding in result.findings:
        print(f"  {finding.status}: {finding.title}")
    print(f"  {spent['calls']} calls, {spent['failed']} failed, {spent['in']:,} tokens in, {spent['out']:,} out, {cost(spent['in'], spent['out'], options.price_in, options.price_out)}")
    print(f'  for reported_as: "{options.model}" = "{reported}"')
    return 0 if result.status == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
