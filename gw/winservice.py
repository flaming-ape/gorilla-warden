# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Windows only: host Gorilla Warden as a Windows Service (installed by `gorilla-warden service install`,
which registers `<app> --windows-service --data-dir <dir>` with the Service Control Manager).

The service runs the usual supervisor (dashboard + proxy, restarted if one exits); Windows restarts the
whole service if it fails (sc.exe failure actions). Stopping the service stops the supervisor cleanly.
Needs pywin32 (requirements.txt, Windows only).
"""
import threading

import servicemanager
import win32service
import win32serviceutil

from .service import WIN_NAME, WIN_RESUME_NAME

_args: dict = {}


class GorillaWardenService(win32serviceutil.ServiceFramework):
    _svc_name_ = WIN_NAME
    _svc_display_name_ = "Gorilla Warden"

    def __init__(self, args):
        super().__init__(args)
        self.stop_event = threading.Event()

    def GetAcceptedControls(self):
        # Also told when Windows shuts down or restarts. Without this a restart killed the service's processes
        # outright: requests in flight lost their usage rows (seen on a Windows 11 VM, Oct 16). Preshutdown, not
        # shutdown: Windows waits for a preshutdown stop (the service's preshutdown timeout) instead of giving all
        # services together its few seconds of WaitToKillServiceTimeout, and a stop with a stream stuck at the
        # provider takes ~8.5 s.
        return super().GetAcceptedControls() | win32service.SERVICE_ACCEPT_PRESHUTDOWN

    def SvcOtherEx(self, control, event_type, data):
        if control == win32service.SERVICE_CONTROL_PRESHUTDOWN:
            self.SvcStop()

    def SvcStop(self):
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING, waitHint=20000)   # children get 15 s to finish
        self.stop_event.set()

    def SvcDoRun(self):
        from .app import run_service
        servicemanager.LogInfoMsg("Gorilla Warden starting")
        try:
            run_service(_args["data_dir"], self.stop_event)
        except Exception as e:      # a failure exit makes Windows apply the restart actions
            servicemanager.LogErrorMsg(f"Gorilla Warden stopped with an error: {e}")
            raise
        from .service import purge_key_if_requested
        try:
            msg = purge_key_if_requested(_args["data_dir"])
            if msg:
                servicemanager.LogInfoMsg(msg)
        except Exception as e:      # never turn a clean stop into a failure (Windows would restart us)
            servicemanager.LogErrorMsg(f"Gorilla Warden could not delete its master key: {e}")
        servicemanager.LogInfoMsg("Gorilla Warden stopped")


def dispatch(data_dir: str):
    """Called when the Service Control Manager starts the program."""
    _args["data_dir"] = data_dir
    servicemanager.Initialize()
    servicemanager.PrepareToHostSingle(GorillaWardenService)
    servicemanager.StartServiceCtrlDispatcher()


class SwitchResumeService(win32serviceutil.ServiceFramework):
    """Registered (auto start) only while an update's switch runs, with the old version's exe: at a start of Windows
    after a switch was cut off, it finishes it even if the new version never starts and the task was lost
    (gw/updater_win.py resume_at_boot). Runs once and stops."""
    _svc_name_ = WIN_RESUME_NAME
    _svc_display_name_ = "Gorilla Warden update switch"

    def SvcStop(self):
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)

    def SvcDoRun(self):
        from . import updater_win
        try:
            did = updater_win.resume_at_boot(_args["data_dir"])
        except Exception as e:      # never a failure exit: nothing to restart
            did = f"skipped ({type(e).__name__})"
        servicemanager.LogInfoMsg(f"Gorilla Warden update switch resume at start: {did}")


def dispatch_resume(data_dir: str):
    _args["data_dir"] = data_dir
    servicemanager.Initialize()
    servicemanager.PrepareToHostSingle(SwitchResumeService)
    servicemanager.StartServiceCtrlDispatcher()
