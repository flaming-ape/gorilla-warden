# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The Windows service is told when Windows shuts down or restarts (preshutdown) and stops as on a service stop.
Without it a restart killed its processes outright and requests in flight lost their usage rows (seen on a
Windows 11 VM, Oct 16: harness/vm_boot_windows.py --only-shutdown). pywin32 is stood in for, so this runs on
every OS; the constants are pywin32's (checked on Windows: SERVICE_ACCEPT_PRESHUTDOWN 256, control 15)."""
import importlib
import sys
import types
import unittest
from unittest import mock


def fake_pywin32():
    ws = types.ModuleType("win32service")
    ws.SERVICE_ACCEPT_STOP, ws.SERVICE_ACCEPT_SHUTDOWN, ws.SERVICE_ACCEPT_PRESHUTDOWN = 1, 4, 256
    ws.SERVICE_CONTROL_STOP, ws.SERVICE_CONTROL_SHUTDOWN, ws.SERVICE_CONTROL_PRESHUTDOWN = 1, 5, 15
    ws.SERVICE_STOP_PENDING = 3
    wu = types.ModuleType("win32serviceutil")

    class ServiceFramework:          # the parts of pywin32's class this module relies on
        def __init__(self, args):
            self.reported = []

        def GetAcceptedControls(self):
            accepted = 0
            if hasattr(self, "SvcStop"):
                accepted |= ws.SERVICE_ACCEPT_STOP
            if hasattr(self, "SvcShutdown"):
                accepted |= ws.SERVICE_ACCEPT_SHUTDOWN
            return accepted

        def ServiceCtrlHandlerEx(self, control, event_type, data):
            if control == ws.SERVICE_CONTROL_STOP:
                return self.SvcStop()
            elif control == ws.SERVICE_CONTROL_SHUTDOWN:
                return self.SvcShutdown()
            return self.SvcOtherEx(control, event_type, data)

        def SvcOtherEx(self, control, event_type, data):
            pass

        def ReportServiceStatus(self, status, waitHint=0):
            self.reported.append((status, waitHint))
    wu.ServiceFramework = ServiceFramework
    return {"win32service": ws, "win32serviceutil": wu, "servicemanager": types.ModuleType("servicemanager")}


class PreshutdownTest(unittest.TestCase):
    def setUp(self):
        mods = fake_pywin32()
        p = mock.patch.dict(sys.modules, mods)
        p.start()
        self.addCleanup(p.stop)
        sys.modules.pop("gw.winservice", None)
        self.addCleanup(sys.modules.pop, "gw.winservice", None)
        self.ws = mods["win32service"]
        self.mod = importlib.import_module("gw.winservice")

    def test_accepts_stop_and_preshutdown(self):
        svc = self.mod.GorillaWardenService(["GorillaWarden"])
        acc = svc.GetAcceptedControls()
        self.assertTrue(acc & self.ws.SERVICE_ACCEPT_STOP)
        self.assertTrue(acc & self.ws.SERVICE_ACCEPT_PRESHUTDOWN)

    def test_preshutdown_stops_as_a_service_stop_does(self):
        svc = self.mod.GorillaWardenService(["GorillaWarden"])
        svc.ServiceCtrlHandlerEx(self.ws.SERVICE_CONTROL_PRESHUTDOWN, 0, None)
        self.assertTrue(svc.stop_event.is_set())
        self.assertEqual(svc.reported, [(self.ws.SERVICE_STOP_PENDING, 20000)])

    def test_other_controls_do_not_stop(self):
        svc = self.mod.GorillaWardenService(["GorillaWarden"])
        svc.ServiceCtrlHandlerEx(4, 0, None)            # SERVICE_CONTROL_INTERROGATE
        self.assertFalse(svc.stop_event.is_set())


if __name__ == "__main__":
    unittest.main()
