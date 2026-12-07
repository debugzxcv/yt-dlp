from __future__ import annotations

import abc
import dataclasses
import functools
import os.path
import subprocess
import sys
import sysconfig
import tempfile

from ._utils import Popen, _get_exe_version_output, detect_exe_version, version_tuple


_FALLBACK_PATHEXT = ('.COM', '.EXE', '.BAT', '.CMD')


def _find_exe(basename: str) -> str:
    # Check in Python "scripts" path, e.g. for pipx-installed binaries
    binary = os.path.join(
        sysconfig.get_path('scripts'),
        basename + sysconfig.get_config_var('EXE'))
    if os.access(binary, os.F_OK | os.X_OK) and not os.path.isdir(binary):
        return binary

    if os.name != 'nt':
        return basename

    paths: list[str] = []

    # binary dir
    if getattr(sys, 'frozen', False):
        paths.append(os.path.dirname(sys.executable))
    # cwd
    paths.append(os.getcwd())
    # PATH items
    if path := os.environ.get('PATH'):
        paths.extend(filter(None, path.split(os.path.pathsep)))

    pathext = os.environ.get('PATHEXT')
    if pathext is None:
        exts = _FALLBACK_PATHEXT
    else:
        exts = tuple(ext for ext in pathext.split(os.path.pathsep) if ext)

    visited = set()
    for path in map(os.path.realpath, paths):
        normed = os.path.normcase(path)
        if normed in visited:
            continue
        visited.add(normed)

        for ext in exts:
            binary = os.path.join(path, f'{basename}{ext}')
            if os.access(binary, os.F_OK | os.X_OK) and not os.path.isdir(binary):
                return binary

    return basename


def _determine_runtime_path(path, basename):
    if not path:
        return _find_exe(basename)
    if os.path.isdir(path):
        return os.path.join(path, basename)
    return path


@dataclasses.dataclass(frozen=True)
class JsRuntimeInfo:
    name: str
    path: str
    version: str
    version_tuple: tuple[int, ...]
    supported: bool = True


class JsRuntime(abc.ABC):
    def __init__(self, path=None):
        self._path = path

    @functools.cached_property
    def info(self) -> JsRuntimeInfo | None:
        return self._info()

    @abc.abstractmethod
    def _info(self) -> JsRuntimeInfo | None:
        raise NotImplementedError


def run_code(code: str, js_runtimes: dict, *, timeout: float | None = None) -> str:
    """Execute JavaScript with the first enabled, supported JS runtime.

    The code's stdout is returned verbatim; use ``console.log`` to emit a result.
    Only enable runtimes you trust. This helper is not a security boundary and
    JavaScript should not be treated as safe merely because it came from a page.
    """
    if not isinstance(code, str):
        raise TypeError('JavaScript code must be a string')

    runtimes = {
        name: runtime for name, runtime in (js_runtimes or {}).items()
        if name in ('deno', 'node', 'quickjs', 'bun') and runtime
        and runtime.info and runtime.info.supported
    }
    runtime_name = next((name for name in ('deno', 'node', 'quickjs', 'bun') if name in runtimes), None)
    if runtime_name is None:
        raise RuntimeError('No supported JavaScript runtime is enabled and available')

    info = runtimes[runtime_name].info
    if runtime_name == 'deno':
        # Execute with no filesystem, network, environment, FFI, or system access.
        cmd = [info.path, 'run', '--ext=js', '--no-prompt', '--no-remote', '--no-lock', '--no-config',
               '--no-npm', '--no-read', '--no-write', '--no-env', '--no-net', '--no-ffi', '--no-sys', '-']
        stdin = code
    elif runtime_name == 'node':
        # Node's permission model is deny-by-default; stdin is the sole source.
        permission_args = (['--permission'] if info.version_tuple >= (23, 5, 0)
                           else ['--experimental-permission', '--no-warnings=ExperimentalWarning'])
        cmd = [info.path, *permission_args, '-']
        stdin = code
    elif runtime_name == 'quickjs':
        # QuickJS does not read scripts from stdin.
        with tempfile.NamedTemporaryFile(mode='w', suffix='.js', delete=False, encoding='utf-8') as script:
            script.write(code)
            script_path = script.name
        try:
            stdout, stderr, returncode = Popen.run(
                [info.path, '--script', script_path], text=True, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(script_path)
        if returncode or stderr:
            raise RuntimeError(f'Error running QuickJS (returncode: {returncode}){": " + stderr.strip() if stderr else ""}')
        return stdout
    elif runtime_name == 'bun':
        cmd = [info.path, '--bun', 'run', '--no-addons', '--no-install', '-']
        stdin = code

    stdout, stderr, returncode = Popen.run(
        cmd, text=True, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if returncode or stderr:
        raise RuntimeError(
            f'Error running {runtime_name} (returncode: {returncode})'
            f'{": " + stderr.strip() if stderr else ""}')
    return stdout


class DenoJsRuntime(JsRuntime):
    MIN_SUPPORTED_VERSION = (2, 3, 0)

    def _info(self):
        path = _determine_runtime_path(self._path, 'deno')
        out = _get_exe_version_output(path, ['--version'])
        if not out:
            return None
        version = detect_exe_version(out, r'^deno (\S+)', 'unknown')
        vt = version_tuple(version, lenient=True)
        return JsRuntimeInfo(
            name='deno', path=path, version=version, version_tuple=vt,
            supported=vt >= self.MIN_SUPPORTED_VERSION)


class BunJsRuntime(JsRuntime):
    MIN_SUPPORTED_VERSION = (1, 2, 11)

    def _info(self):
        path = _determine_runtime_path(self._path, 'bun')
        out = _get_exe_version_output(path, ['--version'])
        if not out:
            return None
        version = detect_exe_version(out, r'^(\S+)', 'unknown')
        vt = version_tuple(version, lenient=True)
        return JsRuntimeInfo(
            name='bun', path=path, version=version, version_tuple=vt,
            supported=vt >= self.MIN_SUPPORTED_VERSION)


class NodeJsRuntime(JsRuntime):
    MIN_SUPPORTED_VERSION = (22, 0, 0)

    def _info(self):
        path = _determine_runtime_path(self._path, 'node')
        out = _get_exe_version_output(path, ['--version'])
        if not out:
            return None
        version = detect_exe_version(out, r'^v(\S+)', 'unknown')
        vt = version_tuple(version, lenient=True)
        return JsRuntimeInfo(
            name='node', path=path, version=version, version_tuple=vt,
            supported=vt >= self.MIN_SUPPORTED_VERSION)


class QuickJsRuntime(JsRuntime):
    MIN_SUPPORTED_VERSION = (2023, 12, 9)

    def _info(self):
        path = _determine_runtime_path(self._path, 'qjs')
        # quickjs does not have --version and --help returns a status code of 1
        out = _get_exe_version_output(path, ['--help'], ignore_return_code=True)
        if not out:
            return None
        is_ng = 'QuickJS-ng' in out

        version = detect_exe_version(out, r'^QuickJS(?:-ng)?\s+version\s+(\S+)', 'unknown')
        vt = version_tuple(version, lenient=True)
        if is_ng:
            return JsRuntimeInfo(
                name='quickjs-ng', path=path, version=version, version_tuple=vt,
                supported=vt > (0,))
        return JsRuntimeInfo(
            name='quickjs', path=path, version=version, version_tuple=vt,
            supported=vt >= self.MIN_SUPPORTED_VERSION)
