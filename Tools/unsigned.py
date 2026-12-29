"""Build a local AyuGram patch for an iOS device without Apple signing, or check its IPA."""
import argparse
from contextlib import contextmanager
import hashlib
import os
import plistlib
import shutil
import struct
import sys
import zipfile
from pathlib import Path

import ios
from ios import Failure


APP = "Payload/Telegram.app/"
CPU_TYPE_ARM64 = 0x0100000C
LC_BUILD_VERSION = 0x32
LC_CODE_SIGNATURE = 0x1D
PLATFORM_IOS = 2

RULES_HASH = "b6776b1c10a2c965f01259dd95ebe1b045afc5e22b3446b8ae81d44f11c3a7da"


def unsigned_rules(data):
    """Only the pinned iOS app bundler tries to embed a profile even with signing disabled."""
    require(hashlib.sha256(data).hexdigest() == RULES_HASH, "Неожиданная версия ios_rules.bzl.")
    start = data.index(b"def _ios_application_impl(")
    end = data.index(b"    processor_result = processor.process(", start)
    marker = b"    if platform_prerequisites.platform.is_device:\n        processor_partials.append(\n            partials.provisioning_profile_partial("
    section = data[start:end]
    require(section.count(marker) == 1, "Не удалось определить этап упаковки профиля.")
    # A deferred-signing artifact has no provisioning profile to embed. Normal signed
    # applications and extensions still use the unmodified rules and validation.
    condition = (b'    if platform_prerequisites.platform.is_device and not (\n'
                 b'        "disable_legacy_signing" in features and not provisioning_profile and\n'
                 b'        label.package == "Telegram" and label.name == "Telegram"\n'
                 b'    ):')
    return data[:start] + section.replace(marker, condition + marker[marker.index(b"\n"):]) + data[end:]


@contextmanager
def standalone_bundler(root):
    path = root / "build-system/bazel-rules/rules_apple/apple/internal/ios_rules.bzl"
    original = path.read_bytes()
    adjusted = unsigned_rules(original)
    path.write_bytes(adjusted)
    try:
        yield
    finally:
        if path.read_bytes() == adjusted:
            path.write_bytes(original)
        else:
            raise Failure("Правила упаковки изменились во время сборки. Сохранены внешние изменения.")


def require(condition, message):
    if not condition:
        raise Failure(message)


def verify_macho(stream, kind):
    """Target is deliberately single-architecture. Fail closed on fat/legacy files."""
    header = stream.read(32)
    require(len(header) == 32, "Неполный заголовок Mach-O.")
    magic, cpu, _, filetype, count, size, _, _ = struct.unpack("<8I", header)
    require(magic == 0xFEEDFACF and cpu == CPU_TYPE_ARM64 and filetype == kind,
            "Ожидается одноархитектурный Mach-O arm64 нужного типа.")
    require(0 < count <= size // 8 and size <= 4 * 1024 * 1024, "Некорректный размер команд Mach-O.")
    data = stream.read(size)
    require(len(data) == size, "Неполные команды Mach-O.")
    platforms = []
    offset = 0
    for _ in range(count):
        require(offset + 8 <= size, "Неполная команда Mach-O.")
        command, length = struct.unpack_from("<II", data, offset)
        require(length >= 8 and length % 8 == 0 and offset + length <= size, "Повреждённая команда Mach-O.")
        require(command != LC_CODE_SIGNATURE, "В Mach-O обнаружена команда подписи. Архив не экспортирован.")
        if command == LC_BUILD_VERSION:
            require(length >= 24, "Недостаточно данных LC_BUILD_VERSION.")
            platforms.append(struct.unpack_from("<I", data, offset + 8)[0])
        offset += length
    require(offset == size and platforms == [PLATFORM_IOS],
            "Нет единственной LC_BUILD_VERSION для iOS device (2). Симулятор (7) не подходит.")


def verify_ipa(path):
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        require(len(names) == len(set(names)), "В ZIP повторяются пути.")
        binaries = []
        for name in names:
            parts = name.split("/")
            require(not (name.startswith("/") or "\\" in name or ".." in parts), "Недопустимый путь ZIP.")
            require("_CodeSignature" not in parts and not name.endswith(".mobileprovision"),
                    "Обнаружена подпись пакета или профиль.")
            if name.startswith("Payload/") and name != "Payload/":
                require(name.startswith(APP) and not {"PlugIns", "Watch", "AppClips"}.intersection(parts)
                        and not any(p.endswith((".appex", ".app")) for p in parts[2:]),
                        "Ожидалось одно приложение без расширений и Watch.")
                if (name.endswith(".dylib") or
                        (len(parts) > 3 and parts[-2] == parts[-1] + ".framework")):
                    binaries.append((name, 6))  # MH_DYLIB
        info = archive.getinfo(APP + "Info.plist")
        require(info.file_size < 2**20, "Слишком большой Info.plist.")
        metadata = plistlib.loads(archive.read(info))
        require(isinstance(metadata, dict), "Неверный Info.plist.")
        exe = metadata.get("CFBundleExecutable")
        require(isinstance(exe, str) and exe and "/" not in exe and "\\" not in exe, "Нет CFBundleExecutable.")
        require(metadata.get("CFBundleIdentifier") and metadata.get("CFBundlePackageType") == "APPL",
                "Отсутствует идентификатор приложения или тип APPL.")
        require(metadata.get("DTPlatformName", "iphoneos") == "iphoneos" and
                metadata.get("CFBundleSupportedPlatforms", ["iPhoneOS"]) == ["iPhoneOS"],
                "Info.plist противоречит сборке для iPhone.")
        binaries.insert(0, (APP + exe, 2))  # MH_EXECUTE
        for name, kind in binaries:
            with archive.open(name) as binary:
                verify_macho(binary, kind)
        require(archive.testzip() is None, "Ошибка CRC в IPA.")
    return len(binaries)


def check_patch(root, patch):
    require(ios.git(root, "rev-parse", "HEAD").strip() == ios.BASE.encode(),
            "Для сборки нужна отдельная копия базового коммита с уже применённым патчем.")
    paths = ios.git(root, "apply", "--numstat", "-z", "-", data=patch).split(b"\0")
    expected = {os.fsdecode(row.split(b"\t", 2)[2]) for row in paths if row.count(b"\t") >= 2}
    tracked, others = ios.changed(root, ios.BASE)
    require(expected == set(tracked + others) and "submodules/AyuGram/BUILD" in expected and
            any(path.startswith("submodules/AyuGram/Sources/") for path in expected),
            "Дерево не соответствует списку файлов патча AyuGram.")
    ios.git(root, "apply", "--check", "--reverse", "--whitespace=nowarn", "-", data=patch)
    # Reverse application checks only the patch hunks. Reconstruct the full
    # expected bytes off-tree so unrelated edits in those same files fail too.
    with ios.patch_base(root, ios.BASE, sorted(expected)) as folder:
        ios.git(folder, "-c", "core.autocrlf=false", "apply", "--whitespace=error", "-", data=patch)
        for name in sorted(expected):
            reference, actual = folder / name, root / name
            require(not reference.is_symlink() and reference.exists() == actual.exists(),
                    "Не совпадает состояние файла патча: " + name)
            if reference.exists():
                require(reference.is_file() and actual.is_file()
                        and reference.read_bytes() == actual.read_bytes()
                        and (reference.stat().st_mode & 0o100) == (actual.stat().st_mode & 0o100),
                        "Файл отличается от результата применения патча: " + name)
    print("SHA-256 патча", hashlib.sha256(patch).hexdigest())


def build(args):
    root = args.repo.expanduser().resolve()
    version = ios.preflight(root)
    check_patch(root, ios.external(root, args.patch).read_bytes())
    ios.run(root, ["xcrun", "--sdk", "iphoneos", "--show-sdk-path"], "SDK iPhoneOS")
    output = args.output.expanduser().resolve()
    require(root not in output.parents and output.suffix == ".ipa" and output.parent.is_dir()
            and not output.exists(), "Укажите новый .ipa за пределами рабочей копии.")
    source = root / "bazel-bin/Telegram/Telegram.ipa"
    require(not source.exists(), "Обнаружена прежняя IPA. Используйте свежую изолированную копию.")
    args.action = "unsigned"
    with standalone_bundler(root):
        ios.native(root, args, version)
    count = verify_ipa(source)
    with source.open("rb") as src, output.open("xb") as dst:
        shutil.copyfileobj(src, dst)
    print("Проверено двоичных файлов", count)
    print(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    creator = commands.add_parser("build")
    for name in ("repo", "patch", "config", "output"):
        creator.add_argument("--" + name, type=Path, required=True)
    creator.add_argument("--number", type=int, default=1)
    commands.add_parser("verify").add_argument("file", type=Path)
    args = parser.parse_args()
    if args.action == "verify":
        print("Проверено двоичных файлов", verify_ipa(args.file))
    else:
        build(args)
    print("OK: iOS device arm64, признаки подписи не обнаружены.")


if __name__ == "__main__":
    try:
        main()
    except (Failure, OSError, ValueError, KeyError, zipfile.BadZipFile, plistlib.InvalidFileException) as exc:
        sys.exit(str(exc) if isinstance(exc, Failure) else type(exc).__name__ + ": проверьте файлы и архив.")
