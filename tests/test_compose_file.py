"""compose.yaml is the install: its port line, its settings list and its
documented defaults must agree with the image and the code."""

import os
import re

import pytest

from marinewx.config import BY_NAME, SETTINGS, validate

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(name):
    path = os.path.join(ROOT, name)
    if not os.path.exists(path):
        pytest.skip(f"{name} not in this checkout")
    with open(path, encoding="utf-8") as f:
        return f.read()


def section(text, start, end):
    i = text.index(start)
    return text[i:text.index(end, i)]


def test_one_plain_port_line_to_the_apps_port():
    compose, docker = read("compose.yaml"), read("Dockerfile")
    ports = section(compose, "    ports:\n", "    volumes:\n")
    active = [ln.strip() for ln in ports.splitlines()[1:] if not ln.strip().startswith("#")]
    # one literal mapping, no ${VAR} indirection that can silently fall back
    assert active == ['- "8090:8080"']
    assert re.search(r"^\s+WEB_PORT=8080\b", docker, re.M) and re.search(r"^EXPOSE 8080$", docker, re.M)
    assert "'WEB_PORT', '8080'" in docker  # the healthcheck's default


def test_inner_port_is_not_offered_as_a_setting():
    """Changing the in-container port breaks the mapping and the healthcheck."""
    for name in ("compose.yaml", ".env.example"):
        text = read(name)
        assert "WEB_PORT" not in text and "HOST_PORT" not in text, name


def test_every_setting_is_listed():
    listed = read("compose.yaml") + read(".env.example")
    missing = [s.name for s in SETTINGS if not re.search(rf"\b{s.name}\b", listed)]
    assert not missing


def test_documented_defaults_match_the_code():
    env = section(read("compose.yaml"), "    environment:\n", "    logging:\n")
    seen = 0
    for m in re.finditer(r'^\s*#\s*([A-Z][A-Z0-9_]+):\s*("[^"]*"|[^\s#]+)', env, re.M):
        name, val = m.group(1), m.group(2).strip('"')
        if name == "HA_TOKEN_FILE":  # env-only, for Docker secrets
            continue
        s = BY_NAME[name]
        if s.secret:  # never given a value in compose
            continue
        assert validate(name, val) == s.default, name
        seen += 1
    assert seen >= 45


def test_env_example_holds_only_known_settings():
    keys = re.findall(r"^([A-Z][A-Z0-9_]*)=", read(".env.example"), re.M)
    assert keys and all(k in BY_NAME for k in keys)
    assert all(re.search(rf"^{k}=$", read(".env.example"), re.M) for k in keys)  # no values shipped
