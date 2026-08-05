"""
Windows Job Object that kills every child process (retoc.exe, repak.exe,
vgmstream-cli.exe) the instant this process itself dies -- by any means:
a clean quit, right-clicking the taskbar icon and choosing Close, Task
Manager's End Task, or a hard crash. This has to be enforced by Windows
itself because on a hard kill, none of our own Python cleanup code gets a
chance to run at all -- without this, a force-closed app can leave
in-flight extraction subprocesses running in the background indefinitely.

Child processes become job members automatically as long as they aren't
launched with CREATE_BREAKAWAY_FROM_JOB (subprocess.run doesn't set that),
and Windows 8+ allows nested jobs, so this still works even if the
launching environment (a debugger, VS Code, Windows Terminal) already put
us in a job of its own.

No-op on non-Windows platforms.
"""
import os
import ctypes
import ctypes.wintypes as wintypes

from applog import logger

_job_handle = None  # kept alive for the process's lifetime -- see enable_kill_on_close


def enable_kill_on_close():
    """Call once, early at startup, before any subprocess is spawned."""
    global _job_handle
    if os.name != 'nt' or _job_handle is not None:
        return

    JobObjectExtendedLimitInformation = 9
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ('PerProcessUserTimeLimit', ctypes.c_int64),
            ('PerJobUserTimeLimit', ctypes.c_int64),
            ('LimitFlags', ctypes.c_uint32),
            ('MinimumWorkingSetSize', ctypes.c_size_t),
            ('MaximumWorkingSetSize', ctypes.c_size_t),
            ('ActiveProcessLimit', ctypes.c_uint32),
            ('Affinity', ctypes.c_size_t),
            ('PriorityClass', ctypes.c_uint32),
            ('SchedulingClass', ctypes.c_uint32),
        ]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ('ReadOperationCount', ctypes.c_uint64),
            ('WriteOperationCount', ctypes.c_uint64),
            ('OtherOperationCount', ctypes.c_uint64),
            ('ReadTransferCount', ctypes.c_uint64),
            ('WriteTransferCount', ctypes.c_uint64),
            ('OtherTransferCount', ctypes.c_uint64),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ('BasicLimitInformation', JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ('IoInfo', IO_COUNTERS),
            ('ProcessMemoryLimit', ctypes.c_size_t),
            ('JobMemoryLimit', ctypes.c_size_t),
            ('PeakProcessMemoryUsed', ctypes.c_size_t),
            ('PeakJobMemoryUsed', ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)

    # ctypes' default restype (c_int, 32-bit signed) truncates the 64-bit
    # HANDLE values these return on Win64, which silently corrupts them
    # (e.g. AssignProcessToJobObject then fails with ERROR_INVALID_HANDLE)
    # -- these prototypes have to be explicit.
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        logger.warning(
            f'CreateJobObjectW failed (err={ctypes.get_last_error()}) -- child '
            'processes will NOT be auto-killed if this app is force-closed')
        return

    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel32.SetInformationJobObject(
            job, JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)):
        logger.warning(f'SetInformationJobObject failed (err={ctypes.get_last_error()})')
        kernel32.CloseHandle(job)
        return

    if not kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess()):
        logger.warning(
            f'AssignProcessToJobObject failed (err={ctypes.get_last_error()}) -- '
            'likely already in a job that disallows nesting; child cleanup on '
            'force-close is not guaranteed this run')
        kernel32.CloseHandle(job)
        return

    _job_handle = job
    logger.info('Job Object active: child processes will be killed if this app dies by any means')
