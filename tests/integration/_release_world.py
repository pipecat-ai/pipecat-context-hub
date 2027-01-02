"""Pipecat, its docs and two more repos as small local Git repos, to release versions in.

Git itself sends the hub's GitHub addresses to them (``insteadOf``), so the real clone, tag and
commit code runs. The embedding model is made up: it only has to give equal texts equal vectors.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from pipecat_context_hub import cli
from pipecat_context_hub.builds import sources
from pipecat_context_hub.services.embedding import EmbeddingService

PIPECAT = "pipecat-ai/pipecat"
DOCS = "pipecat-ai/docs"
EXAMPLES = "pipecat-ai/pipecat-examples"
#: Its first commit is from after every release that a test makes.
LATER = "pipecat-ai/later"

HOSTED = f"""
[docs]
repo = "{DOCS}"
path = "llms-full.txt"
branch = "production"
head_branch = "next/pipecat"
reliable_since = 2026-12-23
[repos]
"{PIPECAT}" = {{}}
"{EXAMPLES}" = {{}}
"{LATER}" = {{ may_be_empty = true }}
[[searches]]
tool = "docs"
query = "guide"
finds = "/guide"
[[searches]]
tool = "api"
query = "Pipeline"
finds = "Pipeline"
[[searches]]
tool = "examples"
query = "bot"
finds = "bot.py"
"""


class ReleaseWorld:
    def __init__(self, root: Path, database: str, patch: pytest.MonkeyPatch) -> None:
        self.root = root
        #: The time of the next commit or tag, which then moves on by an hour.
        self.clock = datetime(2027, 1, 1, tzinfo=UTC)
        self.github = root / "github"
        gitconfig = {
            f"url.file://{self.github}/.insteadOf": "https://github.com/",
            "protocol.file.allow": "always",
        }
        patch.setenv("GIT_CONFIG_COUNT", str(len(gitconfig)))
        for number, (key, value) in enumerate(gitconfig.items()):
            patch.setenv(f"GIT_CONFIG_KEY_{number}", key)
            patch.setenv(f"GIT_CONFIG_VALUE_{number}", value)
        patch.setenv("PIPECAT_HUB_DATA_DIR", str(root / "data"))
        patch.setenv("PIPECAT_HUB_DATABASE_URL", database)
        patch.setenv("PIPECAT_HUB_MIN_FREE_GB", "0")
        # What someone's machine could add. None of it may get into a build.
        patch.setenv("PIPECAT_HUB_EXTRA_REPOS", "someone/private")
        patch.setenv("PIPECAT_HUB_RERANKER_ENABLED", "false")
        patch.chdir(root)
        hosted = sources.parse_hosted_sources(HOSTED)
        patch.setattr(sources, "load_hosted_sources", lambda: hosted)
        patch.setattr(EmbeddingService, "ensure_model", lambda self: None)
        patch.setattr(EmbeddingService, "embed_texts", lambda self, texts: [*map(_vector, texts)])

        for slug in (PIPECAT, DOCS, EXAMPLES):
            self._create(slug)
        self.write_everywhere("first")
        now, self.clock = self.clock, self.clock + timedelta(days=90)
        self._create(LATER)
        self.write(LATER, "third")
        self.clock = now

    def _create(self, slug: str) -> None:
        path = self.github / f"{slug}.git"
        path.mkdir(parents=True)
        self.git(slug, "init", "-q", "-b", "main")
        self.git(slug, "config", "uploadpack.allowReachableSHA1InWant", "true")

    def git(self, slug: str, *args: str) -> str:
        time = self.clock.isoformat()
        who = {"NAME": "a", "EMAIL": "a@example.com", "DATE": time}
        env = {f"GIT_{role}_{k}": v for role in ("AUTHOR", "COMMITTER") for k, v in who.items()}
        done = subprocess.run(
            ["git", *args],
            cwd=self.github / f"{slug}.git",
            env={**os.environ, **env},
            check=True,
            capture_output=True,
            text=True,
        )
        return done.stdout.strip()

    def write(self, slug: str, word: str, branch: str = "main") -> str:
        """Commit the files of *slug*, which all contain *word*. Gives the commit."""
        if slug == DOCS:
            files = {
                "llms-full.txt": f"# Guide\nSource: https://docs.pipecat.ai/guide\n\nThe {word} guide.\n"
            }
        elif slug == PIPECAT:
            registry = {
                "deprecations": [
                    {
                        "subject": f"Old{word}",
                        "module": "pipecat.old",
                        "kind": "class",
                        "deprecated_in": "1.0.0",
                        "message": "x",
                    }
                ]
            }
            files = {
                "src/pipecat/__init__.py": "",
                "src/pipecat/pipeline.py": f'class Pipeline:\n    """Runs the {word} bot."""\n\n'
                f'    def run(self):\n        """Runs {word}."""\n        return "{word}"\n',
                "scripts/deprecations/deprecations.json": json.dumps(registry),
            }
        else:
            files = {
                "voice/README.md": f"# Voice bot {word}\n",
                "voice/bot.py": f'"""A {word} voice bot."""\n\n\ndef main():\n    print("{word}")\n',
            }
        self.git(slug, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
        for name, text in files.items():
            path = self.github / f"{slug}.git" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git(slug, "add", "-A")
        self.git(slug, "commit", "-q", "--allow-empty", "-m", word)
        self.clock += timedelta(hours=1)
        return self.git(slug, "rev-parse", "HEAD")

    def write_everywhere(self, word: str) -> None:
        for slug in (PIPECAT, EXAMPLES):
            self.write(slug, word)
        for branch in ("production", "next/pipecat"):
            self.write(DOCS, word, branch)

    def release(self, version: str) -> None:
        self.git(PIPECAT, "tag", "-a", f"v{version}", "-m", version)
        self.clock += timedelta(hours=1)

    def run(self, *args: str) -> Result:
        return CliRunner().invoke(cli.main, args, catch_exceptions=False)

    def create(self, version: str, *args: str) -> Result:
        return self.run("builds", "create", "--version", version, *args)


def _vector(text: str) -> list[float]:
    digest = hashlib.sha256(text.encode()).digest()
    return [(digest[i % 32] - 127.5) / 128 for i in range(384)]
