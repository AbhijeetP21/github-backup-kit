"""Durable local state and bounded subprocess execution."""
from __future__ import annotations
import contextlib
import ctypes
import json
import os
from pathlib import Path
import subprocess
import time


class BackupError(RuntimeError):
    pass


@contextlib.contextmanager
def hidden_child_windows():
    """Hide console helpers launched by an upstream library on Windows."""
    if os.name != 'nt':
        yield
        return
    original=subprocess.Popen
    class HiddenPopen(original):
        def __init__(self,*args,**kwargs):
            kwargs['creationflags']=kwargs.get('creationflags',0)|subprocess.CREATE_NO_WINDOW
            super().__init__(*args,**kwargs)
    subprocess.Popen=HiddenPopen
    try:
        yield
    finally:
        subprocess.Popen=original


def long_path(path: Path) -> Path:
    """Use Win32 extended paths for deeply nested backup and restore files."""
    if os.name != 'nt':
        return Path(path)
    value=os.path.abspath(path)
    if value.startswith('\\\\?\\'):
        return Path(value)
    if value.startswith('\\\\'):
        return Path('\\\\?\\UNC\\'+value[2:])
    return Path('\\\\?\\'+value)


def atomic_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    with temp.open('w', encoding='utf-8') as f:
        json.dump(value, f, indent=2, ensure_ascii=False)
        f.write('\n')
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


def read_json(path: Path, default=None):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (ValueError, OSError) as exc:
        raise BackupError(f'Cannot read {path.name}; preserve it and repair from a verified recovery point.') from exc


def restrict_directory(path: Path):
    """Protect both backup roots and extracted private repository data."""
    if os.name == 'nt':
        system=Path(os.environ.get('SystemRoot',r'C:\Windows'))/'System32'
        with Runner() as runner:
            _,user,_=runner.run([system/'whoami.exe'])
            runner.run([system/'icacls.exe',path,'/inheritance:r','/grant:r',f'{user.strip()}:(OI)(CI)F'])
    else:
        path.chmod(0o700)


class Lock:
    """Kernel lock; stale files do not prevent recovery after a restart."""
    def __init__(self, path):
        self.path = Path(path)
        self.file = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open('a+b')
        self.file.seek(0)
        self.file.write(b'0')
        self.file.flush()
        self.file.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError):
            self.file.close()
            self.file = None
            raise BackupError('Another backup or maintenance command is running.')
        return self

    def __exit__(self, *args):
        if self.file:
            self.file.close()


class Runner:
    def __init__(self, lock=None):
        self.lock = lock
        self.job = None
        if os.name == 'nt':
            # Every child and grandchild dies if this supervisor exits abruptly.
            from ctypes import wintypes
            class Basic(ctypes.Structure):
                _fields_ = [('PerProcessUserTimeLimit', ctypes.c_int64), ('PerJobUserTimeLimit', ctypes.c_int64),
                            ('LimitFlags', wintypes.DWORD), ('MinimumWorkingSetSize', ctypes.c_size_t),
                            ('MaximumWorkingSetSize', ctypes.c_size_t), ('ActiveProcessLimit', wintypes.DWORD),
                            ('Affinity', ctypes.c_size_t), ('PriorityClass', wintypes.DWORD), ('SchedulingClass', wintypes.DWORD)]
            class IO(ctypes.Structure):
                _fields_ = [(n, ctypes.c_uint64) for n in ('ReadOperationCount','WriteOperationCount','OtherOperationCount','ReadTransferCount','WriteTransferCount','OtherTransferCount')]
            class Extended(ctypes.Structure):
                _fields_ = [('BasicLimitInformation', Basic), ('IoInfo', IO), ('ProcessMemoryLimit', ctypes.c_size_t),
                            ('JobMemoryLimit', ctypes.c_size_t), ('PeakProcessMemoryUsed', ctypes.c_size_t), ('PeakJobMemoryUsed', ctypes.c_size_t)]
            self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            self.kernel.CreateJobObjectW.restype = wintypes.HANDLE
            self.kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            self.kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
            self.kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            self.job = self.kernel.CreateJobObjectW(None, None)
            info = Extended()
            info.BasicLimitInformation.LimitFlags = 0x2000
            if not self.job or not self.kernel.SetInformationJobObject(self.job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                self.close()
                raise BackupError('Cannot create Windows child-process protection.')

    def close(self):
        if self.job:
            self.kernel.CloseHandle(self.job)
            self.job = None

    def run(self, args, *, cwd=None, timeout=600, allow_failure=False, env=None):
        child_env = os.environ.copy()
        child_env.update({'GIT_TERMINAL_PROMPT':'0', 'GH_PROMPT_DISABLED':'1', 'GCM_INTERACTIVE':'never'})
        if env:
            child_env.update(env)
        kwargs = {}
        if os.name == 'nt':
            kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
        else:
            kwargs['start_new_session'] = True
            if self.lock and self.lock.file:
                kwargs['pass_fds'] = (self.lock.file.fileno(),)
        p = subprocess.Popen([str(a) for a in args], cwd=cwd, env=child_env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
        try:
            if self.job and not self.kernel.AssignProcessToJobObject(self.job, int(p._handle)):
                p.kill()
                p.wait()
                raise BackupError('Cannot protect a child process; backup stopped safely.')
            out, err = p.communicate(timeout=timeout)
        except BaseException:
            if os.name == 'nt':
                subprocess.run(['taskkill','/PID',str(p.pid),'/T','/F'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                import signal
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(p.pid, signal.SIGKILL)
            p.kill()
            p.wait()
            raise
        finally:
            p.stdout.close()
            p.stderr.close()
        if p.returncode and not allow_failure:
            # Never echo remote data, command arguments, or raw credential-helper output.
            raise BackupError(f'{Path(str(args[0])).name} failed (exit {p.returncode}); check network, permissions, and credentials.')
        return p.returncode, out.decode('utf-8', errors='replace'), err.decode('utf-8', errors='replace')

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
