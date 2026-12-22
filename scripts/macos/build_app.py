#!/usr/bin/env python3
"""Build and sign the macOS ``Recordian.app`` bundle."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from recordian.macos.app_bundle import (  # noqa: E402
    BundleBuildError,
    SigningError,
    assemble_app_bundle,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build and sign Recordian.app for macOS")
    parser.add_argument(
        "--output",
        type=Path,
        default=REPO_ROOT / "build" / "macos" / "Recordian.app",
        help="Destination .app bundle path (default: build/macos/Recordian.app)",
    )
    parser.add_argument(
        "--venv-python",
        type=Path,
        default=REPO_ROOT / ".venv" / "bin" / "python",
        help="Path to the target virtualenv Python interpreter",
    )
    parser.add_argument(
        "--libpython",
        type=Path,
        default=None,
        help="Optional explicit path to libpython3.x.dylib (auto-detected if omitted)",
    )
    parser.add_argument(
        "--working-dir",
        type=Path,
        default=REPO_ROOT,
        help="Optional working directory recorded in Contents/Resources/runtime.json",
    )
    parser.add_argument(
        "--version",
        default=None,
        help="Optional CFBundleShortVersionString / CFBundleVersion override",
    )
    parser.add_argument(
        "--identity",
        default=None,
        help="Explicit code-signing identity name or SHA-1 (overrides RECORDIAN_SIGN_IDENTITY)",
    )
    parser.add_argument(
        "--allow-adhoc",
        action="store_true",
        help="Allow fallback to ad-hoc signing '-' (NOT recommended: TCC grants reset on rebuild)",
    )
    parser.add_argument(
        "--skip-sign",
        action="store_true",
        help="Build bundle without running codesign (for inspection or CI smoke builds)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        app_path, signing = assemble_app_bundle(
            output_app=args.output,
            repo_root=REPO_ROOT,
            venv_python=args.venv_python,
            libpython=args.libpython,
            working_dir=args.working_dir,
            version=args.version,
            sign=not args.skip_sign,
            requested_identity=args.identity,
            allow_adhoc=args.allow_adhoc,
        )
    except (SigningError, BundleBuildError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    sign_label = "unsigned (--skip-sign)"
    if signing is not None:
        sign_label = f"{signing.identity} (ad-hoc)" if signing.is_adhoc else signing.identity
    print(f"[OK] Built {app_path} | sign={sign_label}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
