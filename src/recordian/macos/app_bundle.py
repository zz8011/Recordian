"""Build, configure, and sign the standalone macOS ``Recordian.app`` bundle.

All metadata generation, signing-identity selection, and command construction are
pure Python so they are unit-tested on Linux and macOS CI without AppKit or codesign.
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from dataclasses import dataclass
from importlib import metadata as importlib_metadata
from pathlib import Path

BUNDLE_IDENTIFIER = "com.zz8011.recordian"
BUNDLE_NAME = "Recordian"
BUNDLE_DISPLAY_NAME = "Recordian"
BUNDLE_EXECUTABLE = "Recordian"
DEFAULT_INSTALL_APP_PATH = Path("/Applications/Recordian.app")
DEFAULT_APP_EXECUTABLE = DEFAULT_INSTALL_APP_PATH / "Contents" / "MacOS" / BUNDLE_EXECUTABLE
DEFAULT_MIN_MACOS = "13.0"
DEFAULT_ENTRY_MODULE = "recordian.macos.cli"
DEFAULT_ENTRY_COMMAND = "app"
DEFAULT_MIC_USAGE_DESCRIPTION = "Recordian 需要访问麦克风以进行语音听写录音。"
DEFAULT_APPLE_EVENTS_USAGE_DESCRIPTION = "Recordian 需要自动化权限以向当前应用粘贴听写文本并发送系统通知。"
SIGN_IDENTITY_ENV = "RECORDIAN_SIGN_IDENTITY"

# Priority prefixes/names when auto-selecting a stable local code-signing identity.
_IDENTITY_PRIORITY = (
    "Developer ID Application:",
    "Apple Development:",
    "Folia Local Sign",
)

_SECURITY_IDENTITY_RE = re.compile(r'^\s*\d+\)\s+([0-9A-Fa-f]{40})\s+"([^"]+)"\s*$')

# Standard Apple .iconset entries mapped to pixel dimensions.
ICONSET_SIZES: tuple[tuple[str, int], ...] = (
    ("icon_16x16.png", 16),
    ("icon_16x16@2x.png", 32),
    ("icon_32x32.png", 32),
    ("icon_32x32@2x.png", 64),
    ("icon_128x128.png", 128),
    ("icon_128x128@2x.png", 256),
    ("icon_256x256.png", 256),
    ("icon_256x256@2x.png", 512),
    ("icon_512x512.png", 512),
    ("icon_512x512@2x.png", 1024),
)

MENUBAR_ICON_SOURCES: dict[str, str] = {
    "idle": "logo-64.png",
    "recording": "logo-recording.png",
    "transcribing": "logo-warming.png",
    "permission_needed": "logo-error.png",
}

SOUND_ASSETS: tuple[str, ...] = ("wake-on.mp3", "wake-off.mp3")


class SigningError(RuntimeError):
    """Raised when no valid stable signing identity is available and ad-hoc is disallowed."""


class BundleBuildError(RuntimeError):
    """Raised when constructing the macOS app bundle fails."""


@dataclass(frozen=True, slots=True)
class SigningIdentity:
    sha1: str
    name: str


@dataclass(frozen=True, slots=True)
class SigningSelection:
    identity: str
    is_adhoc: bool
    warning: str = ""


def package_version() -> str:
    try:
        return importlib_metadata.version("recordian")
    except importlib_metadata.PackageNotFoundError:
        return "0.1.2"


def build_info_plist(
    *,
    version: str | None = None,
    bundle_identifier: str = BUNDLE_IDENTIFIER,
    bundle_name: str = BUNDLE_NAME,
    display_name: str = BUNDLE_DISPLAY_NAME,
    executable: str = BUNDLE_EXECUTABLE,
    min_system_version: str = DEFAULT_MIN_MACOS,
    mic_usage_description: str = DEFAULT_MIC_USAGE_DESCRIPTION,
    apple_events_usage_description: str = DEFAULT_APPLE_EVENTS_USAGE_DESCRIPTION,
) -> dict[str, object]:
    """Return a valid macOS ``Info.plist`` dictionary for the menu-bar app."""
    ver = (version or package_version()).strip() or "0.1.2"
    return {
        "CFBundleDevelopmentRegion": "zh_CN",
        "CFBundleDisplayName": display_name,
        "CFBundleExecutable": executable,
        "CFBundleIconFile": "AppIcon",
        "CFBundleIdentifier": bundle_identifier,
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": bundle_name,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": ver,
        "CFBundleSignature": "????",
        "CFBundleVersion": ver,
        "LSMinimumSystemVersion": min_system_version,
        "LSUIElement": True,
        "NSHighResolutionCapable": True,
        "NSMicrophoneUsageDescription": mic_usage_description,
        "NSAppleEventsUsageDescription": apple_events_usage_description,
    }


def build_runtime_config(
    *,
    libpython: str | Path,
    venv_python: str | Path,
    working_dir: str | Path = "",
    entry_module: str = DEFAULT_ENTRY_MODULE,
    entry_command: str = DEFAULT_ENTRY_COMMAND,
) -> dict[str, str]:
    """Build ``Contents/Resources/runtime.json`` payload consumed by the Mach-O launcher."""
    libpy = str(libpython).strip()
    vpy = str(venv_python).strip()
    if not libpy:
        raise BundleBuildError("libpython 路径不能为空")
    if not vpy:
        raise BundleBuildError("venv_python 路径不能为空")
    return {
        "libpython": libpy,
        "venv_python": vpy,
        "working_dir": str(working_dir).strip(),
        "entry_module": entry_module.strip() or DEFAULT_ENTRY_MODULE,
        "entry_command": entry_command.strip() or DEFAULT_ENTRY_COMMAND,
    }


def parse_security_identities(output: str) -> list[SigningIdentity]:
    """Parse ``security find-identity -v -p codesigning`` output."""
    identities: list[SigningIdentity] = []
    for line in output.splitlines():
        match = _SECURITY_IDENTITY_RE.match(line)
        if not match:
            continue
        sha1, name = match.group(1), match.group(2).strip()
        if not name or name == "-":
            continue
        identities.append(SigningIdentity(sha1=sha1.upper(), name=name))
    return identities


def discover_signing_identities() -> list[SigningIdentity]:
    """List valid code-signing identities from the local macOS keychain."""
    if sys.platform != "darwin" or not shutil.which("security"):
        return []
    proc = subprocess.run(
        ["security", "find-identity", "-v", "-p", "codesigning"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    return parse_security_identities(proc.stdout)


def _identity_rank(name: str) -> int:
    for idx, needle in enumerate(_IDENTITY_PRIORITY):
        if name.startswith(needle) or needle in name:
            return idx
    return len(_IDENTITY_PRIORITY)


def select_signing_identity(
    *,
    requested_identity: str | None = None,
    env_identity: str | None = None,
    available_identities: list[SigningIdentity] | None = None,
    allow_adhoc: bool = False,
) -> SigningSelection:
    """Choose a stable code-signing identity; fail closed instead of silently using ad-hoc.

    Priority:
    1. Explicit ``requested_identity`` (CLI ``--identity``)
    2. ``env_identity`` (``RECORDIAN_SIGN_IDENTITY``)
    3. Auto-detected keychain identity (Developer ID > Apple Development > Folia Local Sign > other)
    4. Ad-hoc ``"-"`` ONLY when ``allow_adhoc=True`` (with a prominent warning).
    """
    explicit = (requested_identity or "").strip() or (env_identity or "").strip()
    identities = list(available_identities) if available_identities is not None else discover_signing_identities()

    if explicit:
        if explicit == "-":
            if not allow_adhoc:
                raise SigningError(
                    "拒绝使用 ad-hoc 签名（会导致每次重签丢失 TCC 辅助功能/输入监控权限）。"
                    "请配置稳定签名证书，或显式传入 --allow-adhoc。"
                )
            return SigningSelection(
                identity="-",
                is_adhoc=True,
                warning="WARNING: 使用 ad-hoc 签名（-），macOS TCC 权限在更新后极易失效！",
            )
        if available_identities is not None or identities:
            for item in identities:
                if item.name == explicit or item.sha1 == explicit.upper():
                    return SigningSelection(identity=item.name, is_adhoc=False)
            raise SigningError(f"未在钥匙串中找到指定的签名证书：{explicit!r}")
        return SigningSelection(identity=explicit, is_adhoc=False)

    if identities:
        best = min(identities, key=lambda item: (_identity_rank(item.name), item.name))
        return SigningSelection(identity=best.name, is_adhoc=False)

    if allow_adhoc:
        return SigningSelection(
            identity="-",
            is_adhoc=True,
            warning="WARNING: 未检测到稳定代码签名证书，按 --allow-adhoc 要求降级为 ad-hoc 签名，TCC 权限可能频繁失效！",
        )

    raise SigningError(
        "未检测到稳定的代码签名证书（如 Developer ID Application / Apple Development / Folia Local Sign）。"
        f"请设置 {SIGN_IDENTITY_ENV} 或安装本地签名证书；仅在调试时显式传入 --allow-adhoc。"
    )


def build_entitlements_plist() -> dict[str, bool]:
    """Minimal Hardened Runtime entitlements for ``Recordian.app``.

    Enables ``dlopen()`` of ``.venv`` ``libpython`` and PyObjC extensions plus mic input,
    while deliberately omitting ``com.apple.security.cs.allow-dyld-environment-variables``
    to block ``DYLD_*`` injection into the TCC-trusted process.
    """
    return {
        "com.apple.security.cs.disable-library-validation": True,
        "com.apple.security.device.audio-input": True,
    }


def build_codesign_command(
    app_path: Path,
    *,
    identity: str,
    bundle_identifier: str = BUNDLE_IDENTIFIER,
    entitlements_path: Path | None = None,
    hardened_runtime: bool | None = None,
) -> list[str]:
    """Construct ``codesign`` args with Hardened Runtime + minimal entitlements for stable certs.

    Non-ad-hoc builds enable ``--options runtime`` with ``--entitlements`` so ``dlopen`` of
    ``.venv`` ``libpython3.12.dylib`` works while ``DYLD_*`` injection remains blocked.
    """
    use_runtime = (identity != "-") if hardened_runtime is None else hardened_runtime
    cmd = [
        "codesign",
        "--force",
        "--sign",
        identity,
        "--identifier",
        bundle_identifier,
    ]
    if use_runtime:
        cmd.extend(["--options", "runtime"])
        if entitlements_path is not None:
            cmd.extend(["--entitlements", str(entitlements_path)])
    cmd.extend(["--timestamp=none", str(app_path)])
    return cmd


def build_verify_commands(app_path: Path) -> list[list[str]]:
    return [
        ["codesign", "-dv", "--verbose=4", str(app_path)],
        ["codesign", "--verify", "--deep", "--strict", str(app_path)],
    ]


def detect_libpython(venv_python: Path | None = None) -> Path:
    """Resolve ``libpython*.dylib`` / ``.so`` path from the target Python interpreter."""
    python_bin = str(venv_python) if venv_python else sys.executable
    if Path(python_bin).resolve() == Path(sys.executable).resolve():
        libdir = sysconfig.get_config_var("LIBDIR") or ""
        ldlib = sysconfig.get_config_var("LDLIBRARY") or ""
        if libdir and ldlib:
            candidate = Path(libdir) / ldlib
            if candidate.exists():
                return candidate.resolve()
    probe = (
        "import pathlib, sysconfig; "
        "d = sysconfig.get_config_var('LIBDIR') or ''; "
        "l = sysconfig.get_config_var('LDLIBRARY') or ''; "
        "p = pathlib.Path(d) / l if d and l else None; "
        "print(p.resolve() if p and p.exists() else '')"
    )
    proc = subprocess.run([python_bin, "-c", probe], capture_output=True, text=True, check=False)
    resolved = proc.stdout.strip()
    if proc.returncode != 0 or not resolved:
        raise BundleBuildError(f"无法从 {python_bin} 定位 libpython 动态库：{proc.stderr.strip()}")
    return Path(resolved)


def detect_python_include(venv_python: Path | None = None) -> Path:
    """Resolve Python C header directory containing ``Python.h``."""
    python_bin = str(venv_python) if venv_python else sys.executable
    if Path(python_bin).resolve() == Path(sys.executable).resolve():
        inc = sysconfig.get_path("include")
        if inc and (Path(inc) / "Python.h").exists():
            return Path(inc)
    proc = subprocess.run(
        [python_bin, "-c", "import sysconfig; print(sysconfig.get_path('include') or '')"],
        capture_output=True,
        text=True,
        check=False,
    )
    inc_str = proc.stdout.strip()
    inc_path = Path(inc_str) if inc_str else None
    if proc.returncode != 0 or inc_path is None or not (inc_path / "Python.h").exists():
        raise BundleBuildError(f"无法从 {python_bin} 定位 Python.h 头文件目录：{proc.stderr.strip()}")
    return inc_path


def build_app_icon(output_icns: Path, *, source_logo: Path) -> bool:
    """Generate macOS ``AppIcon.icns`` from the official logo using ``sips`` + ``iconutil``."""
    if not source_logo.exists():
        raise BundleBuildError(f"找不到官方 Logo 资源：{source_logo}")
    sips = shutil.which("sips")
    iconutil = shutil.which("iconutil")
    if not sips or not iconutil:
        return False
    output_icns.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="recordian-iconset-") as tmp:
        iconset_dir = Path(tmp) / "AppIcon.iconset"
        iconset_dir.mkdir(parents=True, exist_ok=True)
        for filename, size in ICONSET_SIZES:
            target = iconset_dir / filename
            proc = subprocess.run(
                [sips, "-z", str(size), str(size), str(source_logo), "--out", str(target)],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                raise BundleBuildError(f"sips 生成图标失败 ({filename}): {proc.stderr.strip()}")
        proc = subprocess.run(
            [iconutil, "-c", "icns", str(iconset_dir), "-o", str(output_icns)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise BundleBuildError(f"iconutil 生成 AppIcon.icns 失败：{proc.stderr.strip()}")
    return True


def build_menubar_icons(output_dir: Path, *, assets_dir: Path) -> dict[str, Path]:
    """Export 18x18 and 36x36 (@2x) status icons from the official transparent-bubble logos."""
    output_dir.mkdir(parents=True, exist_ok=True)
    sips = shutil.which("sips")
    generated: dict[str, Path] = {}
    for state, filename in MENUBAR_ICON_SOURCES.items():
        source = assets_dir / filename
        if not source.exists():
            continue
        out_1x = output_dir / f"{state}.png"
        out_2x = output_dir / f"{state}@2x.png"
        if sips:
            for target, size in ((out_1x, 18), (out_2x, 36)):
                subprocess.run(
                    [sips, "-z", str(size), str(size), str(source), "--out", str(target)],
                    capture_output=True,
                    text=True,
                    check=True,
                )
        else:
            shutil.copy2(source, out_1x)
            shutil.copy2(source, out_2x)
        generated[state] = out_1x
    return generated


def build_sound_assets(output_dir: Path, *, assets_dir: Path) -> dict[str, Path]:
    """Copy required start/stop cue audio files into ``Contents/Resources/sounds``."""
    output_dir.mkdir(parents=True, exist_ok=True)
    copied: dict[str, Path] = {}
    for filename in SOUND_ASSETS:
        source = assets_dir / filename
        if not source.is_file():
            raise BundleBuildError(f"找不到必需提示音资源：{source}")
        target = output_dir / filename
        shutil.copy2(source, target)
        copied[filename] = target
    return copied


def build_launcher_compile_cmd(
    *,
    source_c: Path,
    output_bin: Path,
    python_include: Path,
    clang_bin: str = "clang",
) -> list[str]:
    """Return compiler invocation for ``native/macos-launcher/recordian_launcher.c``."""
    return [
        clang_bin,
        "-O2",
        "-Wall",
        "-Wextra",
        "-Werror",
        f"-I{python_include}",
        "-o",
        str(output_bin),
        str(source_c),
        "-ldl",
    ]


def compile_launcher(
    *,
    source_c: Path,
    output_bin: Path,
    python_include: Path,
) -> Path:
    clang_bin = shutil.which("clang")
    if not clang_bin:
        raise BundleBuildError("未找到 clang 编译器（请安装 Xcode Command Line Tools）")
    output_bin.parent.mkdir(parents=True, exist_ok=True)
    cmd = build_launcher_compile_cmd(
        source_c=source_c,
        output_bin=output_bin,
        python_include=python_include,
        clang_bin=clang_bin,
    )
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise BundleBuildError(f"编译原生 Mach-O 启动器失败：\n{proc.stderr.strip()}")
    os.chmod(output_bin, 0o755)
    return output_bin


def assemble_app_bundle(
    *,
    output_app: Path,
    repo_root: Path,
    venv_python: Path,
    libpython: Path | None = None,
    working_dir: Path | None = None,
    version: str | None = None,
    sign: bool = True,
    requested_identity: str | None = None,
    allow_adhoc: bool = False,
) -> tuple[Path, SigningSelection | None]:
    """Assemble and optionally sign ``Recordian.app`` cleanly."""
    # Preserve symlink path (e.g. .venv/bin/python -> base interpreter) so PEP 405
    # pyvenv.cfg discovery succeeds when recordian_launcher sets PyConfig.program_name.
    venv_python = Path(os.path.abspath(venv_python.expanduser()))
    if not venv_python.exists():
        raise BundleBuildError(f"找不到 venv Python：{venv_python}")

    resolved_libpython = (libpython.expanduser().resolve() if libpython else detect_libpython(venv_python))
    if not resolved_libpython.exists():
        raise BundleBuildError(f"找不到 libpython 动态库：{resolved_libpython}")

    launcher_src = repo_root / "native" / "macos-launcher" / "recordian_launcher.c"
    if not launcher_src.exists():
        raise BundleBuildError(f"找不到原生启动器源码：{launcher_src}")

    # Validate signing identity BEFORE building so we fail fast on missing cert.
    signing: SigningSelection | None = None
    if sign:
        signing = select_signing_identity(
            requested_identity=requested_identity,
            env_identity=os.environ.get(SIGN_IDENTITY_ENV),
            allow_adhoc=allow_adhoc,
        )

    assets_dir = repo_root / "assets"
    source_logo = assets_dir / "logo-512.png"
    if not source_logo.exists():
        source_logo = assets_dir / "logo.png"

    contents = output_app / "Contents"
    macos_dir = contents / "MacOS"
    resources_dir = contents / "Resources"
    icons_dir = resources_dir / "icons"

    if output_app.exists():
        shutil.rmtree(output_app)
    macos_dir.mkdir(parents=True, exist_ok=True)
    resources_dir.mkdir(parents=True, exist_ok=True)

    # 1. Info.plist
    info_plist = build_info_plist(version=version)
    with (contents / "Info.plist").open("wb") as handle:
        plistlib.dump(info_plist, handle)

    # 2. runtime.json (written BEFORE codesign so it is sealed into CodeResources)
    runtime_cfg = build_runtime_config(
        libpython=resolved_libpython,
        venv_python=venv_python,
        working_dir=working_dir or repo_root,
    )
    (resources_dir / "runtime.json").write_text(
        json.dumps(runtime_cfg, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # 3. Official AppIcon.icns + menu-bar state icons + start/stop sound cues
    build_app_icon(resources_dir / "AppIcon.icns", source_logo=source_logo)
    build_menubar_icons(icons_dir, assets_dir=assets_dir)
    build_sound_assets(resources_dir / "sounds", assets_dir=assets_dir)

    # 4. Native Mach-O launcher (never a #!/bin/sh wrapper)
    python_include = detect_python_include(venv_python)
    compile_launcher(
        source_c=launcher_src,
        output_bin=macos_dir / BUNDLE_EXECUTABLE,
        python_include=python_include,
    )

    # 5. Stable codesign (Hardened Runtime + minimal entitlements for non-ad-hoc) + verification
    if sign and signing is not None:
        if not shutil.which("codesign"):
            raise BundleBuildError("未找到 codesign 工具")
        if signing.warning:
            print(signing.warning, file=sys.stderr)
        with tempfile.TemporaryDirectory(prefix="recordian-entitlements-") as ent_tmp:
            ent_path: Path | None = None
            if not signing.is_adhoc:
                ent_path = Path(ent_tmp) / "entitlements.plist"
                with ent_path.open("wb") as handle:
                    plistlib.dump(build_entitlements_plist(), handle)
            cmd = build_codesign_command(
                output_app,
                identity=signing.identity,
                entitlements_path=ent_path,
                hardened_runtime=not signing.is_adhoc,
            )
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                raise BundleBuildError(f"codesign 签名失败：{proc.stderr.strip() or proc.stdout.strip()}")
        for verify_cmd in build_verify_commands(output_app):
            vproc = subprocess.run(verify_cmd, capture_output=True, text=True, check=False)
            if vproc.returncode != 0:
                raise BundleBuildError(
                    f"签名校验失败 ({' '.join(verify_cmd)}): {vproc.stderr.strip() or vproc.stdout.strip()}"
                )

    return output_app, signing
