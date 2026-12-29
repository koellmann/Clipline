"""Starts a job on a desktop of its own, so that no window of the editor can appear on the person's screen."""
import ctypes
from ctypes import wintypes
import msvcrt
import os
import subprocess

DESKTOP = 'ClipLineAgent'
BREAKAWAY = 0x01000000
ACCESS_DENIED = 5


class Security(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('descriptor', ctypes.c_void_p), ('inherit', wintypes.BOOL)]


class Startup(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('reserved', wintypes.LPWSTR), ('desktop', wintypes.LPWSTR), ('title', wintypes.LPWSTR),
                *((name, wintypes.DWORD) for name in ('x', 'y', 'width', 'height', 'columns', 'rows', 'fill', 'flags')),
                ('show', wintypes.WORD), ('extra', wintypes.WORD), ('extra_bytes', ctypes.c_void_p),
                ('stdin', wintypes.HANDLE), ('stdout', wintypes.HANDLE), ('stderr', wintypes.HANDLE)]


class Started(ctypes.Structure):
    _fields_ = [('process', wintypes.HANDLE), ('thread', wintypes.HANDLE), ('pid', wintypes.DWORD), ('tid', wintypes.DWORD)]


def start(command, log):
    """Start ``command`` and return its process id. It outlives this process where the caller's job object allows that."""
    kernel, user = ctypes.WinDLL('kernel32', use_last_error=True), ctypes.WinDLL('user32', use_last_error=True)
    kernel.CreateProcessW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p,
        wintypes.LPCWSTR, ctypes.POINTER(Startup), ctypes.POINTER(Started)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.GetStdHandle.restype = wintypes.HANDLE
    kernel.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    for number in (-10, -11, -12):  # A job that kept the caller's own pipes would hold its reader after this process ends.
        kernel.SetHandleInformation(kernel.GetStdHandle(wintypes.DWORD(number)), 1, 0)
    user.CreateDesktopW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                    ctypes.POINTER(Security)]
    user.CreateDesktopW.restype = wintypes.HANDLE
    user.CloseDesktop.argtypes = [wintypes.HANDLE]
    # The child inherits the handle, because a desktop ends with its last handle and this process can end first.
    security = Security(ctypes.sizeof(Security), None, True)
    desktop = user.CreateDesktopW(DESKTOP, None, None, 0, 0x10000000, ctypes.byref(security))
    if not desktop:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        with open(os.devnull, 'rb') as nothing:
            handles = [msvcrt.get_osfhandle(stream.fileno()) for stream in (nothing, log)]
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            startup = Startup(size=ctypes.sizeof(Startup), desktop=DESKTOP, flags=subprocess.STARTF_USESTDHANDLES,
                              stdin=handles[0], stdout=handles[1], stderr=handles[1])
            started = Started()
            for extra in (BREAKAWAY, 0):
                line = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
                if kernel.CreateProcessW(None, line, None, None, True, subprocess.CREATE_NO_WINDOW | extra, None, None,
                                         ctypes.byref(startup), ctypes.byref(started)):
                    kernel.CloseHandle(started.thread)
                    kernel.CloseHandle(started.process)
                    return started.pid
                if ctypes.get_last_error() != ACCESS_DENIED:
                    break
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        user.CloseDesktop(desktop)
