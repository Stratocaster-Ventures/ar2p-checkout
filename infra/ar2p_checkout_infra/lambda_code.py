"""Lambda code asset for `app/`: our package plus its locked deps, built for Python 3.12 on arm64 by uv.

Bundles locally (no Docker): `uv export` the lockfile, then `uv pip install --target` with the Lambda
platform's wheels. Unit tests skip bundling via the `aws:cdk:bundling-stacks` context.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import aws_cdk as cdk
import jsii
from aws_cdk import aws_lambda as lambda_

REPO_ROOT = Path(__file__).resolve().parents[2]
APP_DIR = REPO_ROOT / "app"
AR2P_DIR = REPO_ROOT / "vendor" / "ar2p"  # gitignored link to an `ar2p` checkout (ADR 007, Q-AR2P-DEP)


@jsii.implements(cdk.ILocalBundling)
class _UvBundling:
    def try_bundle(self, output_dir: str, *_: Any, **__: Any) -> bool:
        uv = shutil.which("uv")
        if uv is None:
            raise RuntimeError("Lambda bundling needs `uv` on PATH (https://docs.astral.sh/uv/)")
        with tempfile.TemporaryDirectory() as tmp:
            reqs = Path(tmp) / "requirements.txt"
            subprocess.run(  # noqa: S603 - fixed argv, no shell
                [uv, "export", "--frozen", "--no-dev", "--no-hashes", "--no-emit-workspace",
                 "--package", "ar2p-checkout", "-o", str(reqs)],
                cwd=REPO_ROOT, check=True, capture_output=True,
            )  # fmt: skip
            subprocess.run(  # noqa: S603
                [uv, "pip", "install", "--quiet", "-r", str(reqs), "--target", output_dir,
                 "--python-platform", "aarch64-manylinux2014", "--python-version", "3.12",
                 "--only-binary", ":all:"],
                cwd=REPO_ROOT, check=True,
            )  # fmt: skip
        if (AR2P_DIR / "pyproject.toml").exists():
            # Its runtime deps (httpx, pydantic, standardwebhooks) are already in the locked export above.
            subprocess.run(  # noqa: S603
                [uv, "pip", "install", "--quiet", "--no-deps", "--target", output_dir,
                 "--python-platform", "aarch64-manylinux2014", "--python-version", "3.12", str(AR2P_DIR)],
                cwd=REPO_ROOT, check=True,
            )  # fmt: skip
        elif not os.environ.get("AR2P_BUNDLE_OPTIONAL"):
            # A bundle without `ar2p` would deploy Lambdas that crash on import. CI (synth only, never
            # deploys) sets AR2P_BUNDLE_OPTIONAL=1 until Q-AR2P-DEP is answered.
            raise RuntimeError("vendor/ar2p is missing: run `make ar2p-link AR2P=/path/to/ar2p`")
        shutil.copytree(
            APP_DIR / "ar2p_checkout",
            Path(output_dir) / "ar2p_checkout",
            ignore=shutil.ignore_patterns("__pycache__"),
            dirs_exist_ok=True,
        )
        return True


def app_code() -> lambda_.Code:
    return lambda_.Code.from_asset(
        str(APP_DIR),
        asset_hash_type=cdk.AssetHashType.OUTPUT,
        bundling=cdk.BundlingOptions(
            # shortcut: no Docker fallback; local uv bundling is the only path. Add a command if CI lacks uv.
            image=lambda_.Runtime.PYTHON_3_12.bundling_image,
            local=_UvBundling(),
        ),
    )
