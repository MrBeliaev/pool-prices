"""Stage 7.5-7.6: the developer entry points stay wired to the new pieces."""

import re
from pathlib import Path

import pytest

from pool_prices.assistant.settings import AssistantSettings
from pool_prices.config import Settings

ROOT = Path(__file__).parent.parent


def make_target(name: str) -> str:
    makefile = (ROOT / "Makefile").read_text()
    match = re.search(rf"^{name}:.*\n((?:\t.*\n?)+)", makefile, re.MULTILINE)
    assert match, f"no `{name}` target in Makefile"
    return match.group(1)


def test_make_check_runs_lint_format_types_and_tests() -> None:
    recipe = make_target("check")

    for command in ("ruff check", "ruff format --check", "mypy src", "pytest"):
        assert command in recipe, command


def test_make_migrate_uses_the_package_module() -> None:
    assert "python -m pool_prices.migrate" in make_target("migrate")


def test_docker_image_ships_sql_for_migrations() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()

    assert re.search(r"^COPY sql \./sql", dockerfile, re.MULTILINE)
    assert "--no-editable" in dockerfile


DOCUMENTS = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]


def prose(document: Path) -> str:
    """The text without code blocks: a `#` or a link there is only an example."""
    return re.sub(r"^```.*?^```", "", document.read_text(), flags=re.MULTILINE | re.DOTALL)


def anchors(document: Path) -> set[str]:
    """Anchors that GitHub makes from the headings."""
    found: set[str] = set()
    for heading in re.findall(r"^#+ (.+)$", prose(document), re.MULTILINE):
        text = re.sub(r"\[([^]]*)\]\([^)]*\)", r"\1", heading).strip().lower()
        slug = re.sub(r"[^\w\- ]", "", text).replace(" ", "-")
        number = 0
        while (unique := f"{slug}-{number}" if number else slug) in found:
            number += 1
        found.add(unique)
    return found


def test_docs_describe_configuration_and_operations() -> None:
    docs = "\n".join(document.read_text() for document in DOCUMENTS)

    for topic in (
        "DATABASE_URL",
        "CHAINS",
        "chain_id",
        "pool_prices.migrate",
        "/v1/quote",
        "/v1/route",
        "/v1/chains",
        "/ready",
        "/metrics",
        "is_intermediate",
        "TOKEN_LISTS",
        "pool_prices.token_lists sync",
        "find_tokens",
        "amount_in_decimals",
        "warnings",
    ):
        assert topic in docs, topic


@pytest.mark.parametrize("document", DOCUMENTS, ids=lambda path: path.name)
def test_links_between_documents_work(document: Path) -> None:
    links = re.findall(r"\]\(([^)\s]+)\)", prose(document))
    local = [link for link in links if not re.match(r"[a-z]+:", link)]

    for link in local:
        name, _, anchor = link.partition("#")
        target = (document.parent / name).resolve() if name else document
        assert target.exists(), link
        if anchor:
            assert anchor in anchors(target), link


def test_readme_links_every_document() -> None:
    readme = (ROOT / "README.md").read_text()

    for document in DOCUMENTS[1:]:
        assert f"](docs/{document.name})" in readme, document.name


def test_env_example_lists_every_setting() -> None:
    names = set(re.findall(r"^(?:# )?([A-Z_]+)=", (ROOT / ".env.example").read_text(), re.M))
    service = {field.upper() for field in Settings.model_fields}
    assistant = {
        str(field.validation_alias or f"ASSISTANT_{name}").upper()
        for name, field in AssistantSettings.model_fields.items()
    }

    assert names == service | assistant | {"TEST_DATABASE_URL", "EVAL_DATABASE_URL"}


def test_env_example_uses_chains_and_no_legacy_rpc_url() -> None:
    example = (ROOT / ".env.example").read_text()

    assert re.search(r"^CHAINS=\[", example, re.MULTILINE)
    assert not re.search(r"^RPC_URL=", example, re.MULTILINE)
    assert not re.search(r"^CHAINS='", example, re.MULTILINE), "docker --env-file keeps quotes"


def test_docker_build_copies_files_the_package_metadata_needs() -> None:
    """uv_build fails inside the image when a license file from pyproject is missing."""
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    dockerfile = (ROOT / "Dockerfile").read_text()
    ignored = (ROOT / ".dockerignore").read_text().split()

    for name in [project["readme"], *project.get("license-files", [])]:
        assert re.search(rf"^COPY [^\n]*\b{re.escape(name)}\b", dockerfile, re.MULTILINE), name
        assert name not in ignored or f"!{name}" in ignored, name


def test_docker_base_images_are_pinned_by_digest() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    images = re.findall(r"^FROM (\S+)|COPY --from=(\S+)", dockerfile, re.MULTILINE)

    refs = [ref for pair in images for ref in pair if ref and ref != "build"]
    assert refs
    assert all("@sha256:" in ref for ref in refs), refs


def test_license_is_declared_and_present() -> None:
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]

    assert project["license"] == "MIT"
    assert (ROOT / "LICENSE").read_text().startswith("MIT License")
