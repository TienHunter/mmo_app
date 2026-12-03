from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import time
from ctypes import wintypes
from pathlib import Path

from .updater import hidden_subprocess_kwargs

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
GB = 1024 ** 3


class _FileTime(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


class _ProcessEntry32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


class _MemoryCountersEx(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


class ResourceMonitor:
    """Machine-wide load plus CPU/RAM of this app and its child processes.

    Windows-only: process tree from a Toolhelp32 snapshot, CPU from per-process
    GetProcessTimes deltas, RAM from working-set sizes. Machine CPU/RAM come
    from GetSystemTimes/GlobalMemoryStatusEx, GPU is best-effort via nvidia-smi.
    GPM's Chrome is not a child of this app, so it is not in the tool numbers.
    """

    PROCESS_ACCESS = PROCESS_QUERY_INFORMATION | PROCESS_VM_READ

    def __init__(self):
        self._kernel32 = ctypes.windll.kernel32
        self._psapi = ctypes.windll.psapi
        self._kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        self._kernel32.CreateToolhelp32Snapshot.argtypes = [
            wintypes.DWORD, wintypes.DWORD]
        self._kernel32.Process32FirstW.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
        self._kernel32.Process32NextW.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
        self._kernel32.OpenProcess.restype = wintypes.HANDLE
        self._kernel32.OpenProcess.argtypes = [
            wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self._kernel32.GetProcessTimes.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(_FileTime), ctypes.POINTER(_FileTime),
            ctypes.POINTER(_FileTime), ctypes.POINTER(_FileTime)]
        self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(_MemoryCountersEx), wintypes.DWORD]
        self._last_times: dict[int, int] = {}
        self._last_sample = 0.0
        self._last_system_times = self._system_times()
        self._gpu_checked = False
        self._gpu_available = False

    def _system_times(self) -> tuple[int, int, int]:
        idle, kernel, user = _FileTime(), _FileTime(), _FileTime()
        if not self._kernel32.GetSystemTimes(
                ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            raise OSError("GetSystemTimes thất bại")

        def qword(value: _FileTime) -> int:
            return (value.dwHighDateTime << 32) | value.dwLowDateTime

        return qword(idle), qword(kernel), qword(user)

    def system_cpu_percent(self) -> float:
        idle, kernel, user = self._system_times()
        last_idle, last_kernel, last_user = self._last_system_times
        self._last_system_times = (idle, kernel, user)
        total_delta = (kernel - last_kernel) + (user - last_user)
        if total_delta <= 0:
            return 0.0
        idle_delta = idle - last_idle
        return max(0.0, min(100.0, (total_delta - idle_delta) * 100.0 / total_delta))

    def system_memory(self) -> tuple[float, float]:
        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(_MemoryStatusEx)
        if not self._kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return 0.0, 0.0
        total = status.ullTotalPhys / GB
        return (status.ullTotalPhys - status.ullAvailPhys) / GB, total

    @staticmethod
    def disk_free_gb(path: str | Path) -> float:
        try:
            return shutil.disk_usage(path).free / GB
        except OSError:
            return -1.0

    def gpu(self) -> tuple[float, float, float] | None:
        if not self._gpu_checked:
            self._gpu_checked = True
            self._gpu_available = shutil.which("nvidia-smi") is not None
        if not self._gpu_available:
            return None
        try:
            result = subprocess.run(
                ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=3,
                **hidden_subprocess_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            self._gpu_available = False
            return None
        try:
            line = result.stdout.strip().splitlines()[0]
            percent, used, total = (part.strip()
                                    for part in line.split(",")[:3])
            return float(percent), float(used) / 1024, float(total) / 1024
        except (IndexError, ValueError):
            return None

    def _process_tree(self) -> list[int]:
        snapshot = self._kernel32.CreateToolhelp32Snapshot(
            TH32CS_SNAPPROCESS, 0)
        if not snapshot or snapshot == INVALID_HANDLE_VALUE:
            return [os.getpid()]
        entry = _ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
        pairs: list[tuple[int, int]] = []
        try:
            if not self._kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
                return [os.getpid()]
            while True:
                pairs.append(
                    (int(entry.th32ProcessID), int(entry.th32ParentProcessID)))
                if not self._kernel32.Process32NextW(
                        snapshot, ctypes.byref(entry)):
                    break
        finally:
            self._kernel32.CloseHandle(snapshot)
        children: dict[int, list[int]] = {}
        for pid, parent in pairs:
            children.setdefault(parent, []).append(pid)
        tree: list[int] = []
        pending = [os.getpid()]
        while pending:
            pid = pending.pop()
            tree.append(pid)
            pending.extend(children.get(pid, []))
        return tree

    def _process_cpu_time(self, handle) -> int | None:
        creation, exit_time, kernel = _FileTime(), _FileTime(), _FileTime()
        user = _FileTime()
        if not self._kernel32.GetProcessTimes(
                handle, ctypes.byref(creation), ctypes.byref(exit_time),
                ctypes.byref(kernel), ctypes.byref(user)):
            return None

        def qword(value: _FileTime) -> int:
            return (value.dwHighDateTime << 32) | value.dwLowDateTime

        return qword(kernel) + qword(user)

    def process_usage(self) -> tuple[float, float, int]:
        """(CPU % of the whole machine, RAM MB, process count) for the tree."""
        pids = self._process_tree()
        now = time.monotonic()
        totals: dict[int, int] = {}
        working_set = 0
        for pid in pids:
            handle = self._kernel32.OpenProcess(
                self.PROCESS_ACCESS, False, pid)
            if not handle:
                continue
            try:
                cpu_time = self._process_cpu_time(handle)
                if cpu_time is not None:
                    totals[pid] = cpu_time
                counters = _MemoryCountersEx()
                counters.cb = ctypes.sizeof(_MemoryCountersEx)
                if self._psapi.GetProcessMemoryInfo(
                        handle, ctypes.byref(counters), counters.cb):
                    working_set += int(counters.WorkingSetSize)
            finally:
                self._kernel32.CloseHandle(handle)
        elapsed = now - self._last_sample
        cpu_percent = 0.0
        if self._last_sample and elapsed > 0:
            delta = 0
            for pid, total in totals.items():
                previous = self._last_times.get(pid)
                if previous is not None and total >= previous:
                    delta += total - previous
            cores = os.cpu_count() or 1
            # 100ns ticks; Task Manager style: % of all cores.
            cpu_percent = min(
                100.0, delta / 1e7 / elapsed / cores * 100.0)
        self._last_times = totals
        self._last_sample = now
        return cpu_percent, working_set / (1024 ** 2), len(pids)
