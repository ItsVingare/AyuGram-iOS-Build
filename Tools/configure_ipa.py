"""Локально добавить настройки Telegram в новую копию неподписанной сборки AyuGram."""
import argparse
import getpass
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import stat
import sys
import tempfile
from typing import Callable, Optional, Tuple, Union
import unicodedata
import warnings
import zipfile

import unsigned
from unsigned import Failure, require


BUNDLE = "org.ayugram.client"
SCHEMA = "AyuGram.ClientConfig.v1"
CLIENT = unsigned.APP + "AyuClient.plist"
Prompt = Callable[[], Tuple[Union[str, int], str]]


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "В JSON повторяется ключ.")
    return result


def configuration(path):
    if path is None:
        # The standard fallback can echo input on terminals without echo control.
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            api_id = getpass.getpass("Telegram api_id (ввод скрыт): ")
            api_hash = getpass.getpass("Telegram api_hash (ввод скрыт): ")
    else:
        require(path.is_file(), "Укажите локальный JSON-файл.")
        with path.open("rb") as stream:
            data = stream.read(4097)
        require(len(data) <= 4096, "Слишком большой файл настроек.")
        config = json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique_object)
        require(isinstance(config, dict), "Нужен объект JSON с идентификатором и ключом приложения.")
        if set(config) == {"api_id", "api_hash"}:
            api_id, api_hash = config["api_id"], config["api_hash"]
        elif {"app_id", "app_hash"} <= config.keys() and not ({"api_id", "api_hash"} & config.keys()):
            # Accept the older field names. Never copy, open or interpret session, proxy,
            # account, device or other data present in an exported profile.
            api_id, api_hash = config["app_id"], config["app_hash"]
        else:
            raise Failure("Укажите одну пару полей api_id и api_hash либо app_id и app_hash.")
    return validate_credentials(api_id, api_hash)


def validate_credentials(api_id, api_hash):
    require(type(api_id) in (int, str) and re.fullmatch(r"[1-9][0-9]{0,9}", str(api_id))
            and int(api_id) <= 2147483647, "api_id должен быть целым числом от 1 до 2147483647.")
    require(isinstance(api_hash, str) and re.fullmatch(r"[0-9a-fA-F]{32}", api_hash)
            and api_hash != "0" * 32, "Проверьте api_hash. Ожидаются 32 шестнадцатеричных символа.")
    return {"api_id": int(api_id), "api_hash": api_hash, "schema": SCHEMA}


def prompted_configuration(prompt: Prompt):
    try:
        fields = prompt()
    except EOFError:
        raise EOFError() from None
    except Exception:
        raise Failure("Не удалось получить параметры клиента.") from None
    require(isinstance(fields, tuple) and len(fields) == 2, "Нужны api_id и api_hash.")
    return validate_credentials(*fields)


def has_marker(stream):
    marker = SCHEMA.encode("ascii") + b"\0"
    tail = b""
    while True:
        block = stream.read(1024 * 1024)
        if not block:
            return False
        data = tail + block
        if marker in data:
            return True
        tail = data[1 - len(marker):]


def manifest(archive):
    return [(item.filename, item.header_offset, item.CRC, item.file_size, item.compress_size,
             item.external_attr) for item in archive.infolist()]


def check_source(archive):
    # These checks identify our build format, not the publisher of an untrusted ZIP.
    info = plistlib.loads(archive.read(unsigned.APP + "Info.plist"))
    require(info.get("CFBundleIdentifier") == BUNDLE and info.get("CFBundleExecutable") == "Telegram"
            and info.get("AyuStandalone") is True,
            "Нужна сборка AyuGram из нашего CI.")
    reserved = CLIENT.casefold()
    candidates = [unsigned.APP + "Telegram"]
    frameworks = unsigned.APP + "Frameworks/"
    for entry in archive.infolist():
        name = unicodedata.normalize("NFC", entry.filename).casefold().rstrip("/")
        require(entry.orig_filename == entry.filename and not stat.S_ISLNK(entry.external_attr >> 16)
                and not any(part in ("", ".", "..") for part in name.split("/")),
                "Недопустимая запись в архиве.")
        require(name != reserved and not name.startswith(reserved + "/"),
                "В архиве уже есть настройки клиента.")
        # Only standard framework binaries checked by unsigned.verify_ipa are
        # eligible. An arbitrary resource can also contain the schema string.
        if entry.filename.startswith(frameworks):
            parts = entry.filename[len(frameworks):].split("/")
            if len(parts) == 2 and parts[1] and parts[0] == parts[1] + ".framework":
                candidates.append(entry.filename)
    for name in candidates:
        with archive.open(name) as binary:
            if has_marker(binary):
                return manifest(archive)
    raise Failure("Приложение не поддерживает локальную настройку AyuGram.")


def restrict_windows(path):
    """Protect the empty staging file before copying any private data into it."""
    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("advapi32", use_last_error=True)
    convert = api.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p)
    convert.restype = wintypes.BOOL
    apply = api.SetFileSecurityW
    apply.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p)
    apply.restype = wintypes.BOOL
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = (ctypes.c_void_p,)
    free.restype = ctypes.c_void_p
    descriptor = ctypes.c_void_p()
    # Protected DACL. Owner rights and Local System, no inherited group access.
    require(convert("D:P(A;;FA;;;OW)(A;;FA;;;SY)", 1, ctypes.byref(descriptor), None),
            "Не удалось подготовить права доступа к файлу.")
    try:
        require(apply(str(path), 0x80000004, descriptor), "Нужен локальный диск с поддержкой прав доступа.")
    finally:
        free(descriptor)


def configure(source: Path, output: Path, config: Optional[Path] = None, *,
              prompt: Optional[Prompt] = None) -> None:
    """Call an optional in-memory prompt once, after validating the source."""
    require(config is None or prompt is None, "Выберите один источник параметров.")
    require(source.is_file() and source.suffix.lower() == output.suffix.lower() == ".ipa",
            "Укажите исходный и новый файлы .ipa.")
    require(output.parent.is_dir() and not os.path.lexists(output), "Выберите новый путь для результата.")
    # Work on a private snapshot. Publish only a complete, verified copy, with
    # no overwrite even if the destination appears while the user is typing.
    fd, temporary = tempfile.mkstemp(prefix=".ayu-", suffix=".tmp", dir=output.parent)
    stage = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as target:
            if os.name == "nt":
                restrict_windows(stage)
            else:
                require(stat.S_IMODE(os.fstat(fd).st_mode) & 0o077 == 0,
                        "Файл доступен другим пользователям.")
            with source.open("rb") as original:
                shutil.copyfileobj(original, target, 1024 * 1024)
        count = unsigned.verify_ipa(stage)
        with zipfile.ZipFile(stage) as archive:
            before = check_source(archive)
        settings = configuration(config) if prompt is None else prompted_configuration(prompt)
        # Append retains the compressed bytes and offsets of all old entries.
        with zipfile.ZipFile(stage, "a") as archive:
            archive.writestr(CLIENT, plistlib.dumps(settings, fmt=plistlib.FMT_BINARY))
        require(unsigned.verify_ipa(stage) == count, "Изменился набор исполняемых файлов.")
        with zipfile.ZipFile(stage) as archive:
            require(manifest(archive)[:-1] == before and archive.namelist()[-1] == CLIENT
                    and plistlib.loads(archive.read(CLIENT)) == settings, "Проверка результата не прошла.")
        if os.name == "nt":
            os.rename(stage, output)  # Windows refuses an existing target.
        else:
            os.link(stage, output)
    finally:
        stage.unlink(missing_ok=True)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally prints rejected arguments, including accidental credentials.
        self.exit(2, "Проверьте аргументы через --help. Ключи через командную строку не принимаются.\n")


def main(argv=None):
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("source", type=Path, help="исходная IPA из доверенной сборки AyuGram CI")
    parser.add_argument("output", type=Path, help="новый локальный файл .ipa")
    parser.add_argument("--config", type=Path, help="локальный JSON с api_id и api_hash или app_id и app_hash")
    args = parser.parse_args(argv)
    try:
        configure(args.source, args.output, args.config)
    except Failure as error:
        sys.exit(str(error))
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        sys.exit("Ввод прерван или терминал не поддерживает скрытый ввод. Можно выбрать локальный JSON.")
    except Exception:
        # Never render exception text, input values, path names or tracebacks.
        sys.exit("Настройка не завершена. Проверьте архив, JSON и доступ к файлам.")
    print("Готово. Новая IPA содержит ваши данные Telegram API. Не публикуйте её.")


if __name__ == "__main__":
    main()
