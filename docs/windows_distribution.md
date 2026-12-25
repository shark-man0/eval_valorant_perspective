# Windows distribution

> このファイルはRelease build時に配布物へ `README-Windows.md` としてコピーされます。
> 下の「エンドユーザー向けクイックスタート」はInstaller / Portable利用者向け、その後は
> Release Engineering向けの配布contractです。

## エンドユーザー向けクイックスタート

公式対象はWindows 10 / 11 x64です。Installerは
`VALORANT-AI-Coach-Setup-<version>-x64.exe`、Portableは
`VALORANT-AI-Coach-<version>-windows-x64.zip` です。Portableは展開後
`VALORANT-AI-Coach.exe` を起動してください。どちらもend userへPythonを要求しません。

正式配布物にはFFmpeg / ffprobeを同梱しません。PATHへ用意するか、アプリの **設定** で
それぞれの実行ファイルを指定してください。初回は既定の **Mock AI + Mock HUD** で
API keyなしの動作確認を推奨します。

標準user dataは `%LOCALAPPDATA%\ValorantAICoach` に保存されます。upgrade / uninstallで
このdirectoryを自動削除しません。Uninstall後もsettings、DB、clip、analysis data等が
残るのが既定動作です。

現在Windows code signingは設定されていません。SmartScreen等が表示された場合は、入手元と
同じReleaseの `SHA256SUMS.txt` を確認してください。警告を無条件に無視することは推奨しません。

実AIではselected frameをOpenAIへ送信し得ます。raw video全体を送る実装ではありませんが、
selected frame内のplayer name、chat、minimap、overlay等は現在必ずしもmaskされません。
Mock AIはAI CoachのOpenAI送信を避けます。詳細はrepositoryの
`docs/privacy_and_data.md` を参照してください。

このアプリに含まれるほかのソフトウェア（Qt、FFmpeg、OpenCV、Pythonなど）の名前・版・
ライセンスは、同じfolderの `THIRD-PARTY-NOTICES.txt` にあります。Qt・FFmpeg・GEOSは
LGPLで配布され、`_internal` の中のDLLを、互換性のある別のbuildに置き換えられます。

---

This document defines the supported Windows distribution contract for VALORANT AI Coach.

## Supported platform

Official release artifacts target:

- Windows 10 and Windows 11
- x86_64 / x64-compatible systems
- a packaged PyInstaller runtime; end users do not install Python

The source-development workflow still uses Python 3.12.

## Distribution formats

The release build produces two user-facing formats from the same PyInstaller `onedir`
output.

### Portable package

`VALORANT-AI-Coach-<version>-windows-x64.zip`

Extract the archive and run `VALORANT-AI-Coach.exe`. The archive root is versioned,
but the executable name stays stable.

The portable archive contains only packaged runtime files plus
`README-Windows.md` and `THIRD-PARTY-NOTICES.txt`. The PyInstaller specification writes
the notices from the packages it collected, and stops when one has no licence text. It
leaves out Qt Virtual Keyboard, which is not available under the LGPL. The archive must not contain repository tests, Git metadata, validation
packs, recordings, local databases, logs, `.env` files, API credentials, or developer
outputs.

### Installer

`VALORANT-AI-Coach-Setup-<version>-x64.exe`

The installer uses Inno Setup because the application is an x64 desktop application
with a single onedir payload and does not require an MSI-specific deployment model.

The installer is intentionally per-user:

- `PrivilegesRequired=lowest`
- default install directory:
  `%LOCALAPPDATA%\Programs\VALORANT-AI-Coach`
- Start Menu shortcut is created
- desktop shortcut is optional and unchecked by default
- a stable Inno Setup `AppId` identifies upgrades
- uninstall support is enabled

Administrator rights are not required for the normal installation path.

## User data is separate from application files

Application binaries live under the install directory or the extracted portable folder.

By default, persistent application data uses:

`%LOCALAPPDATA%\ValorantAICoach`

The GUI can configure a different `data_dir` for runtime data. The settings store itself
remains at the standard per-user settings location and records that selected `data_dir`.
Neither the default runtime directory nor a user-selected runtime directory is owned by
the installer.

The current application contract stores data such as:

- `settings.json`
- `app.db`
- `clips\`
- `matches\`
- `cache\`
- `logs\`
- `temp\`

The OpenAI API key is not stored in `settings.json`. The existing Windows Credential
Manager / keyring contract remains unchanged.

Release artifacts must not contain an existing settings file, database, logs, generated
clips, analysis output, API key, or local credential material.

## Upgrade behavior

Installing a newer version with the same `AppId` updates application files in the
per-user install directory.

The installer does not own the per-user settings/runtime data directories, so an upgrade
must not remove settings, SQLite data, generated clips, saved analysis results, or the
keyring credential. The release smoke test verifies the default
`%LOCALAPPDATA%\ValorantAICoach` layout.

Database schema migration remains the responsibility of the existing storage contract.
Release Engineering must not invent a migration when the storage schema changes.

The release build performs an install/reinstall smoke test and verifies that a user-data
sentinel and `app.db` survive the second installation.

## Uninstall behavior

The Inno Setup uninstaller removes installed application files and shortcuts.

It does not declare `[UninstallDelete]` entries for
`%LOCALAPPDATA%\ValorantAICoach`. User-generated analysis data and clips therefore
remain by default.

Removing retained user data is a separate explicit user action and is not performed
silently by the installer.

## FFmpeg and ffprobe

Official release artifacts do **not** bundle `ffmpeg.exe` or `ffprobe.exe`.

The user must either:

1. install FFmpeg/ffprobe so both commands are available on `PATH`, or
2. select explicit executable paths in the application settings.

This policy avoids redistributing an arbitrary third-party binary whose effective
license depends on how that particular FFmpeg build was configured. Do not commit or
embed FFmpeg binaries into an official release without a separate provenance and
license review.

The application can launch in Mock mode without FFmpeg being invoked immediately, but
video probing and clip generation require FFmpeg/ffprobe before real video work can
complete.

## Packaged resources

`VALORANT-AI-Coach.spec` remains a PyInstaller `onedir` build.

The release bundle includes only runtime resources required by the packaged application:

- canonical top-level config JSON used at runtime
- canonical JSON schemas
- runtime Visual v2 config/schema JSON
- production Map/Zone v3 config/schema JSON and the production minimap reference
- the default Mock HUD runtime input, remapped to
  `runtime/mock_cases/TC-029/input.json`

Repository test trees and Map/Zone fixtures are not packaged.

PyInstaller's standard hooks provide the Python runtime, PySide6/Qt runtime and plugins,
OpenCV runtime, SQLite standard-library support, and imported Python dependencies.
The explicit hidden imports retain the Windows keyring backend.

## Version and artifact naming

The single source of truth for the application version is:

`pyproject.toml -> [project].version`

Release scripts derive all artifact names from that value. Do not manually copy the
version into the installer script.

The bundle also ships `pyproject.toml`. At runtime the application combines that version
with a SHA-256 of its bundled Python sources (`_internal\valorant_ai_coach`) and stores
the result in the resume fingerprint, so an updated application never continues an
analysis that another build started. Practical Mode reads the same sources to identify its
recognition code. The packaged smoke test fails if any of these are missing.

Expected names for version `0.1.1` are:

- `VALORANT-AI-Coach-0.1.1-windows-x64.zip`
- `VALORANT-AI-Coach-Setup-0.1.1-x64.exe`

A release tag must be exactly `v<project-version>`, for example `v0.1.1`.

## Building a release

On Windows, install Inno Setup 6.3+ or 7.x and run:

```powershell
.\scripts\release\build_release.ps1
```

The script creates/reuses `.venv`, installs the pinned Windows dependency set, runs
release-engineering tests, builds PyInstaller, performs packaged smoke tests, builds and
tests the installer, and writes final artifacts under `release\`.

A GitHub-hosted build can be started with the dedicated
`Windows release build` workflow. That workflow is separate from basic CI and only
runs on manual dispatch or a `v*` tag.

## Smoke-test coverage

The release build verifies:

- PyInstaller executable startup with `--smoke-test`
- Qt GUI construction in offscreen mode
- canonical config and schema loading through the real composition root
- production Map/Zone resource loading
- writable per-user data directory
- SQLite initialization
- log directory initialization
- portable ZIP extraction and launch
- silent installer installation
- reinstall/upgrade preservation of user data
- silent uninstallation while retaining user data

OpenAI network calls and raw-video analysis are intentionally excluded from release
smoke tests.

## Checksums

`SHA256SUMS.txt` contains SHA-256 digests for the portable ZIP and installer.

PowerShell verification example:

```powershell
Get-FileHash .\VALORANT-AI-Coach-0.1.1-windows-x64.zip -Algorithm SHA256
Get-FileHash .\VALORANT-AI-Coach-Setup-0.1.1-x64.exe -Algorithm SHA256
```

Compare the values with `SHA256SUMS.txt` from the same release.

## Build traceability

Each release build also writes:

- `BUILD-INFO.json`
- `DEPENDENCIES.txt`
- `RELEASE_NOTES_TEMPLATE.md`

`BUILD-INFO.json` records the application version, commit, Python version, platform,
architecture, Windows constraints digest, resolved dependency-set digest, and the build
command.

This is traceability, not a claim of bit-for-bit reproducibility.

## Known limitations

- FFmpeg/ffprobe are external dependencies and are not bundled.
- Windows code signing is not configured by this repository.
- SmartScreen reputation therefore depends on future signing/publisher setup.
- The packaged Mock runtime includes only the default `TC-029` demonstration case;
  the repository's test dataset is not distributed.
- Windows ARM is not an official target. x64 emulation may work where Windows supports
  it, but ARM-native packaging is outside this release contract.
