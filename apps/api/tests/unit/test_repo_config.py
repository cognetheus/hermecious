"""Committed configuration stays in step with the code that reads it.

- `.env.example` declares every setting the code reads and nothing the code ignores (secrets rule 5).
- Compose passes every setting through to the app containers, so a value set in `.env` takes effect.
- Every `SecretStr` setting has a name the `scripts/verify-setup.sh` secret rule forces to stay empty.
- No Docker build context can pick up an env file at any depth.
"""

import re
import typing
from pathlib import Path

import pytest
from pydantic import SecretStr

from app.core.settings import Settings

ROOT = Path(__file__).parents[4]
# Built by Compose from POSTGRES_* (never declared directly in the template).
COMPOSE_BUILT = {"DATABASE_URL", "REDIS_URL"}
# Owner-reviewed live discovery is passed per run with `docker compose run -e` (discovery-sources runbook).
PER_RUN_ONLY = re.compile(r"^HERMECIOUS_OSM_")


def _aliases() -> set[str]:
    names: set[str] = set()
    for name, field in Settings.model_fields.items():
        alias = field.validation_alias
        names.add(alias if isinstance(alias, str) else name.upper())
    return names


def _template() -> tuple[set[str], set[str]]:
    active: set[str] = set()
    commented: set[str] = set()
    for line in (ROOT / ".env.example").read_text().splitlines():
        if m := re.match(r"^([A-Z][A-Z0-9_]*)=", line):
            active.add(m.group(1))
        elif m := re.match(r"^#\s*([A-Z][A-Z0-9_]*)=", line):
            commented.add(m.group(1))
    return active, commented


def test_env_template_declares_every_setting_the_code_reads() -> None:
    active, commented = _template()
    missing = sorted(_aliases() - COMPOSE_BUILT - active - commented)
    assert missing == [], f"settings read by the code but absent from .env.example: {missing}"


def test_env_template_declares_nothing_the_code_or_compose_ignores() -> None:
    active, commented = _template()
    compose = (ROOT / "compose.yaml").read_text()
    used_by_compose = set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)", compose))
    dead = sorted((active | commented) - _aliases() - used_by_compose)
    assert dead == [], f".env.example declares variables nothing reads: {dead}"


def test_compose_passes_every_setting_to_the_app_containers() -> None:
    compose = (ROOT / "compose.yaml").read_text()
    passed = set(re.findall(r"^\s+([A-Z][A-Z0-9_]*): ", compose, flags=re.MULTILINE))
    expected = {a for a in _aliases() if not PER_RUN_ONLY.match(a)}
    missing = sorted(expected - passed)
    assert missing == [], f"settings that a value in .env can never reach under Compose: {missing}"


def test_every_secret_setting_must_stay_empty_in_the_template() -> None:
    script = (ROOT / "scripts" / "verify-setup.sh").read_text()
    m = re.search(r"^secret_name='([^']+)'$", script, flags=re.MULTILINE)
    assert m is not None
    secret_name = re.compile(m.group(1))
    secret_fields = []
    for name, field in Settings.model_fields.items():
        annotation = field.annotation
        if annotation is SecretStr or SecretStr in typing.get_args(annotation):
            alias = field.validation_alias
            secret_fields.append(alias if isinstance(alias, str) else name.upper())
    assert "HERMECIOUS_WHATSAPP_TEST_RECIPIENTS" in secret_fields  # personal data, not only credentials
    unguarded = sorted(a for a in secret_fields if not secret_name.search(a))
    assert unguarded == [], f"SecretStr settings verify-setup.sh would let carry a value: {unguarded}"


@pytest.mark.parametrize("context", ["apps/api", "apps/web"])
def test_docker_context_excludes_env_files_at_any_depth(context: str) -> None:
    lines = [
        line.strip()
        for line in (ROOT / context / ".dockerignore").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    # A bare `.env*` matches only the context root; later lines win, so no `!` re-include may follow the exclusion.
    assert "**/.env*" in lines
    assert not any(line.startswith("!") for line in lines[lines.index("**/.env*") :])
