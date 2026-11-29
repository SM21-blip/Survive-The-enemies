from __future__ import annotations
import ctypes
import csv
import html
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import winreg
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
import tkinter as tk
from tkinter import (filedialog, messagebox, ttk)
APP_NAME = 'Virtual Folder Utility'
APP_VERSION = '1.2.2'
APP_USER_MODEL_ID = 'SM21-blip.VirtualFolderUtility!AppV-1.2.2'
DATA_DIR = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'VirtualFolderUtility'
LOG_DIR = DATA_DIR / 'Logs'
GENERATED_DIR = DATA_DIR / 'Generated'
AUMID_CACHE_PATH = DATA_DIR / 'Cache' / 'aumids.json'
AUMID_CACHE_MAX_AGE_SECONDS = 900
LOG_PATH = LOG_DIR / 'inspector.log'
THIS_PC_NAMESPACE = 'Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\MyComputer\\NameSpace'
DESKTOP_NAMESPACE = 'Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\Desktop\\NameSpace'
CONTROL_PANEL_NAMESPACE = 'Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\ControlPanel\\NameSpace'
MAX_TABLE_ROWS = 3000
TABLE_RENDER_BATCH_SIZE = 100
FILTER_DEBOUNCE_MS = 150
GUID_RE = re.compile('^(?:\\{[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\\}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$')

def configure_logging() -> 'None':
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=LOG_PATH, encoding='utf-8', level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    logging.info('%s %s started; CLSID inspection is read-only.', APP_NAME, APP_VERSION)

def set_process_app_user_model_id() -> 'None':
    shell32 = ctypes.WinDLL('shell32', use_last_error=True)
    set_app_id = shell32.SetCurrentProcessExplicitAppUserModelID
    set_app_id.argtypes = [ctypes.c_wchar_p]
    set_app_id.restype = ctypes.c_long
    result = set_app_id(APP_USER_MODEL_ID)
    if result:
        logging.error('Could not set the process AUMID %s (HRESULT=0x%08X).', APP_USER_MODEL_ID, ctypes.c_uint32(result).value)
        return
    logging.info('Set process AUMID: %s.', APP_USER_MODEL_ID)

def registry_roots() -> 'tuple[tuple[str, int, str], ...]':
    return ('HKCR', winreg.HKEY_CLASSES_ROOT, 'CLSID'), ('HKCU', winreg.HKEY_CURRENT_USER, 'Software\\Classes\\CLSID'), ('HKLM', winreg.HKEY_LOCAL_MACHINE, 'Software\\Classes\\CLSID'), ('HKLM32', winreg.HKEY_LOCAL_MACHINE, 'Software\\WOW6432Node\\Classes\\CLSID')

def read_default(key: 'winreg.HKEYType') -> 'str':
    try:
        value, _ = winreg.QueryValueEx(key, None)
    except OSError:
        pass
    else:
        if value is not None:
            return str(value)
    return ''

def read_named_value(key: 'winreg.HKEYType', value_name: 'str') -> 'str':
    try:
        value, _ = winreg.QueryValueEx(key, value_name)
    except OSError:
        pass
    else:
        if value is not None:
            return str(value)
    return ''

def read_subkey_value(key: 'winreg.HKEYType', subkey: 'str', value_name: 'str | None'=None) -> 'str':
    try:
        with winreg.OpenKey(key, subkey, 0, winreg.KEY_READ) as child:
            value, _ = winreg.QueryValueEx(child, value_name)
        if value is not None:
            return str(value)
    except OSError:
        pass
    return ''

def server_binary_path(server_path: 'str') -> 'str':
    value = os.path.expandvars(server_path.strip())
    if value.startswith('"'):
        closing_quote = value.find('"', 1)
        if closing_quote > 0:
            return value[1:closing_quote]
    match = re.match('^(.+?\\.(?:dll|exe))(?=\\s|$)', value, re.IGNORECASE)
    if match:
        return match.group(1)
    return value.strip('"')

def read_server_file_description(server_path: 'str') -> 'str':
    path = server_binary_path(server_path)
    if not path:
        return ''
    version = ctypes.WinDLL('version', use_last_error=True)
    get_size = version.GetFileVersionInfoSizeW
    get_size.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint)]
    get_size.restype = ctypes.c_uint
    get_info = version.GetFileVersionInfoW
    get_info.argtypes = [ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p]
    get_info.restype = ctypes.c_int
    query_value = version.VerQueryValueW
    query_value.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint)]
    query_value.restype = ctypes.c_int
    handle = ctypes.c_uint()
    size = get_size(path, ctypes.byref(handle))
    if not size:
        return ''
    data = ctypes.create_string_buffer(size)
    if not get_info(path, 0, size, data):
        return ''
    translations_ptr = ctypes.c_void_p()
    translations_size = ctypes.c_uint()
    if not query_value(data, '\\VarFileInfo\\Translation', ctypes.byref(translations_ptr), ctypes.byref(translations_size)) or translations_size.value < 4:
        return ''
    translations = ctypes.cast(translations_ptr, ctypes.POINTER(ctypes.c_ushort * (translations_size.value // 2))).contents
    for index in range(0, len(translations) - 1, 2):
        resource_key = f'\\StringFileInfo\\{translations[index]:04X}{translations[index + 1]:04X}\\FileDescription'
        description_ptr = ctypes.c_void_p()
        description_size = ctypes.c_uint()
        if not query_value(data, resource_key, ctypes.byref(description_ptr), ctypes.byref(description_size)):
            continue
        if description_ptr.value:
            return ctypes.wstring_at(description_ptr.value)
    return ''

def subkey_exists(key: 'winreg.HKEYType', subkey: 'str') -> 'bool':
    try:
        with winreg.OpenKey(key, subkey, 0, winreg.KEY_READ):
            pass
    except OSError:
        return False
    return True

def normalize_guid(value: 'str') -> 'str':
    candidate = value.strip()
    if not GUID_RE.fullmatch(candidate):
        raise ValueError('Enter a GUID such as {12345678-1234-1234-1234-123456789ABC}.')
    return candidate.strip('{}').upper()

def parse_protocol_url(value: 'str') -> 'dict[str, str]':
    parsed = urlsplit(value)
    if parsed.scheme.casefold() != 'vfu' or parsed.netloc.casefold() != 'clsid' or parsed.fragment:
        raise ValueError('Expected a vfu://CLSID/{CLSID}/Action URL.')
    parts = [unquote(part) for part in parsed.path.strip('/').split('/')]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError('Expected a CLSID and action in the URL path.')
    clsid = '{' + normalize_guid(parts[0]) + '}'
    action = parts[1].casefold()
    query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
    if action in {'maptonamespace', 'removefromnamespace'}:
        namespace = query.pop('namespace', [])
        if query or len(namespace) > 1 or namespace and namespace[0].casefold() not in {'thispc', 'desktop'}:
            raise ValueError(f'{parts[1]} accepts only ?namespace=ThisPC or ?namespace=Desktop.')
        result = {'clsid': clsid, 'action': action}
        if namespace:
            result['namespace'] = namespace[0].casefold()
        return result
    if query:
        raise ValueError('This action does not accept query parameters.')
    if action == 'comserver':
        return {'clsid': clsid, 'action': action}
    raise ValueError(f'Unsupported vfu CLSID action: {parts[1]}')

def is_mapped_in_namespace(clsid: 'str', namespace_path: 'str') -> 'bool':
    subkey = namespace_path + '\\{' + normalize_guid(clsid) + '}'
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ):
            pass
    except FileNotFoundError:
        return False
    return True

def mapped_clsids(namespace_path: 'str') -> 'set[str]':
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, namespace_path, 0, winreg.KEY_READ) as root:
            count = winreg.QueryInfoKey(root)[0]
            names = [winreg.EnumKey(root, index) for index in range(count)]
            return {name.strip('{}').upper() for name in names if GUID_RE.fullmatch(name)}
    except FileNotFoundError:
        return set()
    None

def set_namespace_mapping(clsid: 'str', namespace_path: 'str', enabled: 'bool') -> 'None':
    normalized = normalize_guid(clsid)
    available, locations = clsid_is_available('{' + normalized + '}')
    if available:
        raise ValueError('Only a CLSID that is already registered on this PC can be mapped.')
    subkey = namespace_path + '\\{' + normalized + '}'
    if enabled:
        if not subkey_exists(winreg.HKEY_CLASSES_ROOT, 'CLSID\\{' + normalized + '}\\ShellFolder'):
            raise ValueError('Only registered Shell folders can be mapped into Explorer namespaces.')
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ | winreg.KEY_WRITE):
            pass
        logging.info('HKCU namespace map created or confirmed: path=%s CLSID={%s}.', namespace_path, normalized)
        return
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ | winreg.KEY_WRITE) as mapping:
            subkeys, values, _ = winreg.QueryInfoKey(mapping)
            if subkeys or values:
                raise OSError(f'Preserving {subkey}: it contains {subkeys} subkey(s) and {values} value(s).')
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)
        logging.info('Removed HKCU namespace map: path=%s CLSID={%s}.', namespace_path, normalized)
    except FileNotFoundError:
        logging.info('HKCU namespace map was already absent: path=%s CLSID={%s}.', namespace_path, normalized)
        return

def registered_progid_names(clsids: 'set[str]') -> 'dict[str, str]':
    candidates = {}
    for view in winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY:
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, '', 0, winreg.KEY_READ | view) as root:
                names = [winreg.EnumKey(root, index) for index in range(winreg.QueryInfoKey(root)[0])]
        except OSError:
            continue
        for progid in names:
            if not progid.startswith('.'):
                if progid.casefold() in {'appid', 'clsid', 'typelib', 'interface', 'wow6432node'}:
                    continue
                try:
                    with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, progid + '\\CLSID', 0, winreg.KEY_READ | view) as clsid_key:
                        value = read_default(clsid_key)
                except OSError:
                    continue
                if GUID_RE.fullmatch(value):
                    normalized = value.strip('{}').upper()
                    if normalized in clsids:
                        candidates.setdefault(normalized, set()).add(progid)
        continue
    return {clsid: min(names, key=(lambda name: (len(name), name.casefold()))) for clsid, names in candidates.items()}

def disk_usage_rows() -> 'tuple[list[dict[str, object]], list[str]]':
    rows = []
    errors = []
    drive_mask = ctypes.windll.kernel32.GetLogicalDrives()
    for index in range(26):
        if drive_mask & 1 << index:
            drive = f'{chr(ord('A') + index)}:\\'
            try:
                usage = shutil.disk_usage(drive)
                rows.append({'drive': drive, 'total': usage.total, 'used': usage.used, 'free': usage.free, 'percent': usage.used / usage.total * 100 if usage.total else 0})
            except OSError as exc:
                errors.append(f'{drive}: {exc}')
                continue
    return rows, errors

def export_clsids_csv(destination: 'Path', entries: 'list[dict[str, str]]') -> 'None':
    fields = ('name', 'name_source', 'clsid', 'category', 'progid', 'kind', 'threading_model', 'server', 'local_server', 'hive', 'this_pc', 'desktop')
    formula_prefixes = ('=', '+', '-', '@', '\t', '\r')
    with destination.open('w', newline='', encoding='utf-8-sig') as output:
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        for entry in entries:
            row = {field: "'" + value if value.startswith(formula_prefixes) else value for field in fields}
            writer.writerow(row)

def export_aumids_csv(destination: 'Path', entries: 'list[dict[str, str]]') -> 'None':
    fields = ('aumid', 'name', 'visibility', 'package', 'executable', 'entry_point', 'source')
    formula_prefixes = ('=', '+', '-', '@', '\t', '\r')
    with destination.open('w', newline='', encoding='utf-8-sig') as output:
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        for entry in entries:
            writer.writerow({field: "'" + entry.get(field, '') if entry.get(field, '').startswith(formula_prefixes) else entry.get(field, '') for field in fields})

def _local_name(element: 'ET.Element') -> 'str':
    return element.tag.rsplit('}', 1)[-1]

def run_powershell(script: 'str') -> 'subprocess.CompletedProcess[str]':
    conhost = Path(os.environ['WINDIR']) / 'System32' / 'conhost.exe'
    with tempfile.TemporaryDirectory(prefix='VirtualFolderUtility-') as temporary_directory:
        temporary_path = Path(temporary_directory)
        output_path = temporary_path / 'stdout.txt'
        error_path = temporary_path / 'stderr.txt'
        status_path = temporary_path / 'status.txt'
        quote_path = lambda path: str(path).replace("'", "''")
        wrapper = f"""$ErrorActionPreference = 'Stop'
try {{
  $captured = & {{
{script}
  }} | Out-String
  [IO.File]::WriteAllText('{quote_path(output_path)}', $captured, [Text.UTF8Encoding]::new($false))
  [IO.File]::WriteAllText('{quote_path(status_path)}', '0')
}} catch {{
  [IO.File]::WriteAllText('{quote_path(error_path)}', ($_ | Out-String), [Text.UTF8Encoding]::new($false))
  [IO.File]::WriteAllText('{quote_path(status_path)}', '1')
}}
"""
        arguments = subprocess.list2cmdline(['powershell', '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', wrapper])
        os.startfile(str(conhost), 'open', arguments=arguments, show_cmd=1)
        deadline = time.monotonic() + 180
        while not status_path.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        if not status_path.exists():
            raise RuntimeError('PowerShell launched through conhost did not finish.')
        return subprocess.CompletedProcess(arguments, int(status_path.read_text(encoding='utf-8')), output_path.read_text(encoding='utf-8') if output_path.exists() else '', error_path.read_text(encoding='utf-8') if error_path.exists() else '')

def enumerate_aumids() -> 'tuple[list[dict[str, str]], list[str]]':
    script = '\n$ErrorActionPreference = \'Stop\'\n$packages = @(Get-AppxPackage | Select-Object Name, PackageFamilyName, InstallLocation)\n$errors = @()\n[pscustomobject]@{\n  packages = $packages\n  errors = $errors\n} | ConvertTo-Json -Compress -Depth 4\n'
    try:
        result = run_powershell(script)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f'Could not query registered Windows apps: {exc}') from exc
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or f'PowerShell exited with code {result.returncode}.')
    try:
        document = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError('Windows app enumeration returned invalid JSON.') from exc
    if not isinstance(document, dict):
        raise RuntimeError('Windows app enumeration returned an unexpected result.')
    def as_list(value: 'object') -> 'list[dict[str, object]]':
        if isinstance(value, dict):
            return [value]
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        return []

    entries = {}
    raw_errors = document.get('errors')
    errors = [str(error) for error in raw_errors] if isinstance(raw_errors, list) else [str(raw_errors)] if raw_errors else []
    for package in as_list(document.get('packages')):
        package_name = str(package.get('Name') or '')
        package_family = str(package.get('PackageFamilyName') or package_name)
        install_location = str(package.get('InstallLocation') or '')
        manifest_path = Path(install_location) / 'AppxManifest.xml'
        if not install_location or not manifest_path.is_file():
            errors.append(f'{package_name}: AppxManifest.xml was not found.')
            continue
        try:
            root = ET.parse(manifest_path).getroot()
        except (ET.ParseError, OSError) as exc:
            errors.append(f'{package_name}: could not read manifest: {exc}')
            continue
        for application in root.iter():
            if _local_name(application) != 'Application':
                continue
            application_id = application.get('Id', '').strip()
            if not application_id:
                errors.append(f'{package_name}: application has no Id.')
                continue
            hidden = application.get('AppListEntry', '').casefold() == 'none'
            if not hidden:
                continue
            aumid = f'{package_family}!{application_id}'
            visual_elements = next((child for child in application.iter() if child is not application and _local_name(child) == 'VisualElements'), None)
            manifest_name = visual_elements.get('DisplayName', '').strip() if visual_elements is not None else ''
            if not manifest_name or manifest_name.casefold().startswith('ms-resource:'):
                manifest_name = application_id
            executable = application.get('Executable', '').strip()
            if executable and not Path(executable).is_absolute():
                executable = str(Path(install_location) / executable)
            entries[aumid.casefold()] = {'aumid': aumid, 'name': manifest_name, 'visibility': 'Hidden (AppListEntry=none)', 'package': package_family, 'executable': executable, 'entry_point': application.get('EntryPoint', ''), 'source': 'Current-user AppX manifest'}
            continue
        continue
    result_entries = sorted(entries.values(), key=(lambda item: item['aumid'].casefold()))
    if not errors:
        save_aumid_cache(result_entries)
    return result_entries, errors

def load_aumid_cache() -> 'list[dict[str, str]] | None':
    try:
        if time.time() - AUMID_CACHE_PATH.stat().st_mtime > AUMID_CACHE_MAX_AGE_SECONDS:
            return None
        document = json.loads(AUMID_CACHE_PATH.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError):
        logging.warning('Could not read the AUMID cache; performing a fresh scan.', exc_info=True)
        return None
    if not isinstance(document, list) or any(not isinstance(item, dict) or any(not isinstance(item.get(field), str) for field in ('aumid', 'name', 'visibility', 'package', 'executable', 'entry_point', 'source')) for item in document):
        logging.warning('AUMID cache has an invalid format; performing a fresh scan.')
        return None
    return document

def save_aumid_cache(entries: 'list[dict[str, str]]') -> 'None':
    cache_directory = AUMID_CACHE_PATH.parent
    temporary_path = None
    try:
        cache_directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=cache_directory, delete=False) as temporary_file:
            temporary_path = Path(temporary_file.name)
            json.dump(entries, temporary_file, ensure_ascii=False)
        os.replace(temporary_path, AUMID_CACHE_PATH)
    except OSError:
        logging.warning('Could not save the AUMID cache.', exc_info=True)
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                logging.warning('Could not remove temporary AUMID cache file %s.', temporary_path, exc_info=True)

def notify_shell_namespace_changed() -> 'None':
    ctypes.windll.shell32.SHChangeNotify(134217728, 0, None, None)

def enumerate_clsids() -> 'tuple[list[dict[str, str]], list[str]]':
    entries = {}
    errors = []
    appid_names = {}
    server_descriptions = {}
    this_pc_clsids = mapped_clsids(THIS_PC_NAMESPACE)
    desktop_clsids = mapped_clsids(DESKTOP_NAMESPACE)
    control_panel_clsids = set()
    for hive_label, hive in ('HKLM', winreg.HKEY_LOCAL_MACHINE), ('HKCU', winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, CONTROL_PANEL_NAMESPACE, 0, winreg.KEY_READ) as root:
                count = winreg.QueryInfoKey(root)[0]
                names = [winreg.EnumKey(root, index) for index in range(count)]
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(f'{hive_label}\\{CONTROL_PANEL_NAMESPACE}: {exc}')
            continue
        control_panel_clsids.update((name.strip('{}').upper() for name in names if GUID_RE.fullmatch(name)))
    for hive_label, hive, path in registry_roots():
        try:
            with winreg.OpenKey(hive, path, 0, winreg.KEY_READ) as root:
                count = winreg.QueryInfoKey(root)[0]
                names = [winreg.EnumKey(root, index) for index in range(count)]
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(f'{hive_label}\\{path}: {exc}')
            continue
        for clsid_name in names:
            if not GUID_RE.fullmatch(clsid_name):
                continue
            normalized = clsid_name.strip('{}').upper()
            try:
                with winreg.OpenKey(hive, path + '\\' + clsid_name, 0, winreg.KEY_READ) as clsid_key:
                    display_name = read_default(clsid_key)
                    name_source = 'CLSID default' if display_name else ''
                    friendly_type_name = read_named_value(clsid_key, 'FriendlyTypeName')
                    localized_string = read_named_value(clsid_key, 'LocalizedString')
                    progid = read_subkey_value(clsid_key, 'ProgID')
                    version_independent_progid = read_subkey_value(clsid_key, 'VersionIndependentProgID')
                    appid = read_named_value(clsid_key, 'AppID')
                    server = read_subkey_value(clsid_key, 'InprocServer32')
                    local_server = read_subkey_value(clsid_key, 'LocalServer32')
                    threading_model = read_subkey_value(clsid_key, 'InprocServer32', 'ThreadingModel')
                    has_shell_folder = subkey_exists(clsid_key, 'ShellFolder')
            except OSError as exc:
                errors.append(f'{hive_label}\\{path}\\{clsid_name}: {exc}')
                continue

            if not display_name and friendly_type_name and not friendly_type_name.startswith('@'):
                display_name = friendly_type_name
                name_source = 'FriendlyTypeName'
            if not display_name and version_independent_progid:
                display_name = version_independent_progid
                name_source = 'VersionIndependentProgID'
            if not display_name and progid:
                display_name = progid
                name_source = 'ProgID'
            if not display_name and appid:
                normalized_appid = appid.casefold()
                if normalized_appid not in appid_names:
                    try:
                        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, 'AppID\\' + appid, 0, winreg.KEY_READ) as appid_registry_key:
                            appid_names[normalized_appid] = read_named_value(appid_registry_key, 'FriendlyName') or read_default(appid_registry_key) or read_named_value(appid_registry_key, 'LocalService')
                    except OSError:
                        appid_names[normalized_appid] = ''
                display_name = appid_names[normalized_appid]
                if display_name:
                    name_source = 'AppID description'
            if not display_name:
                display_name = friendly_type_name or localized_string
                if display_name:
                    name_source = 'Localized name reference'
            name_server = server or local_server
            if not display_name and name_server:
                normalized_server = name_server.casefold()
                if normalized_server not in server_descriptions:
                    server_descriptions[normalized_server] = read_server_file_description(name_server)
                description = server_descriptions[normalized_server]
                if description:
                    server_name = Path(server_binary_path(name_server)).name
                    display_name = f'{description} ({server_name})'
                    name_source = 'COM server file description'
            kind = 'Shell folder' if has_shell_folder else 'COM class' if server else 'CLSID registration'
            category = 'Control Panel namespace' if normalized in control_panel_clsids else 'Explorer Shell folder' if has_shell_folder else 'Unknown'
            item = {'clsid': '{' + normalized + '}', 'name': display_name, 'name_source': name_source or 'No descriptive metadata', 'category': category, 'progid': version_independent_progid or progid, 'kind': kind, 'server': server, 'local_server': local_server, 'threading_model': threading_model, 'hive': hive_label, 'this_pc': 'Yes' if normalized in this_pc_clsids else '', 'desktop': 'Yes' if normalized in desktop_clsids else ''}
            entries[normalized, hive_label] = item
            continue
        continue
    unknown_without_names = {item['clsid'].strip('{}') for item in entries.values() if item['category'] == 'Unknown' if not item['name']}
    for normalized, progid in registered_progid_names(unknown_without_names).items():
        for hive_label in ('HKCR', 'HKCU', 'HKLM', 'HKLM32'):
            item = entries.get((normalized, hive_label))
            if item and not item['name']:
                item['name'] = progid
                item['name_source'] = 'Reverse ProgID mapping'
                item['progid'] = progid
    return list(entries.values()), errors

def clsid_is_available(candidate: 'str') -> 'tuple[bool, list[str]]':
    normalized = normalize_guid(candidate)
    locations = []
    for hive_label, hive, path in registry_roots():
        try:
            with winreg.OpenKey(hive, path + '\\{' + normalized + '}', 0, winreg.KEY_READ):
                locations.append(f'{hive_label}\\{path}')
        except FileNotFoundError:
            continue
        except OSError as exc:
            if getattr(exc, 'winerror', None) == 2:
                pass
            continue
    return not locations, locations

def suggest_available_guid() -> 'str':
    for _ in range(100):
        candidate = '{' + str(uuid.uuid4()).upper() + '}'
        available, _ = clsid_is_available(candidate)
        if not available:
            continue
        return candidate
    raise RuntimeError('Could not find an unused GUID after 100 attempts.')

def discover_shortcut_items(entries: 'list[dict[str, str]]') -> 'list[dict[str, str]]':
    items = {}
    for entry in entries:
        if entry['kind'] == 'Shell folder':
            clsid = entry['clsid']
            items[f'shell:{clsid.casefold()}'] = {'name': entry['name'] or 'Shell virtual folder', 'kind': 'Shell virtual folder', 'target': str(Path(os.environ['WINDIR']) / 'explorer.exe'), 'arguments': f'shell:::{clsid}'}
    for hive_label, hive in ('HKLM', winreg.HKEY_LOCAL_MACHINE), ('HKCU', winreg.HKEY_CURRENT_USER):
        namespace_path = 'Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\ControlPanel\\NameSpace'
        try:
            with winreg.OpenKey(hive, namespace_path, 0, winreg.KEY_READ) as root:
                count = winreg.QueryInfoKey(root)[0]
                names = [winreg.EnumKey(root, index) for index in range(count)]
        except FileNotFoundError:
            continue
        except OSError as exc:
            logging.warning('Could not scan %s Control Panel namespace: %s', hive_label, exc)
        for name in names:
            if GUID_RE.fullmatch(name):
                clsid = '{' + normalize_guid(name) + '}'
                localized_name = ''
                for entry in entries:
                    if not entry['clsid'].casefold() == clsid.casefold():
                        continue
                    localized_name = entry['name']
                    None
                    break
                items[f'shell:{clsid.casefold()}'] = {'name': localized_name or 'Control Panel namespace item', 'kind': 'Control Panel namespace', 'target': str(Path(os.environ['WINDIR']) / 'explorer.exe'), 'arguments': f'shell:::{clsid}'}
        continue
    windows_dir = Path(os.environ['WINDIR'])
    control_panel = str(windows_dir / 'System32' / 'control.exe')
    cpl_paths = set()
    for directory in windows_dir / 'System32', windows_dir / 'SysWOW64':
        try:
            cpl_paths.update(directory.glob('*.cpl'))
        except OSError as exc:
            logging.warning('Could not enumerate CPL files in %s: %s', directory, exc)
            continue
    registered_cpl_key = 'Software\\Microsoft\\Windows\\CurrentVersion\\Control Panel\\Cpls'
    for hive_label, hive in ('HKLM', winreg.HKEY_LOCAL_MACHINE), ('HKCU', winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, registered_cpl_key, 0, winreg.KEY_READ) as key:
                for index in range(winreg.QueryInfoKey(key)[1]):
                    try:
                        try:
                            value_name, value, _ = winreg.EnumValue(key, index)
                        except OSError as exc:
                            logging.warning('Could not read CPL value %s[%d]: %s', hive_label, index, exc)
                            continue
                    finally:
                        pass
                    if isinstance(value, str):
                        expanded = os.path.expandvars(value.strip().strip('"'))
                        cpl_path = Path(expanded)
                        if not cpl_path.is_absolute():
                            cpl_path = windows_dir / 'System32' / cpl_path
                        if cpl_path.is_file():
                            cpl_paths.add(cpl_path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            logging.warning('Could not read registered CPLs in %s: %s', hive_label, exc)
        try:
            pass
        except FileNotFoundError:
            continue
        except OSError as exc:
            logging.warning('Could not read registered CPLs in %s: %s', hive_label, exc)
        continue
    for path in sorted(cpl_paths, key=(lambda item: str(item).casefold())):
        resolved = str(path.resolve())
        items[f'cpl:{resolved.casefold()}'] = {'name': path.stem, 'kind': 'Control Panel applet', 'target': control_panel, 'arguments': f'"{resolved}"'}
    return sorted(items.values(), key=(lambda item: (item['kind'], item['name'].casefold())))

def write_shortcut_manifest(destination: 'Path', items: 'list[dict[str, str]]', icon_location: 'str') -> 'Path':
    destination.mkdir(parents=True, exist_ok=False)
    document = {'format': 'Virtual Folder Inspector shortcut manifest', 'created_utc': datetime.now(timezone.utc).isoformat(), 'icon_location': icon_location, 'registry_modified': False, 'shortcuts': items}
    manifest_path = destination / 'shortcut-manifest.json'
    manifest_path.write_text(json.dumps(document, indent=2) + '\n', encoding='utf-8')
    return manifest_path

def write_catalog_html(destination: 'Path', items: 'list[dict[str, str]]', icon_location: 'str') -> 'Path':
    rows = '\n'.join((f'<tr><td>{html.escape(item['name'])}</td><td>{html.escape(item['kind'])}</td><td><code>{html.escape(item['arguments'])}</code></td><td><code>{html.escape(item['target'])}</code></td></tr>' for item in items))
    categories = {kind: sum((item['kind'] == kind for item in items)) for kind in sorted({item['kind'] for item in items})}
    summary = ' · '.join((f'{count:,} {html.escape(kind)}' for kind, count in categories.items()))
    badges = ''.join((f'<span class="badge">{count:,} {html.escape(kind)}</span>' for kind, count in categories.items()))
    content = f'<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<meta name="viewport" content="width=device-width, initial-scale=1">\n<title>Virtual Folder Inspector — Namespace Showcase</title>\n<style>\n:root {{ color-scheme: light dark; font-family: "Segoe UI", system-ui, sans-serif; }}\nbody {{ max-width: 1200px; margin: 40px auto; padding: 0 24px; }}\nh1 {{ margin-bottom: 8px; }}\n.intro {{ color: #777; margin-bottom: 24px; }}\n.badge {{ display: inline-block; padding: 7px 12px; margin: 0 8px 8px 0;\n  border-radius: 999px; background: #e8f0fe; color: #174ea6; }}\ntable {{ width: 100%; border-collapse: collapse; margin-top: 20px; }}\nth, td {{ text-align: left; vertical-align: top; padding: 11px 12px;\n  border-bottom: 1px solid #8885; }}\nth {{ position: sticky; top: 0; background: Canvas; }}\ncode {{ overflow-wrap: anywhere; }}\n.note {{ margin-top: 26px; padding: 16px; border-left: 4px solid #4b83ef;\n  background: #8881; }}\n</style>\n</head>\n<body>\n<h1>Virtual Folder Inspector</h1>\n<p class="intro">Visible shortcut catalog · generated {html.escape(datetime.now().astimezone().isoformat(timespec='seconds'))}</p>\n<p><strong>{len(items):,} existing Windows items</strong></p>\n<p>{badges}</p>\n<p>{summary}</p>\n<table>\n<thead><tr><th>Name</th><th>Kind</th><th>Shell / applet arguments</th><th>Shortcut target</th></tr></thead>\n<tbody>{rows}</tbody>\n</table>\n<p class="note">These are regular Windows shortcuts to existing Shell namespace items and Control Panel applets. This catalog and its links do not create CLSIDs, load the inspected DLLs, delete files, or modify the registry. Shortcut icon: <code>{html.escape(icon_location) or '(Windows default)'}</code>.</p>\n</body>\n</html>\n'
    report_path = destination / 'namespace-catalog.html'
    report_path.write_text(content, encoding='utf-8')
    return report_path

def create_shortcuts(destination: 'Path', manifest_path: 'Path', items: 'list[dict[str, str]]', icon_location: 'str') -> 'int':
    script_lines = ["$ErrorActionPreference = 'Stop'", f"$manifest = Get-Content -LiteralPath '{str(manifest_path).replace(chr(39), chr(39) * 2)}' -Raw | ConvertFrom-Json", f"$destination = '{str(destination).replace(chr(39), chr(39) * 2)}'", '$shell = New-Object -ComObject WScript.Shell', '$created = 0', 'foreach ($item in $manifest.shortcuts) {', '  $folder = Join-Path $destination $item.kind', '  New-Item -ItemType Directory -Path $folder -Force | Out-Null', '  $name = $item.name', "  foreach ($character in [IO.Path]::GetInvalidFileNameChars()) { $name = $name.Replace([string]$character, '_') }", "  $name = $name.Trim().TrimEnd('.')", "  if ([string]::IsNullOrWhiteSpace($name)) { $name = 'Windows item' }", '  if ($name.Length -gt 100) { $name = $name.Substring(0, 100).TrimEnd() }', "  $path = Join-Path $folder ($name + '.lnk')", '  $suffix = 2', "  while (Test-Path -LiteralPath $path) { $path = Join-Path $folder ($name + ' (' + $suffix + ').lnk'); $suffix++ }", '  $link = $shell.CreateShortcut($path)', '  $link.TargetPath = $item.target', '  $link.Arguments = $item.arguments', '  $link.WorkingDirectory = [IO.Path]::GetDirectoryName($item.target)', '  if (-not [string]::IsNullOrWhiteSpace($manifest.icon_location)) { $link.IconLocation = $manifest.icon_location }', "  $link.Description = $item.kind + ': ' + $item.name", '  $link.Save()', '  $created++', '}', 'Write-Output $created']
    result = run_powershell('\n'.join(script_lines))
    if result.returncode:
        raise RuntimeError(f'Shortcut creation failed with exit code {result.returncode}: {result.stderr.strip() or result.stdout.strip()}')
    try:
        return int(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise RuntimeError('Shortcut creator returned no valid count.') from None

class InspectorApp(tk.Tk):
    def __init__(self, protocol_action: 'dict[str, str] | None'=None) -> 'None':
        super().__init__()
        self.title(f'{APP_NAME} {APP_VERSION}')
        self.geometry('1180x700')
        self.minsize(850, 500)
        self.events = queue.Queue()
        self.entries = []
        self.aumid_entries = []
        self.last_suggestion = ''
        self.shortcut_button = None
        self.sort_column = 'category'
        self.sort_reverse = False
        self.aumid_sort_column = 'aumid'
        self.aumid_sort_reverse = False
        self.row_by_iid = {}
        self._table_filter_after = None
        self._table_render_after = None
        self._table_render_generation = 0
        self._table_render_rows = []
        self._table_render_index = 0
        self._aumid_filter_after = None
        self._aumid_render_after = None
        self._aumid_render_generation = 0
        self._aumid_render_rows = []
        self._aumid_render_index = 0
        self._aumid_scan_in_progress = False
        self._aumid_loaded = False
        self.pending_protocol_action = protocol_action
        self._build_ui()
        self.after(100, self._drain_events)
        self.after(250, self.refresh)
        self.after(400, self.refresh_disk_usage)

    def _build_ui(self) -> 'None':
        header = ttk.Frame(self, padding=(12, 12, 12, 6))
        header.pack(fill=tk.X)
        ttk.Label(header, text='Virtual Folder Utility', font=('Segoe UI', 15, 'bold')).pack(anchor=tk.W)
        ttk.Label(header, text='Inspect CLSIDs, COM servers, hidden AppListEntry=none AUMIDs for the current user, disk usage and CSV. Unknown is a namespace category; Name source shows where each display name came from.', wraplength=1100).pack(anchor=tk.W, pady=(4, 0))
        actions = ttk.Frame(self, padding=(12, 6))
        actions.pack(fill=tk.X)
        ttk.Button(actions, text='Refresh registry', command=self.refresh).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(actions, text='Suggest available CLSID', command=self.suggest).pack(side=tk.LEFT, padx=6)
        ttk.Button(actions, text='Check CLSID', command=self.check_candidate).pack(side=tk.LEFT, padx=6)
        ttk.Button(actions, text='Save JSON plan', command=self.save_plan).pack(side=tk.LEFT, padx=6)
        ttk.Button(actions, text='Open log folder', command=self.open_logs).pack(side=tk.LEFT, padx=6)
        ttk.Button(actions, text='Export CSV', command=self.export_csv).pack(side=tk.LEFT, padx=6)
        self.shortcut_button = ttk.Button(actions, text='Create namespace shortcut folder', command=self.create_namespace_shortcuts)
        self.shortcut_button.pack(side=tk.LEFT, padx=6)
        icon_row = ttk.Frame(self, padding=(12, 4))
        icon_row.pack(fill=tk.X)
        ttk.Label(icon_row, text='Folder name:').pack(side=tk.LEFT)
        self.folder_name_var = tk.StringVar(value='Virtual Folder Utility Shortcuts')
        ttk.Entry(icon_row, textvariable=self.folder_name_var, width=38).pack(side=tk.LEFT, padx=(8, 16))
        ttk.Label(icon_row, text='Shortcut icon (optional):').pack(side=tk.LEFT)
        self.icon_var = tk.StringVar(value='%WINDIR%\\System32\\moricons.dll,-16')
        ttk.Entry(icon_row, textvariable=self.icon_var, width=55).pack(side=tk.LEFT, padx=8)
        candidate_row = ttk.Frame(self, padding=(12, 4))
        candidate_row.pack(fill=tk.X)
        ttk.Label(candidate_row, text='Candidate CLSID:').pack(side=tk.LEFT)
        self.candidate_var = tk.StringVar()
        self.candidate_entry = ttk.Entry(candidate_row, textvariable=self.candidate_var, width=48)
        self.candidate_entry.pack(side=tk.LEFT, padx=8)
        self.candidate_status = ttk.Label(candidate_row, text='No candidate checked.')
        self.candidate_status.pack(side=tk.LEFT, padx=8)
        search_row = ttk.Frame(self, padding=(12, 6))
        search_row.pack(fill=tk.X)
        ttk.Label(search_row, text='Filter:').pack(side=tk.LEFT)
        self.filter_var = tk.StringVar()
        self.filter_var.trace_add('write', (lambda *_: self._schedule_table_population()))
        ttk.Entry(search_row, textvariable=self.filter_var, width=55).pack(side=tk.LEFT, padx=8)
        self.result_count = ttk.Label(search_row, text='Registry has not been scanned.')
        self.result_count.pack(side=tk.LEFT, padx=8)
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=12, pady=4)
        table_frame = ttk.Frame(self.notebook, padding=(4, 4))
        self.notebook.add(table_frame, text='CLSID registrations')
        columns = ('category', 'name', 'name_source', 'progid', 'clsid', 'kind', 'threading', 'server', 'local_server', 'hive', 'this_pc', 'desktop')
        self.table = ttk.Treeview(table_frame, columns=columns, show='headings', selectmode='browse')
        headings = {'category': ('Category', 185), 'name': ('Display name', 200), 'name_source': ('Name source', 175), 'progid': ('ProgID', 175), 'clsid': ('CLSID', 275), 'kind': ('Registration', 145), 'threading': ('Threading model', 110), 'server': ('InprocServer32 (COM server)', 300), 'local_server': ('LocalServer32 (COM server)', 300), 'hive': ('Registry view', 70), 'this_pc': ('This PC', 65), 'desktop': ('Desktop', 65)}
        for column, (title, width) in headings.items():
            self.table.heading(column, text=title, command=(lambda selected=column: self._sort_table(selected)))
            self.table.column(column, width=width, minwidth=55 if column in {'desktop', 'this_pc'} else 70, stretch=column == 'server')
        y_scroll = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.table.yview)
        x_scroll = ttk.Scrollbar(table_frame, orient=tk.HORIZONTAL, command=self.table.xview)
        self.table.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        self.table.grid(row=0, column=0, sticky='nsew')
        y_scroll.grid(row=0, column=1, sticky='ns')
        x_scroll.grid(row=1, column=0, sticky='ew')
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        self.table.bind('<Double-1>', self._copy_selected_clsid)
        self.table.bind('<Button-3>', self._show_namespace_menu)
        self.namespace_menu = tk.Menu(self, tearoff=False)
        self.namespace_menu.add_command(label='Map to This PC namespace…', command=(lambda: self._map_selected(THIS_PC_NAMESPACE, 'This PC')))
        self.namespace_menu.add_command(label='Remove from This PC namespace…', command=(lambda: self._map_selected(THIS_PC_NAMESPACE, 'This PC', False)))
        self.namespace_menu.add_separator()
        self.namespace_menu.add_command(label='Map to Desktop namespace…', command=(lambda: self._map_selected(DESKTOP_NAMESPACE, 'Desktop')))
        self.namespace_menu.add_command(label='Remove from Desktop namespace…', command=(lambda: self._map_selected(DESKTOP_NAMESPACE, 'Desktop', False)))
        aumid_frame = ttk.Frame(self.notebook, padding=(8, 8))
        self.aumid_frame = aumid_frame
        self.notebook.add(aumid_frame, text='AUMIDs')
        aumid_toolbar = ttk.Frame(aumid_frame)
        aumid_toolbar.pack(fill=tk.X, pady=(0, 6))
        ttk.Button(aumid_toolbar, text='Refresh AUMIDs', command=self.refresh_aumids).pack(side=tk.LEFT)
        ttk.Button(aumid_toolbar, text='Export AUMIDs CSV', command=self.export_aumids_csv).pack(side=tk.LEFT, padx=6)
        self.aumid_summary = ttk.Label(aumid_toolbar, text='Open this tab to scan hidden current-user AUMIDs.')
        self.aumid_summary.pack(side=tk.LEFT, padx=10)
        aumid_filter_row = ttk.Frame(aumid_frame)
        aumid_filter_row.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(aumid_filter_row, text='Filter AUMIDs:').pack(side=tk.LEFT)
        self.aumid_filter_var = tk.StringVar()
        self.aumid_filter_var.trace_add('write', (lambda *_: self._schedule_aumid_population()))
        ttk.Entry(aumid_filter_row, textvariable=self.aumid_filter_var, width=48).pack(side=tk.LEFT, padx=8)
        aumid_columns = ('aumid', 'name', 'visibility', 'package', 'executable', 'entry_point', 'source')
        aumid_table_frame = ttk.Frame(aumid_frame)
        aumid_table_frame.pack(fill=tk.BOTH, expand=True)
        self.aumid_table = ttk.Treeview(aumid_table_frame, columns=aumid_columns, show='headings', selectmode='browse')
        aumid_headings = {'aumid': ('AUMID', 330), 'name': ('Display name', 230), 'visibility': ('Visibility', 190), 'package': ('Package family', 270), 'executable': ('Executable', 300), 'entry_point': ('Entry point', 250), 'source': ('Discovery source', 180)}
        for column, (title, width) in aumid_headings.items():
            self.aumid_table.heading(column, text=title, command=(lambda selected=column: self._sort_aumid_table(selected)))
            self.aumid_table.column(column, width=width, minwidth=80, stretch=column == 'executable')
        aumid_y_scroll = ttk.Scrollbar(aumid_table_frame, orient=tk.VERTICAL, command=self.aumid_table.yview)
        aumid_x_scroll = ttk.Scrollbar(aumid_table_frame, orient=tk.HORIZONTAL, command=self.aumid_table.xview)
        self.aumid_table.configure(yscrollcommand=aumid_y_scroll.set, xscrollcommand=aumid_x_scroll.set)
        self.aumid_table.grid(row=0, column=0, sticky='nsew')
        aumid_y_scroll.grid(row=0, column=1, sticky='ns')
        aumid_x_scroll.grid(row=1, column=0, sticky='ew')
        aumid_table_frame.rowconfigure(0, weight=1)
        aumid_table_frame.columnconfigure(0, weight=1)
        self.aumid_details = ttk.Label(aumid_frame, text="Scans only this user's AppX manifests for hidden AppListEntry=none entries. The scan starts when this tab is opened.", anchor=tk.W, wraplength=1100)
        self.aumid_details.pack(fill=tk.X, pady=(8, 0))
        disk_frame = ttk.Frame(self.notebook, padding=(12, 10))
        self.notebook.add(disk_frame, text='Disk usage')
        disk_toolbar = ttk.Frame(disk_frame)
        disk_toolbar.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(disk_toolbar, text='Refresh disks', command=self.refresh_disk_usage).pack(side=tk.LEFT)
        self.disk_summary = ttk.Label(disk_toolbar, text='Reading local drive usage…')
        self.disk_summary.pack(side=tk.LEFT, padx=12)
        disk_columns = ('drive', 'total', 'used', 'free', 'percent')
        self.disk_table = ttk.Treeview(disk_frame, columns=disk_columns, show='headings', height=12)
        for column, title, width in (('drive', 'Drive', 100), ('total', 'Total', 180), ('used', 'Used', 180), ('free', 'Free', 180), ('percent', 'Used %', 120)):
            self.disk_table.heading(column, text=title)
            self.disk_table.column(column, width=width, anchor=tk.W if column == 'drive' else tk.E)
        self.disk_table.pack(fill=tk.X, expand=False)
        self.disk_details = ttk.Label(disk_frame, text='Drive usage is read-only and reports filesystem totals/free space.', anchor=tk.W)
        self.disk_details.pack(fill=tk.X, pady=(10, 0))
        self.notebook.bind('<<NotebookTabChanged>>', self._on_notebook_tab_changed)
        self.status_var = tk.StringVar(value='Starting read-only registry scan…')
        ttk.Label(self, textvariable=self.status_var, relief=tk.SUNKEN, anchor=tk.W, padding=(8, 4)).pack(fill=tk.X, side=tk.BOTTOM)

    def refresh(self) -> 'None':
        self.status_var.set('Scanning CLSID registry views (read-only)…')
        logging.info('Registry scan requested.')
        threading.Thread(target=self._scan_worker, daemon=True).start()

    def _scan_worker(self) -> 'None':
        try:
            entries, errors = enumerate_clsids()
            self.events.put(('scan', (entries, errors)))
        except Exception:
            logging.exception('Unexpected registry scan failure.')
            self.events.put(('error', 'Registry scan failed; see inspector.log.'))

    def refresh_disk_usage(self) -> 'None':
        self.disk_summary.configure(text='Reading local drive usage…')
        threading.Thread(target=self._disk_worker, daemon=True).start()

    def _disk_worker(self) -> 'None':
        try:
            rows, errors = disk_usage_rows()
            self.events.put(('disk', (rows, errors)))
        except Exception:
            logging.exception('Unexpected disk usage scan failure.')
            self.events.put(('disk_error', 'Disk usage scan failed; see inspector.log.'))

    def _sort_table(self, column: 'str') -> 'None':
        if self.sort_column == column:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_column = column
            self.sort_reverse = False
        self._populate_table()

    def _schedule_table_population(self) -> 'None':
        if self._table_filter_after is not None:
            self.after_cancel(self._table_filter_after)
        if self._table_render_after is not None:
            self.after_cancel(self._table_render_after)
            self._table_render_after = None
        self._table_render_generation += 1
        self._table_filter_after = self.after(FILTER_DEBOUNCE_MS, self._populate_table)

    def _populate_table(self) -> 'None':
        self._table_filter_after = None
        if self._table_render_after is not None:
            self.after_cancel(self._table_render_after)
            self._table_render_after = None
        self._table_render_generation += 1
        generation = self._table_render_generation
        query = self.filter_var.get().strip().casefold()
        entries = tuple(self.entries)
        sort_column = self.sort_column
        sort_reverse = self.sort_reverse
        self.result_count.configure(text='Filtering CLSID registrations…')
        threading.Thread(target=self._prepare_table_rows, args=(generation, entries, query, sort_column, sort_reverse), daemon=True).start()

    def _prepare_table_rows(self, generation: 'int', entries: 'tuple[dict[str, str], ...]', query: 'str', sort_column: 'str', sort_reverse: 'bool') -> 'None':
        try:
            ordered = entries
            if sort_column:
                ordered = sorted(entries, key=(lambda item: (item.get(sort_column, '').casefold() if isinstance(item.get(sort_column), str) else str(item.get(sort_column, '')), item.get('name', '').casefold())), reverse=sort_reverse)
            matched = 0
            rows = []
            for item in ordered:
                values = item['category'], item['name'] or 'No registered display name', item.get('name_source', ''), item.get('progid', ''), item['clsid'], item['kind'], item['threading_model'] or '(not specified)', item['server'] or '(none)', item.get('local_server', '') or '(none)', item['hive'], item.get('this_pc', ''), item.get('desktop', '')
                if query and not any((query in str(value).casefold() for value in values)):
                    continue
                matched += 1
                if matched <= MAX_TABLE_ROWS:
                    rows.append((item, values))
            self.events.put(('table_rows', (generation, rows, matched, len(entries))))
        except Exception as exc:
            logging.exception('CLSID table preparation failed.')
            self.events.put(('table_error', (generation, str(exc))))

    def _render_table_batch(self, generation: 'int') -> 'None':
        if generation != self._table_render_generation:
            return
        self._table_render_after = None
        end = min(self._table_render_index + TABLE_RENDER_BATCH_SIZE, len(self._table_render_rows))
        for item, values in self._table_render_rows[self._table_render_index:end]:
            iid = self.table.insert('', tk.END, values=values)
            self.row_by_iid[iid] = item
        self._table_render_index = end
        if end < len(self._table_render_rows):
            self._table_render_after = self.after(10, lambda: self._render_table_batch(generation))

    def _sort_aumid_table(self, column: 'str') -> 'None':
        if self.aumid_sort_column == column:
            self.aumid_sort_reverse = not self.aumid_sort_reverse
        else:
            self.aumid_sort_column = column
            self.aumid_sort_reverse = False
        self._populate_aumid_table()

    def _schedule_aumid_population(self) -> 'None':
        if self._aumid_filter_after is not None:
            self.after_cancel(self._aumid_filter_after)
        if self._aumid_render_after is not None:
            self.after_cancel(self._aumid_render_after)
            self._aumid_render_after = None
        self._aumid_render_generation += 1
        self._aumid_filter_after = self.after(FILTER_DEBOUNCE_MS, self._populate_aumid_table)

    def _populate_aumid_table(self) -> 'None':
        self._aumid_filter_after = None
        if self._aumid_render_after is not None:
            self.after_cancel(self._aumid_render_after)
            self._aumid_render_after = None
        self._aumid_render_generation += 1
        generation = self._aumid_render_generation
        query = self.aumid_filter_var.get().strip().casefold()
        entries = tuple(self.aumid_entries)
        sort_column = self.aumid_sort_column
        sort_reverse = self.aumid_sort_reverse
        self.aumid_summary.configure(text='Filtering hidden current-user AUMIDs…')
        threading.Thread(target=self._prepare_aumid_rows, args=(generation, entries, query, sort_column, sort_reverse), daemon=True).start()

    def _prepare_aumid_rows(self, generation: 'int', entries: 'tuple[dict[str, str], ...]', query: 'str', sort_column: 'str', sort_reverse: 'bool') -> 'None':
        try:
            ordered = sorted(entries, key=(lambda item: (item.get(sort_column, '').casefold(), item.get('aumid', '').casefold())), reverse=sort_reverse)
            rows = []
            matched = 0
            for item in ordered:
                values = tuple((item.get(column, '') for column in ('aumid', 'name', 'visibility', 'package', 'executable', 'entry_point', 'source')))
                if query and not any((query in value.casefold() for value in values)):
                    continue
                matched += 1
                rows.append(values)
            self.events.put(('aumid_table_rows', (generation, rows, matched, len(entries))))
        except Exception as exc:
            logging.exception('AUMID table preparation failed.')
            self.events.put(('aumid_table_error', (generation, str(exc))))

    def _render_aumid_batch(self, generation: 'int') -> 'None':
        if generation != self._aumid_render_generation:
            return
        self._aumid_render_after = None
        end = min(self._aumid_render_index + TABLE_RENDER_BATCH_SIZE, len(self._aumid_render_rows))
        for values in self._aumid_render_rows[self._aumid_render_index:end]:
            self.aumid_table.insert('', tk.END, values=values)
        self._aumid_render_index = end
        if end < len(self._aumid_render_rows):
            self._aumid_render_after = self.after(10, lambda: self._render_aumid_batch(generation))

    def _on_notebook_tab_changed(self, _event: 'tk.Event') -> 'None':
        if self.notebook.select() == str(self.aumid_frame) and not self._aumid_loaded and not self._aumid_scan_in_progress:
            self.refresh_aumids()

    def refresh_aumids(self) -> 'None':
        if self._aumid_scan_in_progress:
            return
        self._aumid_scan_in_progress = True
        self.aumid_summary.configure(text='Scanning hidden current-user AUMIDs through conhost.exe…')
        threading.Thread(target=self._aumid_worker, daemon=True).start()

    def _aumid_worker(self) -> 'None':
        try:
            cached_entries = load_aumid_cache()
            if cached_entries is not None:
                self.events.put(('aumid_cached', cached_entries))
            entries, errors = enumerate_aumids()
            self.events.put(('aumid_scan', (entries, errors)))
        except Exception as exc:
            logging.exception('AUMID scan failed.')
            self.events.put(('aumid_error', str(exc)))

    def export_aumids_csv(self) -> 'None':
        if not self.aumid_entries:
            messagebox.showwarning(APP_NAME, 'Wait for the AUMID scan to finish before exporting.')
            return
        GENERATED_DIR.mkdir(parents=True, exist_ok=True)
        destination = filedialog.asksaveasfilename(title='Export AUMIDs', initialdir=str(GENERATED_DIR), initialfile='aumids.csv', defaultextension='.csv', filetypes=[('CSV file', '*.csv')])
        if not destination:
            return
        try:
            export_aumids_csv(Path(destination), self.aumid_entries)
        except OSError as exc:
            logging.exception('AUMID CSV export failed: %s', destination)
            messagebox.showerror(APP_NAME, f'Could not write AUMID CSV:\n{exc}')
            return
        logging.info('AUMID CSV exported: path=%s rows=%d.', destination, len(self.aumid_entries))
        self.status_var.set(f'Exported {len(self.aumid_entries):,} AUMIDs to {destination}')

    def _show_namespace_menu(self, event: 'tk.Event') -> 'None':
        iid = self.table.identify_row(event.y)
        if not iid:
            return
        self.table.selection_set(iid)
        item = self.row_by_iid.get(iid)
        if not item:
            return
        self.selected_entry = item
        this_pc = bool(item.get('this_pc'))
        desktop = bool(item.get('desktop'))
        self.namespace_menu.entryconfigure(0, state=tk.NORMAL if item['kind'] == 'Shell folder' and not this_pc else tk.DISABLED)
        self.namespace_menu.entryconfigure(1, state=tk.NORMAL if this_pc else tk.DISABLED)
        self.namespace_menu.entryconfigure(3, state=tk.NORMAL if item['kind'] == 'Shell folder' and not desktop else tk.DISABLED)
        self.namespace_menu.entryconfigure(4, state=tk.NORMAL if desktop else tk.DISABLED)
        self.namespace_menu.tk_popup(event.x_root, event.y_root)

    def _map_selected(self, namespace_path: 'str', display_name: 'str', enabled: 'bool'=True) -> 'None':
        item = getattr(self, 'selected_entry', None)
        if not item:
            return
        clsid = item['clsid']
        action = 'add' if enabled else 'remove'
        question = f"{'Add' if enabled else 'Remove'} {item['name'] or clsid} ({clsid}) {'to' if enabled else 'from'} the current user's {display_name} namespace?\n\nThis changes only the HKCU namespace map. It does not create a COM handler or load a DLL. Windows Explorer may need a refresh or sign-out to show the change."
        if not messagebox.askyesno(APP_NAME, question, icon=messagebox.WARNING):
            return
        try:
            set_namespace_mapping(clsid, namespace_path, enabled)
            notify_shell_namespace_changed()
        except (OSError, ValueError) as exc:
            logging.exception('Could not %s %s namespace map for %s.', action, display_name, clsid)
            messagebox.showerror(APP_NAME, f'Could not update the {display_name} namespace map:\n{exc}')
            self.status_var.set(f'Namespace map update failed; see {LOG_PATH}')
            return
        logging.info('User confirmed namespace map action=%s location=%s clsid=%s name=%s.', action, display_name, clsid, item['name'])
        self.status_var.set(f'{'Mapped to' if enabled else 'Removed from'} {display_name}; refreshing registrations.')
        self.refresh()

    def _dispatch_protocol_action(self) -> 'None':
        action = self.pending_protocol_action
        self.pending_protocol_action = None
        if action is None:
            return
        item = next((entry for entry in self.entries if entry['clsid'].casefold() == action['clsid'].casefold()), None)
        if item is None:
            messagebox.showerror(APP_NAME, f"CLSID {action['clsid']} is not registered on this PC.")
            return
        if action['action'] == 'comserver':
            details = [
                f"CLSID: {item['clsid']}",
                f"Name: {item['name'] or '(not registered)'}",
                f"In-process server: {item['server'] or '(none)'}",
                f"Local server: {item['local_server'] or '(none)'}",
                f"Registry view: {item['hive']}",
            ]
            messagebox.showinfo(APP_NAME, '\n'.join(details))
            return
        if action['action'] == 'maptonamespace' and item['kind'] != 'Shell folder':
            messagebox.showerror(APP_NAME, f"CLSID {action['clsid']} is not a registered Shell folder.")
            return
        selected_namespace = action.get('namespace')
        if selected_namespace is None:
            choice = messagebox.askyesnocancel(
                APP_NAME,
                'Choose namespace: Yes for This PC, No for Desktop, Cancel to do nothing.',
            )
            if choice is None:
                return
            selected_namespace = 'thispc' if choice else 'desktop'
        namespace, display_name = (
            (THIS_PC_NAMESPACE, 'This PC')
            if selected_namespace == 'thispc'
            else (DESKTOP_NAMESPACE, 'Desktop')
        )
        self.selected_entry = item
        self._map_selected(namespace, display_name, action['action'] == 'maptonamespace')

    def export_csv(self) -> 'None':
        if not self.entries:
            messagebox.showwarning(APP_NAME, 'Wait for the CLSID scan to finish before exporting.')
            return
        destination = filedialog.asksaveasfilename(title='Export CLSID registrations', initialdir=str(GENERATED_DIR), initialfile='clsid-registrations.csv', defaultextension='.csv', filetypes=[('CSV file', '*.csv')])
        if not destination:
            return
        try:
            export_clsids_csv(Path(destination), self.entries)
        except OSError as exc:
            logging.exception('CSV export failed: %s', destination)
            messagebox.showerror(APP_NAME, f'Could not write CSV:\n{exc}')
            return
        logging.info('CSV exported: path=%s rows=%d.', destination, len(self.entries))
        self.status_var.set(f'Exported {len(self.entries):,} CLSIDs to {destination}')

    @staticmethod
    def _format_bytes(value: 'int') -> 'str':
        size = float(value)
        for unit in ('B', 'KB', 'MB', 'GB', 'TB', 'PB'):
            if size < 1024 or unit == 'PB':
                return f'{size:,.1f} {unit}'
            size /= 1024
        return f'{size:,.1f} PB'

    def _render_disk_usage(self, rows: 'list[dict[str, object]]', errors: 'list[str]') -> 'None':
        self.disk_table.delete(*self.disk_table.get_children())
        total_bytes = sum((int(row['total']) for row in rows))
        used_bytes = sum((int(row['used']) for row in rows))
        free_bytes = sum((int(row['free']) for row in rows))
        for row in rows:
            self.disk_table.insert('', tk.END, values=(row['drive'], self._format_bytes(int(row['total'])), self._format_bytes(int(row['used'])), self._format_bytes(int(row['free'])), f'{float(row['percent']):.1f}%'))
        self.disk_summary.configure(text=f'{len(rows)} ready drive(s) · {self._format_bytes(used_bytes)} used · {self._format_bytes(free_bytes)} free · {self._format_bytes(total_bytes)} total')
        if errors:
            self.disk_details.configure(text='Some drive(s) could not be read: ' + ' | '.join(errors))
            for error in errors:
                logging.warning('Disk usage read issue: %s', error)
        else:
            self.disk_details.configure(text='Read-only filesystem capacity; used space is calculated as total minus free.')
        logging.info('Disk scan displayed: ready_drives=%d errors=%d total=%d used=%d free=%d.', len(rows), len(errors), total_bytes, used_bytes, free_bytes)

    def suggest(self) -> 'None':
        self.candidate_status.configure(text='Checking a random GUID against registry views…')
        self.status_var.set('Generating a GUID suggestion (read-only availability check)…')
        threading.Thread(target=self._suggest_worker, daemon=True).start()

    def _suggest_worker(self) -> 'None':
        try:
            candidate = suggest_available_guid()
            self.events.put(('suggestion', candidate))
        except Exception as exc:
            logging.exception('Could not suggest a free CLSID.')
            self.events.put(('suggestion_error', str(exc)))
            return

    def create_namespace_shortcuts(self) -> 'None':
        if not self.entries:
            messagebox.showwarning(APP_NAME, 'Refresh the registry scan before creating shortcuts.')
            return
        items = discover_shortcut_items(self.entries)
        if not items:
            messagebox.showwarning(APP_NAME, 'No existing Shell folders or Control Panel applets were found.')
            return
        folder_name = self.folder_name_var.get().strip()
        reserved_names = {'AUX', 'CON', 'NUL', 'PRN', *(f'COM{index}' for index in range(1, 10)), *(f'LPT{index}' for index in range(1, 10))}
        if folder_name:
            if not folder_name in {'.', '..'}:
                if any((character in folder_name for character in '<>:"/\\|?*')) or folder_name.endswith(('.', ' ')) or len(folder_name) > 100 or folder_name.split('.')[0].upper() in reserved_names:
                    messagebox.showwarning(APP_NAME, 'Enter a valid folder name without path separators or Windows-reserved characters.')
                    return
        parent = filedialog.askdirectory(title='Choose where to create the shortcut folder', initialdir=str(Path.home()), mustexist=True)
        if not parent:
            return
        icon_location = os.path.expandvars(self.icon_var.get().strip())
        self.shortcut_button.configure(state=tk.DISABLED)
        self.status_var.set(f'Creating a shortcut folder for {len(items):,} existing items…')
        logging.info('Shortcut folder requested: items=%d parent=%s folder=%s icon=%s.', len(items), parent, folder_name, icon_location)
        threading.Thread(target=self._shortcut_worker, args=(Path(parent), folder_name, items, icon_location), daemon=True).start()

    def _shortcut_worker(self, parent: 'Path', folder_name: 'str', items: 'list[dict[str, str]]', icon_location: 'str') -> 'None':
        try:
            base = parent / folder_name
            destination = base
            suffix = 2
            while destination.exists():
                destination = parent / f'{base.name} ({suffix})'
                suffix += 1
            manifest_path = write_shortcut_manifest(destination, items, icon_location)
            catalog_path = write_catalog_html(destination, items, icon_location)
            count = create_shortcuts(destination, manifest_path, items, icon_location)
            logging.info('Shortcut folder created: path=%s items=%d icon=%s catalog=%s manifest=%s registry_modified=False.', destination, count, icon_location, catalog_path, manifest_path)
            self.events.put(('shortcuts_created', (str(destination), count)))
        except Exception as exc:
            logging.exception('Could not create namespace shortcut folder.')
            self.events.put(('shortcuts_error', str(exc)))
            return

    def check_candidate(self) -> 'None':
        try:
            candidate = self.candidate_var.get().strip()
            available, locations = clsid_is_available(candidate)
        except ValueError as exc:
            messagebox.showwarning(APP_NAME, str(exc))
            return
        if available:
            self.candidate_status.configure(text='No matching registration found.')
            self.status_var.set('No matching CLSID key was found in the checked registry views; this is not a reservation.')
            logging.info('Availability checked: clsid=%s available=True.', candidate)
            return
        self.candidate_status.configure(text=f'Already registered: {', '.join(locations)}')
        self.status_var.set('That CLSID is already registered in at least one view.')
        logging.info('Availability checked: clsid=%s available=False locations=%s.', candidate, locations)

    def save_plan(self) -> 'None':
        candidate = self.candidate_var.get().strip()
        if not GUID_RE.fullmatch(candidate):
            messagebox.showwarning(APP_NAME, 'Suggest or enter a valid CLSID first.')
            return
        available, locations = clsid_is_available(candidate)
        GENERATED_DIR.mkdir(parents=True, exist_ok=True)
        destination = filedialog.asksaveasfilename(title='Save read-only CLSID suggestion', initialdir=str(GENERATED_DIR), initialfile=f'clsid-suggestion-{candidate.strip('{}').lower()}.json', defaultextension='.json', filetypes=[('JSON report', '*.json')])
        if not destination:
            return
        document = {'format': 'Virtual Folder Inspector CLSID suggestion', 'created_utc': datetime.now(timezone.utc).isoformat(), 'clsid': candidate, 'currently_available_in_checked_views': available, 'registered_locations': locations, 'checked_registry_views': [f'{label}\\{path}' for label, _, path in registry_roots()], 'artifact_is_inert_data_only': True, 'registry_modified': False, 'dlls_loaded_or_executed': False, 'note': 'This is an informational JSON report only. Availability is a point-in-time observation, not a reservation. The file does not register a COM class, Shell namespace extension, DLL, or Control Panel item.'}
        Path(destination).write_text(json.dumps(document, indent=2) + '\n', encoding='utf-8')
        logging.info('Informational CLSID plan exported: path=%s clsid=%s available=%s.', destination, candidate, available)
        self.status_var.set(f'Saved inert JSON suggestion: {destination}')
        messagebox.showinfo(APP_NAME, f'Saved JSON suggestion:\n{destination}')

    def open_logs(self) -> 'None':
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(str(LOG_DIR))
        logging.info('Opened inspector log folder.')

    def _copy_selected_clsid(self, _event: 'tk.Event') -> 'None':
        selected = self.table.selection()
        if not selected:
            return
        clsid = self.table.item(selected[0], 'values')[4]
        self.clipboard_clear()
        self.clipboard_append(clsid)
        self.status_var.set(f'Copied {clsid} to clipboard.')

    def _drain_events(self) -> 'None':
        try:
            event, payload = self.events.get_nowait()
        except queue.Empty:
            self.after(100, self._drain_events)
            return

        if event == 'scan':
            self.entries, errors = payload
            self._populate_table()
            self.status_var.set(f'Scan complete: {len(self.entries):,} CLSID registrations; {len(errors)} access/read issue(s). Showing up to {MAX_TABLE_ROWS:,} rows.')
            logging.info('Registry scan completed: entries=%d errors=%d.', len(self.entries), len(errors))
            for error in errors:
                logging.warning('Registry scan issue: %s', error)
            if self.pending_protocol_action is not None:
                self.after_idle(self._dispatch_protocol_action)
        elif event == 'table_rows':
            generation, rows, matched, total = payload
            if generation == self._table_render_generation:
                self.table.delete(*self.table.get_children())
                self.row_by_iid.clear()
                self._table_render_rows = rows
                self._table_render_index = 0
                self.result_count.configure(text=f'Showing {min(matched, MAX_TABLE_ROWS):,} of {matched:,} matches ({total:,} total)')
                self._render_table_batch(generation)
        elif event == 'table_error':
            generation, error = payload
            if generation == self._table_render_generation:
                self.result_count.configure(text=f'CLSID table update failed: {error}')
                self.status_var.set('Could not update the CLSID table; see inspector.log.')
        elif event == 'aumid_table_rows':
            generation, rows, matched, total = payload
            if generation == self._aumid_render_generation:
                self.aumid_table.delete(*self.aumid_table.get_children())
                self._aumid_render_rows = rows
                self._aumid_render_index = 0
                self.aumid_summary.configure(text=f'Showing {matched:,} of {total:,} hidden current-user AUMIDs')
                self._render_aumid_batch(generation)
        elif event == 'aumid_table_error':
            generation, error = payload
            if generation == self._aumid_render_generation:
                self.aumid_summary.configure(text=f'AUMID table update failed: {error}')
        elif event == 'aumid_cached':
            if payload != self.aumid_entries:
                self.aumid_entries = payload
                self._populate_aumid_table()
            self._aumid_loaded = True
            self.aumid_details.configure(text='Showing this user’s cached hidden AppListEntry=none apps while a fresh scan runs through conhost.exe.')
        elif event == 'aumid_scan':
            self._aumid_scan_in_progress = False
            self._aumid_loaded = True
            entries, errors = payload
            if entries != self.aumid_entries or self.aumid_summary.cget('text').startswith('Scanning'):
                self.aumid_entries = entries
                self._populate_aumid_table()
            hidden = len(self.aumid_entries)
            self.aumid_details.configure(text=f"Scanned this user's AppX manifests; {hidden:,} hidden AppListEntry=none app(s) included; {len(errors)} issue(s). Listed apps and all-users packages are excluded.")
            logging.info('AUMID scan completed: hidden_entries=%d issues=%d.', len(self.aumid_entries), len(errors))
            for error in errors:
                logging.warning('AUMID scan issue: %s', error)
        elif event == 'aumid_error':
            self._aumid_scan_in_progress = False
            self.aumid_summary.configure(text='AUMID scan failed.')
            if self._aumid_loaded:
                self.aumid_details.configure(text=f'Fresh AUMID scan failed; cached results remain visible. {payload}')
                self.aumid_summary.configure(text=f'Using cached hidden current-user AUMIDs; refresh failed.')
            else:
                self.aumid_details.configure(text=str(payload))
                self.status_var.set('AUMID scan failed; see inspector.log.')
            logging.error('AUMID scan failed: %s', payload)
        elif event == 'disk':
            rows, errors = payload
            self._render_disk_usage(rows, errors)
        elif event == 'disk_error':
            self.disk_summary.configure(text=str(payload))
            self.disk_details.configure(text='See the activity log for details.')
            self.status_var.set(str(payload))
        elif event == 'suggestion':
            candidate = str(payload)
            self.last_suggestion = candidate
            self.candidate_var.set(candidate)
            self.candidate_status.configure(text='No matching registration found.')
            self.status_var.set('Suggested an unregistered GUID; it is not reserved and the registry is unchanged.')
            logging.info('Suggested currently unused CLSID %s.', candidate)
        elif event == 'suggestion_error':
            self.candidate_status.configure(text='Suggestion failed; see log.')
            messagebox.showerror(APP_NAME, str(payload))
        elif event == 'shortcuts_created':
            destination, count = payload
            self.shortcut_button.configure(state=tk.NORMAL)
            self.status_var.set(f'Created {count:,} ordinary shortcuts; registry unchanged.')
            try:
                os.startfile(destination)
            except OSError:
                logging.exception('Shortcuts created but Explorer could not open %s.', destination)
                messagebox.showwarning(APP_NAME, f'Shortcuts were created, but Explorer could not open the folder:\n{destination}')
            else:
                messagebox.showinfo(APP_NAME, f'Created {count:,} shortcuts.\n\n{destination}\n\nNo registry entries were changed.')
        elif event == 'shortcuts_error':
            self.shortcut_button.configure(state=tk.NORMAL)
            self.status_var.set('Shortcut creation failed; see the log for details.')
            messagebox.showerror(APP_NAME, str(payload))
        elif event == 'error':
            self.status_var.set(str(payload))
            messagebox.showerror(APP_NAME, str(payload))
        self.after(100, self._drain_events)


if __name__ == '__main__':
    configure_logging()
    set_process_app_user_model_id()
    protocol_action = None
    protocol_error = None
    if len(sys.argv) == 2 and sys.argv[1].casefold().startswith('vfu:'):
        try:
            protocol_action = parse_protocol_url(sys.argv[1])
        except ValueError as exc:
            protocol_error = str(exc)
            logging.warning('Rejected protocol URL %r: %s', sys.argv[1], exc)
    app = InspectorApp(protocol_action)
    if protocol_error:
        app.after(0, lambda: messagebox.showerror(APP_NAME, protocol_error))
    app.mainloop()
# WARNING: Decompyle incomplete
