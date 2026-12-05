"""PocketDesk unlock service for Windows (optional).

Normal programs can't see or control the Windows lock screen, sign-in screen or
UAC prompts. This service runs as SYSTEM and starts PocketDesk inside your
session with SYSTEM rights (the same approach VNC/RustDesk use), so you can
unlock your PC and approve admin prompts from your phone.

Install (in an Administrator terminal, from the host folder):
    pip install pywin32
    python winservice.py --startup auto install
    python winservice.py start
Remove:
    python winservice.py stop
    python winservice.py remove

Remove the normal at-sign-in task first so two copies don't fight over the port:
    schtasks /delete /tn PocketDesk /f
"""
import os
import sys
import time

import servicemanager
import win32con
import win32event
import win32process
import win32profile
import win32security
import win32service
import win32serviceutil
import win32ts

HERE = os.path.dirname(os.path.abspath(__file__))


def _python():
    exe = sys.executable
    # When hosted by pythonservice.exe, find the real interpreter next to it
    if os.path.basename(exe).lower().startswith("pythonservice"):
        exe = os.path.join(sys.exec_prefix, "python.exe")
    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return pyw if os.path.exists(pyw) else exe


class PocketDeskService(win32serviceutil.ServiceFramework):
    _svc_name_ = "PocketDesk"
    _svc_display_name_ = "PocketDesk remote desktop (unlock support)"
    _svc_description_ = "Runs PocketDesk in the signed-in session, including the lock and sign-in screens."

    def __init__(self, args):
        super().__init__(args)
        self.stop_event = win32event.CreateEvent(None, 0, 0, None)
        self.proc = None
        self.session = None

    def SvcStop(self):
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        win32event.SetEvent(self.stop_event)

    def _kill(self):
        if self.proc:
            try:
                win32process.TerminateProcess(self.proc, 0)
            except Exception:
                pass
            self.proc = None

    def _launch(self, session):
        # Duplicate our SYSTEM token and move it into the user's session
        token = win32security.OpenProcessToken(win32process.GetCurrentProcess(), win32con.MAXIMUM_ALLOWED)
        dup = win32security.DuplicateTokenEx(token, win32security.SecurityImpersonation, win32con.MAXIMUM_ALLOWED,
                                             win32security.TokenPrimary)
        win32security.SetTokenInformation(dup, win32security.TokenSessionId, session)
        si = win32process.STARTUPINFO()
        si.lpDesktop = "winsta0\\default"
        env = win32profile.CreateEnvironmentBlock(dup, False)
        cmd = '"%s" "%s" --system-agent' % (_python(), os.path.join(HERE, "server.py"))
        hproc, hthread, _, _ = win32process.CreateProcessAsUser(
            dup, None, cmd, None, None, False,
            win32con.CREATE_NO_WINDOW | win32con.CREATE_UNICODE_ENVIRONMENT, env, HERE, si)
        hthread.Close()
        self.proc, self.session = hproc, session
        servicemanager.LogInfoMsg("PocketDesk agent started in session %d" % session)

    def SvcDoRun(self):
        servicemanager.LogInfoMsg("PocketDesk service starting")
        while True:
            if win32event.WaitForSingleObject(self.stop_event, 2000) == win32event.WAIT_OBJECT_0:
                break
            try:
                session = win32ts.WTSGetActiveConsoleSessionId()
                if session == 0xFFFFFFFF:
                    continue  # console is switching sessions
                alive = self.proc and win32process.GetExitCodeProcess(self.proc) == 259  # STILL_ACTIVE
                if session != self.session or not alive:
                    self._kill()
                    time.sleep(0.5)
                    self._launch(session)
            except Exception as e:
                servicemanager.LogErrorMsg("PocketDesk service: %s" % e)
                time.sleep(5)
        self._kill()


if __name__ == "__main__":
    if len(sys.argv) == 1:
        servicemanager.Initialize()
        servicemanager.PrepareToHostSingle(PocketDeskService)
        servicemanager.StartServiceCtrlDispatcher()
    else:
        win32serviceutil.HandleCommandLine(PocketDeskService)
