"""AyuGram-iOS local preflight, source patch and macOS builds. See ../BUILD.md."""
import argparse
from contextlib import contextmanager
import hashlib
import io
import json
import os
import platform
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path


BASE = "4334a025cfdfcbf10ed5d98d5f07914797e7c19f"
DEFAULT_TREE = Path(__file__).resolve().parents[2] / "AyuGram-iOS"
MAKE = "build-system/Make/Make.py"
PYTHON = [sys.executable, "-B"]
DIFF = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--ignore-submodules=all"]
SIM_FLAGS = ["--//Telegram:disableProvisioningProfiles", "--//Telegram:disableExtensions"]
UNSIGNED_FLAGS = [*SIM_FLAGS, "--features=disable_legacy_signing", "--jobs=2",
                  "--worker_max_instances=SwiftCompile=1", "--local_resources=cpu=2",
                  "--local_resources=memory=4608", "--show_progress_rate_limit=20"]

# Only for the unsigned personal-device build. Retain diagnostics in the log
# and keep compiler errors fatal. Normal Xcode and unit-test settings are unchanged.
DEVICE_UI_TARGETS = (
    "SettingsUI:SettingsUI",
    "DebugSettingsUI:DebugSettingsUI",
    "TelegramUI:TelegramUI",
    "TelegramUI/Components/PeerInfo/PeerInfoScreen:PeerInfoScreen",
    "TelegramUI/Components/PeerInfo/ProfileScreen:ProfileScreen",
)
UNSIGNED_FLAGS.extend(
    "--@build_bazel_rules_swift//swift:per_module_swiftcopt=@@//submodules/" + target + "=-no-warnings-as-errors"
    for target in DEVICE_UI_TARGETS
)


class Failure(Exception):
    pass


def run(root, command, label, *, capture=False, expected=(0,), data=None):
    # No raw compiler output: even a failed Bazel command can contain API defines.
    result = subprocess.run(command, cwd=root, input=data, stderr=subprocess.DEVNULL,
                            stdout=subprocess.PIPE if capture else subprocess.DEVNULL)
    if result.returncode not in expected:
        raise Failure(f"{label} (код {result.returncode})")
    return result.stdout


def git(root, *args, **kwargs):
    return run(root, ["git", "--no-optional-locks", "--literal-pathspecs", *args],
               "git " + args[0], capture=True, **kwargs)


def path_batches(names, budget=22000):
    """Keep literal Git pathspecs below the Windows CreateProcess limit.

    Use the same boundaries on every host. Count UTF-16 code units including
    argument quoting and leave room for the executable, base and Git flags.
    """
    batch = []
    used = 0
    for name in names:
        units = len(subprocess.list2cmdline([name]).encode("utf-16-le", "surrogatepass")) // 2 + 1
        if units > budget:
            raise Failure("Слишком длинный путь в патче.")
        if used + units > budget:
            yield batch
            batch = []
            used = 0
        batch.append(name)
        used += units
    if batch:
        yield batch


def permitted(name):
    path = Path(name)
    if re.fullmatch(r"Telegram/Telegram-iOS/(Ayu(?:Light|Dark|Mint|Lavender))\.alticon/\1(?:Ipad|LargeIpad|Notification)?(?:@2x|@3x)?\.png", name):
        return True
    if name in {"README.md", "LICENSE", "docs/state-sync.md"}:
        return True
    if name.startswith(("Telegram/Telegram-iOS/AppIcons.xcassets/", "Telegram/Telegram-iOS/Telegram.icon/",
                        "Telegram/Telegram-iOS/BlueIcon.alticon/")):
        return path.name in ("Contents.json", "icon.json") or path.suffix in (".svg", ".png")
    if name.startswith("submodules/AyuGram/") and path.suffix in (".md", ".txt", ".bzl"):
        return True
    return (name.startswith(("submodules/", "Telegram/", "Tests/"))
            and (path.name in ("BUILD", "BUILD.bazel")
                 or path.suffix in (".swift", ".h", ".m", ".mm", ".strings", ".stringsdict")))


def changed(root, base):
    git(root, "merge-base", "--is-ancestor", base, "HEAD")
    if git(root, "ls-files", "--unmerged", "-z"):
        raise Failure("Сначала разрешите конфликты в исходниках.")
    tracked = git(root, *DIFF, "--name-only", "-z", base, "--")
    others = git(root, "ls-files", "--others", "--exclude-standard", "-z")
    paths = [sorted(os.fsdecode(p) for p in group.split(b"\0") if p)
             for group in (tracked, others)]
    for name in paths[0] + paths[1]:
        path = root / name
        if (not permitted(name) or path.is_symlink() or path.resolve() != path or
                (path.exists() and not path.is_file())):
            raise Failure("Вне списка исходников порта: " + name)
    return paths


def source_patch(root, base=BASE):
    tracked, others = changed(root, base)
    if not tracked and not others:
        raise Failure("Нет изменений относительно базового коммита.")
    opts = ["--binary", "--full-index", "--no-color", "--src-prefix=a/", "--dst-prefix=b/"]
    pieces = []
    for batch in path_batches(tracked):
        git(root, *DIFF, "--check", base, "--", *batch)
        pieces.append(git(root, *DIFF, *opts, base, "--", *batch))
    for name in others:
        pieces.append(git(root, "diff", "--no-index", "--no-ext-diff", "--no-textconv",
                          *opts, "--", "/dev/null", name, expected=(1,)))
    patch = b"".join(pieces)
    if re.search(rb"^(?:(?:new file|deleted file|new|old) mode 160000|index \w+\.\.\w+ 160000)$",
                 patch, re.MULTILINE):
        raise Failure("В патче обнаружен gitlink.")
    git(root, "apply", "--check", "--reverse", "--whitespace=nowarn", "-", data=patch)
    verify_forward(root, base, tracked + others, patch)
    return patch, tracked + others


def verify_forward(root, base, names, patch):
    with patch_base(root, base, names) as folder:
        git(folder, "apply", "--check", "--whitespace=error", "-", data=patch)


@contextmanager
def patch_base(root, base, names):
    # Recreate only affected base files using the exact Git bytes, without a
    # checkout, index writes, credential files or Windows line-ending conversion.
    originals = b"".join(git(root, "ls-tree", "-r", "--name-only", "-z", base, "--", *batch)
                         for batch in path_batches(names))
    existing = [os.fsdecode(name) for name in originals.split(b"\0") if name]
    with tempfile.TemporaryDirectory(prefix="ayu-check-") as folder:
        for batch in path_batches(existing):
            archive = git(root, "archive", "--format=tar", base, "--", *batch)
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
                for name in batch:
                    entry = tar.getmember(name)
                    dst = Path(folder) / name
                    if not entry.isfile() or Path(folder).resolve() not in dst.resolve().parents:
                        raise Failure("Недопустимая запись в базовом дереве.")
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(tar.extractfile(entry).read())
                    if entry.mode & 0o100:
                        dst.chmod(0o755)
        yield Path(folder)


def check(root):
    if not (root / MAKE).is_file():
        raise Failure("Укажите корень AyuGram-iOS через --repo.")
    tracked, others = changed(root, BASE)
    for batch in path_batches(tracked):
        git(root, *DIFF, "--check", BASE, "--", *batch)
    print(f"Изменено {len(tracked)}, новых файлов {len(others)}.", flush=True)
    for guard in ("QuickJSImportCheck", "PostboxImportCheck"):
        print(guard, flush=True)
        run(root, PYTHON + [f"build-system/Make/{guard}.py"], guard)
    tests = ["-m", "unittest", "discover", "-s", "build-system/Make/tests"]
    patterns = (["test_icu_import_check.py", "test_jsc_import_check.py", "test_quickjs_import_check.py"]
                if os.name == "nt" else ["test_*.py"])
    for pattern in patterns:
        print(pattern, flush=True)
        run(root, PYTHON + tests + ["-p", pattern], pattern)


def preflight(root):
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise Failure("Нужен Mac с Apple Silicon и нативный Python arm64.")
    if not (root / MAKE).is_file():
        raise Failure("Укажите корень AyuGram-iOS через --repo.")
    changed(root, BASE)
    modules = git(root, "submodule", "status", "--recursive").splitlines()
    if not modules or any(not line.startswith(b" ") for line in modules):
        raise Failure("Проверьте git submodule status --recursive. Нужны закреплённые коммиты.")
    versions = json.loads((root / "versions.json").read_text(encoding="utf-8"))
    version = run(root, ["xcodebuild", "-version"], "Xcode", capture=True)
    if not version.startswith(("Xcode " + versions["xcode"] + "\n").encode()):
        raise Failure("Проверьте xcode-select -p и версию Xcode из versions.json.")
    run(root, ["xcrun", "--sdk", "iphonesimulator", "--show-sdk-path"], "SDK симулятора")
    return versions["bazel"].split(":")[0]


def external(root, path):
    path = path.expanduser().resolve()
    if path == root or root in path.parents or not path.exists():
        raise Failure("Используйте существующий путь за пределами дерева исходников.")
    return path


def make_command(mode, config, *, bazel=None, number=1, signing=None, target=None, suite=None, cache_dir=None):
    args = PYTHON + [MAKE, "--cacheDir=" + str(cache_dir or Path.home() / "ayugram-bazel-cache")]
    if bazel:
        args.append("--bazel=" + str(bazel))
    args += [{"project": "generateProject", "test": "test"}.get(mode, "build"),
             "--configurationPath=" + str(config)]
    if mode == "device":
        if not signing:
            raise Failure("Для устройства укажите --signing.")
        args.append("--codesigningInformationPath=" + str(signing))
    else:
        args.append("--xcodeManagedCodesigning")
    if mode == "test":
        if suite == "sync" and not target:
            return args + ["--suite=sync"]
        if not target or not re.fullmatch(r"//[A-Za-z0-9_./-]+:[A-Za-z0-9_.-]+", target):
            raise Failure("Укажите один --target //пакет:тест.")
        return args + ["--target=" + target]
    if number < 1:
        raise Failure("Номер сборки должен быть положительным.")
    args.append("--buildNumber=" + str(number))
    if mode != "project":
        configuration = {"device": "debug_arm64", "sim": "debug_sim_arm64", "unsigned": "release_arm64"}
        args.append("--configuration=" + configuration[mode])
    return args


def bazel_launcher(binary, *, unsigned=False):
    # Make.py forwards --bazel but ignores --bazelArguments. Put options before
    # the test target separator, leaving Bazel's --version call unchanged.
    flags = UNSIGNED_FLAGS if unsigned else SIM_FLAGS
    startup = "--nosystem_rc --nohome_rc " if unsigned else ""
    return (
        "#!/bin/sh\nset -eu\n"
        f"bazel={shlex.quote(str(binary))}\n"
        "case \"$1\" in\n"
        f"  build|test) cmd=$1; shift; exec \"$bazel\" {startup}\"$cmd\" "
        + " ".join(flags) + " \"$@\" ;;\n"
        "  --version) exec \"$bazel\" --version ;;\n"
        "  *) exit 64 ;;\nesac\n"
    )


def bootstrap_bazel(root, bazel_version, cache_dir):
    # The pinned upstream loader verifies the binary against versions.json
    # after copying from the CAS and again after a fallback download.
    bootstrap = ("import os, sys; sys.path.insert(0, 'build-system/Make'); "
                 "from BazelLocation import locate_bazel; locate_bazel(os.getcwd(), None, sys.argv[1])")
    run(root, PYTHON + ["-c", bootstrap, str(cache_dir)], "Загрузка Bazel")
    binary = root / "build-input" / f"bazel-{bazel_version}-darwin-arm64"
    if not binary.is_file():
        raise Failure("Bazel arm64 не найден после загрузки.")
    return binary


def native(root, args, bazel_version):
    config = external(root, args.config)
    if not config.is_file():
        raise Failure("Требуется файл конфигурации.")
    signing = None
    if args.action == "device":
        signing = external(root, args.signing)
        if not (signing / "profiles").is_dir():
            raise Failure("Нужен каталог profiles внутри --signing.")
    if args.action == "project" and subprocess.run(["pgrep", "-x", "Xcode"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 1:
        raise Failure("Сохраните работу и закройте Xcode. Генератор выполняет killall Xcode.")
    cloud = args.action == "unsigned" and os.environ.get("GITHUB_ACTIONS") == "true"
    cache = Path(os.environ["RUNNER_TEMP"]) / "ayu-cache" if cloud else Path.home() / "ayugram-bazel-cache"
    with tempfile.TemporaryDirectory(prefix="ayu-ios-") as folder:
        launcher = None
        if args.action in ("sim", "test", "unsigned"):
            launcher = Path(folder) / "bazel"
        command = make_command(args.action, config, bazel=launcher, signing=signing,
                               number=getattr(args, "number", 1), target=getattr(args, "target", None),
                               suite=getattr(args, "suite", None), cache_dir=cache)
        if launcher:
            binary = bootstrap_bazel(root, bazel_version, cache)
            launcher.write_bytes(bazel_launcher(binary, unsigned=args.action == "unsigned").encode())
            launcher.chmod(0o700)
        if cloud:
            values = json.loads(config.read_text(encoding="utf-8"))
            if (values.get("api_id") != "0" or values.get("api_hash") != "" or
                    values.get("bundle_id") != "org.ayugram.client"):
                raise Failure("Cloud build accepts only a portable configuration without credentials.")
            # Finish independent modules in the same attempt so that a failure
            # in one UI target does not conceal issues in all of its siblings.
            command.append("--continueOnError")
            print("Compiling the standalone device target with no credentials.", flush=True)
            status = subprocess.run(command, cwd=root).returncode
            if status:
                raise Failure(f"Build failed (exit {status}).")
            return
        print("Make.py запущен. Вывод скрыт, чтобы не раскрыть параметры API.", flush=True)
        run(root, command, "Make.py " + args.action)
    if args.action in ("sim", "device"):
        ipa = root / "bazel-bin/Telegram/Telegram.ipa"
        if not ipa.is_file() or ipa.stat().st_size == 0:
            raise Failure("Нет ожидаемого Telegram.ipa.")
        print(ipa)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=DEFAULT_TREE)
    actions = parser.add_subparsers(dest="action", required=True)
    for mode in ("check", "doctor", "patch", "project", "sim", "device", "test"):
        p = actions.add_parser(mode)
        if mode == "patch":
            p.add_argument("output", type=Path)
        if mode in ("project", "sim", "device", "test"):
            p.add_argument("--config", type=Path, required=True)
            if mode == "test":
                selection = p.add_mutually_exclusive_group(required=True)
                selection.add_argument("--target")
                selection.add_argument("--suite", choices=["sync"])
            else:
                p.add_argument("--number", type=int, default=1)
            if mode == "device":
                p.add_argument("--signing", type=Path, required=True)
    args = parser.parse_args()
    root = args.repo.expanduser().resolve()
    if args.action == "check":
        check(root)
    elif args.action == "patch":
        output = args.output.resolve()
        if root in output.parents or output.suffix != ".patch":
            raise Failure("Укажите новый файл .patch за пределами исходников.")
        patch, names = source_patch(root)
        with output.open("xb") as out:
            out.write(patch)
        print(*names, sep="\n")
        print("SHA-256", hashlib.sha256(patch).hexdigest())
    else:
        version = preflight(root)
        if args.action != "doctor":
            native(root, args, version)
    print("OK", args.action)


if __name__ == "__main__":
    try:
        main()
    except (Failure, OSError, ValueError, KeyError) as e:
        sys.exit(str(e) if isinstance(e, Failure) else type(e).__name__ + ": проверьте пути и доступ.")
