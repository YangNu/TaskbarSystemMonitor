"""
작업표시줄 시스템 모니터
작업표시줄 우측(시스템 트레이 아이콘 왼쪽)에 6개 지표를 임베딩해 표시한다.

  CPU 사용량/온도 · GPU 사용량/온도 · RAM 사용량 · SSD 온도

특징:
  - Windows 작업표시줄(Shell_TrayWnd)에 자식 윈도우로 임베딩(XMeters/TrafficMonitor 방식)
    * 임베딩 실패 시 화면 우하단 '항상 위' 오버레이로 폴백
  - REFRESH_SEC 초마다 갱신
  - GPU/디스크 연결·분리를 자동 감지해 실행 중에 장치 목록을 재스캔(재시작 없음)
  - CPU/SSD 온도 때문에 관리자 권한 필요 → 없으면 자동 권한 상승
  - 콘솔이 없으므로 모든 동작/오류를 taskbar_monitor.log 에 기록

사용법:
  실행            : pythonw taskbar_monitor.py        (위젯 실행)
  자동시작 등록   : python  taskbar_monitor.py --install     (로그온 시 관리자권한 자동실행)
  자동시작 해제   : python  taskbar_monitor.py --uninstall
"""

import ctypes
import json
import logging
import os
import subprocess
import sys
import threading
import time
import traceback

# ----------------------------------------------------------------------
# 설정
# ----------------------------------------------------------------------
REFRESH_SEC = 1           # 데이터 갱신 주기(초). 5~10 권장.
WIDTH = 220               # 위젯 폭(px)
TRAY_GAP = 20             # 트레이(시계) 영역과의 간격(px)
FONT_PX = 12              # 글자 크기(px)
BOTTOM_PAD = 3            # 하단 여백(px)
# 정렬 기준 x좌표(px). 값들은 이 x에 '우측 정렬'되어 세로로 줄이 맞는다.
LABEL_X = 0              # 좌측 라벨(CPU:/GPU:) 시작
USAGE_RIGHT_X = 65        # 좌측 사용량(%) 우측 끝
TEMP_RIGHT_X = 115        # 좌측 온도(°C) 우측 끝  (사용량과의 간격)
LABEL2_X = 145            # 우측 라벨(RAM:/SSD:) 시작
VALUE2_RIGHT_X = 220      # 우측 값 우측 끝
FALLBACK_HEIGHT = 40      # 작업표시줄 못 찾을 때 높이
TASK_NAME = "TaskbarSystemMonitor"

# 색상 (R, G, B) — 배경은 컬러키로 투명 처리, 라벨은 색상, 값은 흰색
COLORKEY = (0, 0, 0)           # 이 색을 투명 처리(배경). 작업표시줄이 비쳐 보임.
COL_VALUE = (240, 240, 240)    # 값(흰색)
COL_CPU = (95, 180, 255)       # CPU 라벨(하늘색)
COL_GPU = (120, 210, 120)      # GPU 라벨(초록)
COL_RAM = (195, 140, 255)      # RAM 라벨(보라)
COL_SSD = (255, 175, 70)       # SSD 라벨(주황)

# ----------------------------------------------------------------------
# 로깅
# ----------------------------------------------------------------------
FROZEN = getattr(sys, "frozen", False)
# 영구·쓰기가능 위치(로그): 실행 파일이 있는 폴더
APP_DIR = (os.path.dirname(sys.executable) if FROZEN
           else os.path.dirname(os.path.abspath(__file__)))
# 번들 리소스(아이콘) 위치: onefile 은 _MEIPASS 임시폴더에 풀림
RES_DIR = getattr(sys, "_MEIPASS", APP_DIR)
BASE_DIR = APP_DIR
LOG_PATH = os.path.join(APP_DIR, "taskbar_monitor.log")
logging.basicConfig(
    filename=LOG_PATH,
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    encoding="utf-8",
)
log = logging.getLogger("taskbar_monitor")

# 사용자 설정(표시 장치 선택 등) 저장 위치 — 실행 파일 폴더
CONFIG_PATH = os.path.join(APP_DIR, "config.json")


def load_config() -> dict:
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
            return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def save_config(cfg: dict):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        log.exception("config 저장 실패")


# ----------------------------------------------------------------------
# 관리자 권한
# ----------------------------------------------------------------------
def is_admin() -> bool:
    try:
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except Exception:
        return False


def ensure_admin() -> bool:
    """관리자 권한 확보를 시도한다.

    이미 관리자면 True. 아니면 권한 상승 재실행을 시도하고,
    성공하면 현재 프로세스는 종료(sys.exit), 실패(UAC 거부 등)하면
    False 를 반환해 비관리자 모드로 계속 동작한다(CPU/SSD 온도만 제한됨).
    """
    if is_admin():
        return True
    # frozen(exe)이면 인자만, 스크립트 실행이면 스크립트 경로 포함해 재실행
    rest = sys.argv[1:] if FROZEN else sys.argv
    params = " ".join(f'"{a}"' for a in rest)
    try:
        rc = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", sys.executable, params, None, 1)
    except Exception:
        rc = 0
    if rc and rc > 32:            # ShellExecute 성공 기준: 반환값 > 32
        log.info("관리자 권한 없음 → 권한 상승 재실행")
        sys.exit(0)
    log.warning("권한 상승 실패/거부(rc=%s) → 비관리자 모드로 계속 "
                "(CPU/SSD 온도 등 일부 값은 '--' 로 표시될 수 있음)", rc)
    return False


# ----------------------------------------------------------------------
# PawnIO 드라이버 (CPU 온도 등 MSR 센서에 필요)
# ----------------------------------------------------------------------
# LibreHardwareMonitor 0.9.5+ 는 WinRing0 대신 PawnIO 커널 드라이버를 쓴다.
# 없으면 CPU 온도 등 다수 센서가 '--' 로 표시된다.
PAWNIO_WINGET_ID = "namazso.PawnIO"
PAWNIO_SETUP_URL = ("https://github.com/namazso/PawnIO.Setup/releases/latest/"
                    "download/PawnIO_setup.exe")
_MB_YESNOCANCEL, _MB_ICONQUESTION, _MB_ICONWARNING, _MB_ICONINFO = 0x3, 0x20, 0x30, 0x40
_IDYES, _IDNO = 6, 7


def is_pawnio_installed() -> bool:
    import winreg
    key_path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\PawnIO"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path, 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY):
            return True
    except OSError:
        return False


def _install_pawnio_winget() -> bool:
    # 콘솔 창을 새로 띄워 winget 진행 상황(다운로드/설치)을 사용자에게 보여준다
    try:
        r = subprocess.run(
            ["winget", "install", "--id", PAWNIO_WINGET_ID, "-e", "--silent",
             "--accept-package-agreements", "--accept-source-agreements"],
            creationflags=subprocess.CREATE_NEW_CONSOLE, timeout=600)
        log.info("PawnIO winget 설치 rc=%s", r.returncode)
    except Exception:
        log.exception("PawnIO winget 설치 실패")
    return is_pawnio_installed()


def _install_pawnio_download() -> bool:
    """winget 이 없거나 실패하면 공식 설치 파일을 받아 설치 창을 띄운다."""
    import tempfile
    import urllib.request
    path = os.path.join(tempfile.gettempdir(), "PawnIO_setup.exe")
    try:
        urllib.request.urlretrieve(PAWNIO_SETUP_URL, path)
        subprocess.run([path], timeout=900)   # 설치 창이 닫힐 때까지 대기
    except Exception:
        log.exception("PawnIO 설치 파일 다운로드/실행 실패")
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    return is_pawnio_installed()


def ensure_pawnio(config: dict):
    """PawnIO 가 없으면 설치할지 묻고, 동의하면 설치한다.

    예 → 설치 / 아니요 → 이번만 건너뜀 / 취소 → 다시 묻지 않음(config 저장).
    실패하거나 거절해도 위젯은 계속 실행된다(CPU 온도 등만 '--').
    """
    if is_pawnio_installed() or config.get("pawnio_never_ask"):
        return
    ans = ctypes.windll.user32.MessageBoxW(
        0,
        "CPU 온도 등 일부 센서를 읽으려면 PawnIO 드라이버가 필요합니다.\n"
        "지금 설치할까요?\n\n"
        "예: 설치   /   아니요: 이번엔 건너뜀   /   취소: 다시 묻지 않음",
        "Taskbar System Monitor", _MB_YESNOCANCEL | _MB_ICONQUESTION)
    if ans == _IDNO:
        return
    if ans != _IDYES:
        config["pawnio_never_ask"] = True
        save_config(config)
        log.info("PawnIO 설치 안내: 다시 묻지 않음")
        return
    log.info("PawnIO 설치 시작")
    if _install_pawnio_winget() or _install_pawnio_download():
        log.info("PawnIO 설치 완료")
        ctypes.windll.user32.MessageBoxW(
            0, "PawnIO 설치가 완료되었습니다.", "Taskbar System Monitor", _MB_ICONINFO)
        return
    log.warning("PawnIO 설치 실패")
    ctypes.windll.user32.MessageBoxW(
        0,
        "PawnIO 설치에 실패했습니다. CPU 온도는 '--' 로 표시됩니다.\n"
        f"직접 설치: winget install {PAWNIO_WINGET_ID}\n"
        f"또는 {PAWNIO_SETUP_URL}",
        "Taskbar System Monitor", _MB_ICONWARNING)


# ----------------------------------------------------------------------
# 자동시작 등록 / 해제 (작업 스케줄러)
# ----------------------------------------------------------------------
def _pythonw_path() -> str:
    """콘솔 없는 인터프리터(pythonw.exe) 경로."""
    cand = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return cand if os.path.exists(cand) else sys.executable


_CREATE_NO_WINDOW = 0x08000000   # schtasks 실행 시 콘솔 창 깜빡임 방지(pythonw)


def _run_schtasks(args):
    return subprocess.run(["schtasks"] + args, capture_output=True, text=True,
                          creationflags=_CREATE_NO_WINDOW)


def is_autostart_installed() -> bool:
    """작업 스케줄러에 자동시작 작업이 등록돼 있는지."""
    try:
        return _run_schtasks(["/Query", "/TN", TASK_NAME]).returncode == 0
    except Exception:
        return False


def install_autostart() -> bool:
    # 주의: 여기서 ensure_admin() 을 부르면 트레이 메뉴(wndproc) 안에서
    # sys.exit 가 일어날 수 있어 CLI 경로(main)에서만 권한을 확보한다.
    # 비관리자면 schtasks 가 실패하고 False 가 반환된다(로그 기록).
    if FROZEN:
        run_cmd = f'"{sys.executable}"'                       # exe 직접 실행
    else:
        run_cmd = f'"{_pythonw_path()}" "{os.path.abspath(__file__)}"'
    r = _run_schtasks(["/Create", "/TN", TASK_NAME, "/TR", run_cmd,
                       "/SC", "ONLOGON", "/RL", "HIGHEST", "/F"])
    log.info("install schtasks rc=%s err=%s", r.returncode, r.stderr.strip())
    return r.returncode == 0


def uninstall_autostart() -> bool:
    r = _run_schtasks(["/Delete", "/TN", TASK_NAME, "/F"])
    log.info("uninstall schtasks rc=%s err=%s", r.returncode, r.stderr.strip())
    return r.returncode == 0


# ----------------------------------------------------------------------
# 위젯 (win32)
# ----------------------------------------------------------------------
import win32api
import win32con
import win32gui
from ctypes import wintypes

from sensors import CATEGORIES, SensorReader

TIMER_DATA = 1
TIMER_POS = 2
TIMER_RESCAN = 3                  # (트레이 창) 장치 변경 디바운스/재시도 타이머
TIMER_WATCH = 4                   # (트레이 창) 작업표시줄/모니터 변화 감시 타이머
WATCH_MS = 2000

# 다중 모니터: 보조 작업표시줄(Shell_SecondaryTrayWnd)에는 TrayNotifyWnd 가 없어
# UI Automation 으로 시계 등 'SystemTray.*' 버튼의 왼쪽 끝을 찾는다(백그라운드).
# 못 찾으면 작업표시줄 오른쪽 끝에서 이 폭(96 DPI 기준, 배율 적용)만큼 비운다.
SECONDARY_TRAY_FALLBACK_W = 120
TRAY_PROBE_SEC = 3.0              # 보조 작업표시줄 시계 영역 재측정 주기(초)

# 장치 연결/분리 자동 감지 → 실행 중 재스캔
RESCAN_DEBOUNCE_MS = 1500         # 연속 이벤트를 모아 한 번만 스캔
RESCAN_RETRY_MS = 4000            # 드라이버 준비가 늦어 변화가 안 잡히면 재시도 간격
RESCAN_RETRIES = 3                # 재시도 횟수(외장 GPU 드라이버 초기화 지연 대비)
_DBT_DEVICEARRIVAL = 0x8000
_DBT_DEVICEREMOVECOMPLETE = 0x8004
# 감시할 장치 인터페이스: 디스플레이 어댑터(GPU), 디스크(SSD)
_GUID_DEVINTERFACE_DISPLAY_ADAPTER = "{5B45201D-F2F2-4F3B-85BB-30FF1F953599}"
_GUID_DEVINTERFACE_DISK = "{53F56307-B6BF-11D0-94F2-00A0C91EFB8B}"

# 시스템 트레이 아이콘 / 메뉴
WM_TRAY = win32con.WM_APP + 1     # 트레이 아이콘 콜백 메시지
WM_RESCAN_DONE = win32con.WM_APP + 2   # 백그라운드 재스캔 완료 → UI 스레드로 전달
MENU_AUTOSTART = 1001
MENU_REFRESH = 1002
MENU_EXIT = 1003
DEV_CMD_BASE = 2000               # 부품별 장치 선택 메뉴 명령 ID 시작값
MON_CMD_BASE = 3000               # 표시 모니터 선택 메뉴 명령 ID 시작값
CAT_LABEL = {"cpu": "CPU", "gpu": "GPU", "ram": "RAM", "ssd": "SSD"}
TIP_TEXT = "시스템 모니터"
ICON_PATH = os.path.join(RES_DIR, "icon.ico")
VIEW_CLASS = "TaskbarSysMonView"  # 작업표시줄에 박히는 표시용 창
TRAY_CLASS = "TaskbarSysMon"      # 트레이 아이콘/메뉴/수명관리용 숨김 창

# explorer.exe 재시작 시 모든 최상위 창에 브로드캐스트되는 메시지.
# 이때 작업표시줄(부모)이 사라지며 임베딩된 위젯 창/트레이 아이콘도 함께
# 소멸하므로, 이 메시지를 받으면 위젯과 아이콘을 다시 만든다.
WM_TASKBARCREATED = win32gui.RegisterWindowMessage("TaskbarCreated")

# win32gui 일부 버전에 SetTimer/KillTimer 가 없어 user32 직접 사용
_user32 = ctypes.windll.user32
_user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p]
_user32.SetTimer.restype = ctypes.c_void_p
_user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_uint]
_user32.KillTimer.restype = wintypes.BOOL

# 라디오 체크(● 표시)용 — win32gui 에 없을 수 있어 user32 직접 사용
_MF_BYCOMMAND = 0x0000
_user32.CheckMenuRadioItem.argtypes = [
    wintypes.HMENU, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint]
_user32.CheckMenuRadioItem.restype = wintypes.BOOL


def set_timer(hwnd, timer_id, ms):
    _user32.SetTimer(hwnd, timer_id, ms, None)


def kill_timer(hwnd, timer_id):
    _user32.KillTimer(hwnd, timer_id)


# win32gui.CreateFont 가 없는 버전 대응 → gdi32.CreateFontW 직접 호출
_gdi32 = ctypes.windll.gdi32
_gdi32.CreateFontW.restype = ctypes.c_void_p
_gdi32.CreateFontW.argtypes = [
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
    wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
    wintypes.LPCWSTR,
]


def create_font(px, weight=600, face="Segoe UI"):
    return _gdi32.CreateFontW(
        -px, 0, 0, 0, weight, 0, 0, 0,
        win32con.DEFAULT_CHARSET, win32con.OUT_DEFAULT_PRECIS,
        win32con.CLIP_DEFAULT_PRECIS, win32con.CLEARTYPE_QUALITY,
        win32con.DEFAULT_PITCH, face)


# 항상 최상위로 위치/크기 지정 (작업표시줄 위에 겹치기)
_user32.SetWindowPos.argtypes = [
    wintypes.HWND, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, ctypes.c_uint,
]
_user32.SetWindowPos.restype = wintypes.BOOL
_HWND_TOPMOST = ctypes.c_void_p(-1)
_HWND_TOP = ctypes.c_void_p(0)
_SWP_NOACTIVATE = 0x0010
_SWP_SHOWWINDOW = 0x0040
_SWP_NOMOVE = 0x0002
_SWP_NOSIZE = 0x0001


def set_topmost(hwnd, x, y, w, h):
    _user32.SetWindowPos(hwnd, _HWND_TOPMOST, x, y, w, h,
                         _SWP_NOACTIVATE | _SWP_SHOWWINDOW)


def raise_to_top(hwnd):
    """형제(작업표시줄 자식들) 중 최상단으로 올림 — XAML 위에 보이게."""
    _user32.SetWindowPos(hwnd, _HWND_TOP, 0, 0, 0, 0,
                         _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE | _SWP_SHOWWINDOW)


# 중복 실행 방지: 기존 위젯 창이 있으면 닫는다
_user32.PostMessageW.argtypes = [wintypes.HWND, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
_user32.PostMessageW.restype = wintypes.BOOL

# 포그라운드 변경 감지 훅 (작업표시줄/다른 창이 앞으로 올 때 즉시 최상위 재확보)
_WINEVENT_OUTOFCONTEXT = 0x0000
_EVENT_SYSTEM_FOREGROUND = 0x0003
_WinEventProcType = ctypes.WINFUNCTYPE(
    None, ctypes.c_void_p, wintypes.DWORD, wintypes.HWND,
    wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD)
_user32.SetWinEventHook.restype = ctypes.c_void_p
_user32.SetWinEventHook.argtypes = [
    wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, _WinEventProcType,
    wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]
_user32.UnhookWinEvent.argtypes = [ctypes.c_void_p]
_user32.UnhookWinEvent.restype = wintypes.BOOL


def close_existing_instances():
    for _ in range(20):
        h = win32gui.FindWindow(TRAY_CLASS, None)
        if not h:
            break
        _user32.PostMessageW(h, win32con.WM_CLOSE, None, None)
        time.sleep(0.05)


# ----------------------------------------------------------------------
# 다중 모니터 / 작업표시줄 탐색
# ----------------------------------------------------------------------
_MONITOR_DEFAULTTONEAREST = 2
_user32.GetDpiForWindow.argtypes = [wintypes.HWND]
_user32.GetDpiForWindow.restype = ctypes.c_uint


def list_monitors():
    """[(device, (l, t, r, b), is_primary, monitor_id)] — 왼쪽→오른쪽(위→아래) 순."""
    out = []
    try:
        for hmon, _, _ in win32api.EnumDisplayMonitors():
            info = win32api.GetMonitorInfo(hmon)
            dev = info["Device"]
            out.append((dev, tuple(info["Monitor"]), bool(info["Flags"] & 1), monitor_id(dev)))
    except Exception:
        log.exception("모니터 열거 실패")
    out.sort(key=lambda m: (m[1][0], m[1][1]))
    return out


def monitor_id(dev) -> str:
    """모니터의 하드웨어 인터페이스 ID(\\\\?\\DISPLAY#GSM5CBE#...#{guid}).

    '\\\\.\\DISPLAYn' 번호는 재연결/도킹 때마다 바뀌므로 저장용으로는 이 값을 쓴다.
    """
    try:
        return str(win32api.EnumDisplayDevices(dev, 0, 1).DeviceID)   # EDD_GET_DEVICE_INTERFACE_NAME
    except Exception:
        return ""


def _model_of(mid) -> str:
    """ID 의 모델 코드 부분(예: GSM5CBE) — 포트/도크가 바뀌어도 유지된다."""
    parts = mid.split("#")
    return parts[1] if len(parts) > 2 else ""


def monitor_of(hwnd):
    try:
        return win32api.GetMonitorInfo(
            win32api.MonitorFromWindow(hwnd, _MONITOR_DEFAULTTONEAREST))["Device"]
    except Exception:
        return None


def find_taskbars():
    """{monitor device: (hwnd, is_primary_taskbar)} — 모니터별 작업표시줄 창.

    EnumWindows 는 빠른 설정/알림 패널 등이 열려 있는 동안 작업표시줄을 다른
    z-order 밴드로 옮겨 열거에서 빠뜨린다. FindWindowEx 는 그때도 찾으므로 이것을 쓴다.
    """
    bars = {}
    for cls in ("Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
        h = 0
        for _ in range(32):
            try:
                h = win32gui.FindWindowEx(0, h, cls, None)
            except Exception:
                h = 0
            if not h:
                break
            dev = monitor_of(h)
            primary = cls == "Shell_TrayWnd"
            if dev and (dev not in bars or primary):   # 같은 모니터면 주 작업표시줄 우선
                bars[dev] = (h, primary)
    return bars


def window_scale(hwnd) -> float:
    try:
        dpi = _user32.GetDpiForWindow(hwnd)
        return dpi / 96.0 if dpi else 1.0
    except Exception:
        return 1.0


_uia = None   # (AutomationElement, TreeScope, Condition, IntPtr) — 지연 로드


def probe_tray_left(taskbar_hwnd):
    """UI Automation 으로 작업표시줄의 'SystemTray.*' 버튼들 중 가장 왼쪽 x(스크린)를 구한다.

    백그라운드 스레드에서만 호출할 것(UI 스레드에서 부르면 우리 창이
    WM_GETOBJECT 에 응답하지 못해 서로 기다릴 수 있음). 실패 시 None.
    """
    global _uia
    try:
        if _uia is None:
            import clr
            k = ", Version=4.0.0.0, Culture=neutral, PublicKeyToken=31bf3856ad364e35"
            clr.AddReference("UIAutomationTypes" + k)
            clr.AddReference("UIAutomationClient" + k)
            import System
            from System.Windows.Automation import AutomationElement, Condition, TreeScope
            _uia = (AutomationElement, TreeScope, Condition, System.IntPtr)
        AutomationElement, TreeScope, Condition, IntPtr = _uia
        tl, _, tr, _ = win32gui.GetWindowRect(taskbar_hwnd)
        mid = (tl + tr) // 2
        root = AutomationElement.FromHandle(IntPtr(int(taskbar_hwnd)))
        left = None
        for e in root.FindAll(TreeScope.Descendants, Condition.TrueCondition):
            c = e.Current
            if not str(c.ClassName).startswith("SystemTray."):
                continue
            r = c.BoundingRectangle
            if r.Width <= 0 or r.Left < mid:      # 오른쪽 절반의 트레이 버튼만
                continue
            x = int(r.Left)
            left = x if left is None else min(left, x)
        return left
    except Exception:
        log.debug("트레이 영역 UIA 측정 실패", exc_info=True)
        return None


def rgb(c):
    return win32api.RGB(*c)


def pct(v):
    return "--%" if v is None else f"{v:.0f}%"


def deg(v):
    return "--°C" if v is None else f"{v:.1f}°C"


METRIC_KEYS = ("cpu_usage", "cpu_temp", "gpu_usage", "gpu_temp", "ram_usage", "ssd_temp")


class _NullReader:
    """센서 초기화가 완전히 실패했을 때의 최후 폴백 — 값 없이('--') 계속 동작."""

    def read(self):
        m = {k: None for k in METRIC_KEYS}
        m["gpu_source"] = None
        return m

    def list_devices(self):
        return {c: [] for c in CATEGORIES}

    def selection(self):
        return {}

    def select_device(self, category, ident):
        return False

    def fingerprint(self):
        return ()

    scanning = False
    on_scan_done = None

    def request_rescan(self, on_done=None, reason=""):
        return False

    def close(self):
        pass


class Widget:
    def __init__(self):
        self.config = load_config()
        # 센서 초기화가 어떤 이유로 실패해도 위젯은 '--' 표시로 계속 뜬다
        try:
            self.reader = SensorReader(selection=self.config.get("selection"))
        except Exception:
            log.exception("센서 초기화 실패 → 값 없이('--') 계속 동작")
            self.reader = _NullReader()
        # 첫 실행 등으로 선택이 확정되면 config 에 반영해 둔다
        # (초기화 실패 시 selection() 은 기존 저장값을 유지하므로 덮어써도 안전)
        try:
            sel = self.reader.selection()
            if sel:
                self.config["selection"] = sel
                save_config(self.config)
        except Exception:
            log.exception("장치 선택 저장 실패")
        self.metrics = {k: None for k in METRIC_KEYS}
        self.metrics["gpu_source"] = None
        self._dev_cmd_map = {}     # 메뉴 명령 ID → (category, ident)
        self.hwnd = None           # 표시용 창(작업표시줄 자식)
        self.tray_hwnd = None      # 트레이 아이콘/메뉴용 숨김 창
        self.tray = 0         # 붙어 있는 작업표시줄(Shell_TrayWnd / Shell_SecondaryTrayWnd)
        self.tray_primary = True   # 주 작업표시줄 여부
        self.monitor_dev = None    # 표시 중인 모니터 장치명(\\.\DISPLAYn)
        self.notify = 0       # TrayNotifyWnd (주 작업표시줄의 트레이 아이콘 영역)
        self._tray_left = None     # 보조 작업표시줄 트레이 영역 왼쪽 x(UIA 측정값)
        self._last_rebuild = 0.0
        self._stop = threading.Event()   # 백그라운드 측정 스레드 종료 신호
        self._mon_cmd_map = {}     # 메뉴 명령 ID → monitor device
        self.height = FALLBACK_HEIGHT
        self.embedded = False      # True=작업표시줄 자식, False=오버레이 폴백
        self._winevent_cb = None   # 포그라운드 훅 콜백(GC 방지용 보관)
        self._winhook = None
        self._hicon = None
        self._last_pos = None      # 마지막 배치 좌표(중복 이동 방지)
        self._dev_notify = []      # RegisterDeviceNotification 핸들
        self._auto_retries = 0     # 자동 재스캔 남은 재시도 횟수
        self._auto_fp = None       # 장치 변경 감지 시점의 장치 구성
        # 재스캔 완료(백그라운드 스레드) → 트레이 창으로 메시지 → UI 스레드에서 반영
        self.reader.on_scan_done = self._post_scan_done

    # ---- 윈도우 생성 (작업표시줄 위 항상-위 오버레이) ----
    def create(self):
        close_existing_instances()   # 중복 위젯 제거
        hinst = win32api.GetModuleHandle(None)

        # 창 클래스는 프로세스당 1회만 등록 (재생성 시 재사용)
        wc = win32gui.WNDCLASS()
        wc.lpfnWndProc = self._wndproc
        wc.lpszClassName = VIEW_CLASS
        wc.hInstance = hinst
        wc.hCursor = win32gui.LoadCursor(0, win32con.IDC_ARROW)
        wc.hbrBackground = 0
        try:
            win32gui.RegisterClass(wc)
        except win32gui.error:
            pass   # 이미 등록됨

        wc2 = win32gui.WNDCLASS()
        wc2.lpfnWndProc = self._tray_wndproc
        wc2.lpszClassName = TRAY_CLASS
        wc2.hInstance = hinst
        wc2.hCursor = win32gui.LoadCursor(0, win32con.IDC_ARROW)
        try:
            win32gui.RegisterClass(wc2)
        except win32gui.error:
            pass

        # 표시용 창(작업표시줄 임베딩 또는 오버레이 폴백)
        self._create_view(hinst)

        # 포그라운드 변경 시 즉시 최상위 재확보 (작업표시줄 클릭 깜빡임 방지)
        self._winevent_cb = _WinEventProcType(self._on_foreground)
        self._winhook = _user32.SetWinEventHook(
            _EVENT_SYSTEM_FOREGROUND, _EVENT_SYSTEM_FOREGROUND, None,
            self._winevent_cb, 0, 0, _WINEVENT_OUTOFCONTEXT)

        # 트레이 아이콘/메뉴용 숨김 창 + 아이콘 등록
        self.tray_hwnd = win32gui.CreateWindowEx(
            0, TRAY_CLASS, "SysMonTray", win32con.WS_OVERLAPPED,
            0, 0, 0, 0, 0, 0, hinst, None)   # 숨김(표시 안 함)
        self._add_tray_icon()
        self._register_device_notifications()
        set_timer(self.tray_hwnd, TIMER_WATCH, WATCH_MS)   # 모니터/작업표시줄 변화 감시
        threading.Thread(target=self._tray_probe_loop, name="TrayProbe", daemon=True).start()

        self.refresh_data()

    # ---- 장치 연결/분리 감지 ----
    def _register_device_notifications(self):
        """GPU/디스크 인터페이스 도착·제거 시 WM_DEVICECHANGE 를 받도록 등록."""
        import win32gui_struct
        for guid in (_GUID_DEVINTERFACE_DISPLAY_ADAPTER, _GUID_DEVINTERFACE_DISK):
            try:
                filt = win32gui_struct.PackDEV_BROADCAST_DEVICEINTERFACE(guid)
                h = win32gui.RegisterDeviceNotification(
                    self.tray_hwnd, filt, win32con.DEVICE_NOTIFY_WINDOW_HANDLE)
                self._dev_notify.append(h)
            except Exception:
                log.exception("장치 변경 알림 등록 실패 (%s) → 수동 새로고침만 가능", guid)

    def _on_device_change(self):
        """장치 이벤트 → 디바운스 후 백그라운드 재스캔(이벤트가 몰려도 1회)."""
        if not self._auto_retries:
            self._auto_fp = self.reader.fingerprint()
        self._auto_retries = RESCAN_RETRIES
        set_timer(self.tray_hwnd, TIMER_RESCAN, RESCAN_DEBOUNCE_MS)   # 같은 ID → 재설정

    def _post_scan_done(self, changed):
        # 백그라운드 스레드에서 호출됨 → UI 스레드로 넘긴다
        try:
            if self.tray_hwnd:
                win32gui.PostMessage(self.tray_hwnd, WM_RESCAN_DONE, 1 if changed else 0, 0)
        except Exception:
            pass

    def _on_scan_done(self):
        """(UI 스레드) 재스캔 결과 반영: 선택 저장 + 즉시 다시 그림."""
        try:
            sel = self.reader.selection()
            if sel and sel != self.config.get("selection"):
                self.config["selection"] = sel
                save_config(self.config)
        except Exception:
            log.exception("장치 선택 저장 실패")
        self.refresh_data()
        # 자동 감지였는데 아직 변화가 없으면(드라이버 준비 지연) 잠시 후 다시 스캔
        if self._auto_retries:
            if self.reader.fingerprint() == self._auto_fp:
                self._auto_retries -= 1
                if self._auto_retries:
                    set_timer(self.tray_hwnd, TIMER_RESCAN, RESCAN_RETRY_MS)
            else:
                self._auto_retries = 0

    def _target_monitor(self):
        """설정에 저장된 모니터를 현재 장치명(\\\\.\\DISPLAYn)으로 찾는다. 없으면 None.

        하드웨어 ID 일치 → 같은 모델 코드(유일할 때) → 예전 방식의 장치명 순으로 찾는다.
        """
        want_id = self.config.get("monitor_id")
        mons = list_monitors()
        if want_id:
            for dev, _, _, mid in mons:
                if mid and mid == want_id:
                    return dev
            model = _model_of(want_id)
            same = [dev for dev, _, _, mid in mons if model and _model_of(mid) == model]
            if len(same) == 1:
                return same[0]
            return None
        want = self.config.get("monitor")      # 하드웨어 ID 저장 이전 설정(호환)
        return want if any(dev == want for dev, _, _, _ in mons) else None

    def _pick_taskbar(self):
        """설정된 모니터의 작업표시줄을 고른다. 없으면 주 작업표시줄.

        반환: (taskbar hwnd 또는 0, is_primary_taskbar, monitor device)
        """
        bars = find_taskbars()
        want = self._target_monitor()
        if want and want in bars:
            h, primary = bars[want]
            return h, primary, want
        if want or self.config.get("monitor_id") or self.config.get("monitor"):
            log.info("선택한 모니터(%s)의 작업표시줄 없음 → 주 작업표시줄에 표시",
                     want or self.config.get("monitor"))
        for dev, (h, primary) in bars.items():
            if primary:
                return h, True, dev
        return 0, True, None

    def _create_view(self, hinst):
        """표시용 창을 만들고 작업표시줄에 임베딩(실패 시 오버레이 폴백)."""
        # 작업표시줄/트레이 영역 탐색 (위치 계산용)
        self.tray, self.tray_primary, self.monitor_dev = self._pick_taskbar()
        self.notify = 0
        self.height = FALLBACK_HEIGHT
        self.embedded = False
        self._last_pos = None
        self._tray_left = None      # 보조 작업표시줄: UIA 로 잰 트레이 영역 왼쪽 x(스크린)
        if self.tray:
            try:
                if self.tray_primary:
                    self.notify = win32gui.FindWindowEx(self.tray, 0, "TrayNotifyWnd", None)
                tr = win32gui.GetWindowRect(self.tray)
                self.height = max(FALLBACK_HEIGHT, tr[3] - tr[1])
            except Exception:
                log.exception("작업표시줄 정보 조회 실패 → 오버레이 폴백")
                self.notify = 0
        # 주 작업표시줄은 TrayNotifyWnd 기준, 보조는 오른쪽 끝(시계) 기준으로 배치
        can_embed = bool(self.tray) and (self.notify or not self.tray_primary)

        # 레이어드 + 비활성화 + 툴윈도우 팝업
        ex = win32con.WS_EX_TOOLWINDOW | win32con.WS_EX_NOACTIVATE | win32con.WS_EX_LAYERED
        if not can_embed:
            ex |= win32con.WS_EX_TOPMOST   # 작업표시줄 못 찾으면 오버레이 폴백
        self.hwnd = win32gui.CreateWindowEx(
            ex, VIEW_CLASS, "SysMon", win32con.WS_POPUP,
            0, 0, WIDTH, self.height, 0, 0, hinst, None)

        # 작업표시줄의 자식으로 넣고 형제 최상단으로 → XAML 위에 표시
        if can_embed:
            try:
                win32gui.SetParent(self.hwnd, self.tray)
                win32gui.SetWindowLong(
                    self.hwnd, win32con.GWL_STYLE,
                    win32con.WS_CHILD | win32con.WS_VISIBLE | win32con.WS_CLIPSIBLINGS)
                self.embedded = True
            except Exception:
                log.exception("임베딩 실패 → 오버레이 폴백")
                try:
                    win32gui.SetParent(self.hwnd, 0)
                except Exception:
                    pass
                self.embedded = False

        # 배경(COLORKEY 색)을 투명 처리 → 작업표시줄이 비쳐 보이고 글자만 표시
        win32gui.SetLayeredWindowAttributes(
            self.hwnd, rgb(COLORKEY), 0, win32con.LWA_COLORKEY)
        self.reposition()
        win32gui.ShowWindow(self.hwnd, win32con.SW_SHOWNOACTIVATE)

        if self.embedded:
            log.info("작업표시줄 자식 임베딩 (%s, %s, height=%d)", self.monitor_dev,
                     "주 작업표시줄" if self.tray_primary else "보조 작업표시줄", self.height)
        else:
            log.warning("작업표시줄 못 찾음 → 화면 우하단 오버레이 (height=%d)", self.height)

        set_timer(self.hwnd, TIMER_DATA, REFRESH_SEC * 1000)
        set_timer(self.hwnd, TIMER_POS, 500)    # 위치/최상위 재확인(센서 안 읽음 → 가벼움)

    def _rebuild_view(self):
        """표시용 창만 다시 만든다(모니터 변경/작업표시줄 재생성)."""
        try:
            if self.hwnd and win32gui.IsWindow(self.hwnd):
                win32gui.DestroyWindow(self.hwnd)
        except Exception:
            pass
        self.hwnd = None
        self._last_rebuild = time.monotonic()
        try:
            self._create_view(win32api.GetModuleHandle(None))
        except Exception:
            log.exception("위젯 창 재생성 실패")
        self.refresh_data()

    def _reattach(self):
        """explorer.exe 재시작(TaskbarCreated) 후 위젯 창/트레이 아이콘 재구성."""
        log.info("작업표시줄 재생성 감지 → 위젯/트레이 아이콘 재구성")
        self._rebuild_view()
        self._add_tray_icon()

    # ---- 작업표시줄/모니터 변화 감시 (트레이 창 타이머, 2초) ----
    def _watch_taskbars(self):
        """모니터 연결/분리, 보조 작업표시줄 생성/소멸에 맞춰 위젯을 다시 붙인다."""
        reason = None
        if not self.hwnd or not win32gui.IsWindow(self.hwnd):
            reason = "위젯 창 소멸"
        elif self.embedded and not win32gui.IsWindow(self.tray):
            reason = "작업표시줄 소멸"
        else:
            # 주의: '목록에 안 보임'만으로는 다시 붙이지 않는다. 빠른 설정 패널 등이 열려 있는
            # 동안 작업표시줄이 잠시 열거되지 않아, 그때마다 위젯이 사라졌다 나타나는 문제가 있었다.
            # 붙어 있는 작업표시줄 창이 실제로 살아 있으면 그대로 둔다.
            if self.embedded:
                cur = monitor_of(self.tray)    # DISPLAYn 재번호 대응: 장치명만 갱신
                if cur:
                    self.monitor_dev = cur
            want = self._target_monitor()
            if want and want != self.monitor_dev:
                if want in find_taskbars():
                    reason = "선택한 모니터의 작업표시줄 나타남"
            elif not self.embedded and find_taskbars() \
                    and time.monotonic() - self._last_rebuild >= 10:
                reason = "작업표시줄 나타남(오버레이 → 임베딩)"
        if reason:
            log.info("%s → 위젯 다시 배치", reason)
            self._rebuild_view()

    # ---- 보조 작업표시줄 트레이 영역 측정 (백그라운드 스레드) ----
    def _tray_probe_loop(self):
        while not self._stop.wait(TRAY_PROBE_SEC if self._tray_left is not None else 1.0):
            tray = self.tray
            if not (self.embedded and tray and not self.tray_primary):
                continue
            try:
                if not win32gui.IsWindow(tray):
                    continue
                left = probe_tray_left(tray)
                if tray == self.tray and left != self._tray_left:
                    self._tray_left = left
                    log.info("보조 작업표시줄 트레이 영역 x=%s", left)
            except Exception:
                log.debug("트레이 영역 측정 실패", exc_info=True)

    # ---- 트레이 아이콘 ----
    def _add_tray_icon(self):
        hicon = 0
        try:
            if os.path.exists(ICON_PATH):
                hicon = win32gui.LoadImage(
                    0, ICON_PATH, win32con.IMAGE_ICON, 0, 0,
                    win32con.LR_LOADFROMFILE | win32con.LR_DEFAULTSIZE)
        except Exception:
            log.exception("아이콘 로드 실패")
        if not hicon:
            try:
                hicon = win32gui.LoadIcon(0, win32con.IDI_APPLICATION)
            except Exception:
                hicon = 0
        self._hicon = hicon
        flags = win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP
        nid = (self.tray_hwnd, 0, flags, WM_TRAY, hicon, TIP_TEXT)
        try:
            win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, nid)
            log.info("트레이 아이콘 등록")
        except Exception:
            # 이미 등록돼 있으면(재구성 등) 갱신으로 대체. 그래도 실패하면
            # 아이콘만 없는 채로 위젯은 계속 동작한다.
            try:
                win32gui.Shell_NotifyIcon(win32gui.NIM_MODIFY, nid)
                log.info("트레이 아이콘 갱신")
            except Exception:
                log.exception("트레이 아이콘 등록 실패(위젯은 계속 동작)")

    def _build_device_submenus(self, menu):
        """부품(CPU/GPU/RAM/SSD)별 서브메뉴를 만들어 라디오로 장치 선택.

        명령 ID → (category, ident) 매핑을 self._dev_cmd_map 에 채운다.
        """
        self._dev_cmd_map = {}
        devices = self.reader.list_devices()
        cmd_id = DEV_CMD_BASE
        for c in CATEGORIES:
            sub = win32gui.CreatePopupMenu()
            ids, checked = [], None
            for ident, name, is_sel in devices.get(c, []):
                self._dev_cmd_map[cmd_id] = (c, ident)
                win32gui.AppendMenu(sub, win32con.MF_STRING, cmd_id, name)
                ids.append(cmd_id)
                if is_sel:
                    checked = cmd_id
                cmd_id += 1
            if not ids:
                win32gui.AppendMenu(sub, win32con.MF_STRING | win32con.MF_GRAYED,
                                    0, "(감지된 장치 없음)")
            else:
                # 최소 1개는 선택된 상태로 ● 라디오 표시
                if checked is None:
                    checked = ids[0]
                _user32.CheckMenuRadioItem(sub, ids[0], ids[-1], checked, _MF_BYCOMMAND)
            win32gui.AppendMenu(menu, win32con.MF_POPUP, sub, CAT_LABEL[c])

    def _show_tray_menu(self):
        auto = is_autostart_installed()
        menu = win32gui.CreatePopupMenu()
        win32gui.AppendMenu(
            menu, win32con.MF_STRING | (win32con.MF_CHECKED if auto else win32con.MF_UNCHECKED),
            MENU_AUTOSTART, "윈도우 시작 시 자동 실행")
        win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
        if self.reader.scanning:
            win32gui.AppendMenu(menu, win32con.MF_STRING | win32con.MF_GRAYED,
                                MENU_REFRESH, "기기 정보 새로고침 (검색 중…)")
        else:
            win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_REFRESH, "기기 정보 새로고침")
        self._build_device_submenus(menu)
        win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
        self._build_monitor_submenu(menu)
        win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
        win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_EXIT, "프로그램 종료")

        x, y = win32gui.GetCursorPos()
        win32gui.SetForegroundWindow(self.tray_hwnd)   # 메뉴가 바깥 클릭 시 닫히도록
        cmd = win32gui.TrackPopupMenu(
            menu, win32con.TPM_RIGHTBUTTON | win32con.TPM_RETURNCMD | win32con.TPM_NONOTIFY,
            x, y, 0, self.tray_hwnd, None)
        win32gui.PostMessage(self.tray_hwnd, win32con.WM_NULL, 0, 0)
        win32gui.DestroyMenu(menu)   # 서브메뉴들도 함께 정리됨

        if cmd == MENU_AUTOSTART:
            ok = uninstall_autostart() if auto else install_autostart()
            log.info("자동실행 토글 → %s (%s)", "해제" if auto else "등록", "성공" if ok else "실패")
        elif cmd == MENU_REFRESH:
            self.manual_refresh()
        elif cmd == MENU_EXIT:
            win32gui.DestroyWindow(self.tray_hwnd)     # → 정리 후 종료
        elif cmd in self._dev_cmd_map:
            self._select_device(*self._dev_cmd_map[cmd])
        elif cmd in self._mon_cmd_map:
            self._select_monitor(self._mon_cmd_map[cmd])

    def _build_monitor_submenu(self, menu):
        """'표시 모니터' 서브메뉴: 모니터별 라디오(현재 위젯이 떠 있는 모니터에 ●)."""
        self._mon_cmd_map = {}
        sub = win32gui.CreatePopupMenu()
        bars = find_taskbars()
        ids, checked = [], None
        for i, (dev, r, primary, _) in enumerate(list_monitors(), 1):
            cmd_id = MON_CMD_BASE + i
            label = "모니터 %d  —  %d×%d" % (i, r[2] - r[0], r[3] - r[1])
            if primary:
                label += "  (주 모니터)"
            if dev not in bars:
                label += "  [작업표시줄 없음]"
            win32gui.AppendMenu(sub, win32con.MF_STRING, cmd_id, label)
            self._mon_cmd_map[cmd_id] = dev
            ids.append(cmd_id)
            if dev == self.monitor_dev:
                checked = cmd_id
        if not ids:
            win32gui.AppendMenu(sub, win32con.MF_STRING | win32con.MF_GRAYED, 0,
                                "(감지된 모니터 없음)")
        elif checked is not None:
            _user32.CheckMenuRadioItem(sub, ids[0], ids[-1], checked, _MF_BYCOMMAND)
        win32gui.AppendMenu(menu, win32con.MF_POPUP, sub, "표시 모니터")

    def _select_monitor(self, dev):
        """고른 모니터의 작업표시줄로 위젯을 옮기고 config 에 저장."""
        self.config["monitor"] = dev
        self.config["monitor_id"] = monitor_id(dev)   # DISPLAYn 재번호에도 같은 모니터를 찾도록
        save_config(self.config)
        log.info("표시 모니터 선택: %s (%s)", dev, self.config["monitor_id"])
        if dev != self.monitor_dev:
            self._rebuild_view()

    def _select_device(self, category, ident):
        """라디오로 고른 장치를 적용하고 config 에 저장 후 즉시 다시 그린다."""
        if self.reader.select_device(category, ident):
            self.config["selection"] = self.reader.selection()
            save_config(self.config)
            self.refresh_data()

    def manual_refresh(self):
        """트레이 '기기 정보 새로고침' → 실행 중에 장치를 다시 스캔(재시작 없음).

        스캔은 백그라운드에서 돌고, 그동안 위젯은 직전 값을 계속 표시한다.
        끝나면 WM_RESCAN_DONE 으로 새 장치 목록/값이 즉시 반영된다.
        """
        self._auto_retries = 0
        kill_timer(self.tray_hwnd, TIMER_RESCAN)
        self.reader.request_rescan(reason="수동 새로고침")

    def _tray_wndproc(self, hwnd, msg, wparam, lparam):
        if msg == WM_TRAY:
            if lparam == win32con.WM_RBUTTONUP:        # 우클릭 → 메뉴
                try:
                    self._show_tray_menu()
                except Exception:
                    log.exception("트레이 메뉴 처리 실패")
            # 좌클릭 등은 반응 없음
            return 0
        if msg == win32con.WM_DEVICECHANGE:
            if wparam in (_DBT_DEVICEARRIVAL, _DBT_DEVICEREMOVECOMPLETE):
                log.info("장치 %s 감지 → 재스캔 예약",
                         "연결" if wparam == _DBT_DEVICEARRIVAL else "분리")
                self._on_device_change()
            return 1   # TRUE
        if msg == win32con.WM_TIMER and wparam == TIMER_WATCH:
            try:
                self._watch_taskbars()
            except Exception:
                log.exception("작업표시줄 감시 실패")
            return 0
        if msg == win32con.WM_TIMER and wparam == TIMER_RESCAN:
            kill_timer(hwnd, TIMER_RESCAN)
            self.reader.request_rescan(reason="장치 변경 감지")
            return 0
        if msg == WM_RESCAN_DONE:
            try:
                self._on_scan_done()
            except Exception:
                log.exception("재스캔 결과 반영 실패")
            return 0
        if WM_TASKBARCREATED and msg == WM_TASKBARCREATED:
            # explorer 재시작 → 임베딩된 위젯 창/트레이 아이콘이 사라졌으므로 재구성
            try:
                self._reattach()
            except Exception:
                log.exception("작업표시줄 재구성 실패")
            return 0
        if msg == win32con.WM_DESTROY:
            self._cleanup()
            win32gui.PostQuitMessage(0)
            return 0
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

    def _cleanup(self):
        try:
            win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (self.tray_hwnd, 0))
        except Exception:
            pass
        self._stop.set()
        try:
            kill_timer(self.tray_hwnd, TIMER_RESCAN)
            kill_timer(self.tray_hwnd, TIMER_WATCH)
        except Exception:
            pass
        for h in self._dev_notify:
            try:
                win32gui.UnregisterDeviceNotification(h)
            except Exception:
                pass
        self._dev_notify = []
        try:
            kill_timer(self.hwnd, TIMER_DATA)
            kill_timer(self.hwnd, TIMER_POS)
        except Exception:
            pass
        try:
            if self._winhook:
                _user32.UnhookWinEvent(self._winhook)
        except Exception:
            pass
        try:
            self.reader.close()
        except Exception:
            pass
        try:
            if self.hwnd:
                win32gui.DestroyWindow(self.hwnd)
        except Exception:
            pass

    def _on_foreground(self, hook, event, hwnd, idobj, idchild, thread, ms):
        # 다른 창/작업표시줄이 앞으로 나오면 우리 위젯을 다시 최상위로
        try:
            if hwnd != self.hwnd:
                self.reposition()
        except Exception:
            pass

    # ---- 트레이 아이콘 왼쪽에 위치시키고 최상단 유지 ----
    def reposition(self):
        try:
            if not self.hwnd or not win32gui.IsWindow(self.hwnd):
                return   # 창이 아직 없거나 파괴됨(explorer 재시작 등) → 재구성 대기
            if self.embedded and not (win32gui.IsWindow(self.tray) and (
                    not self.tray_primary or win32gui.IsWindow(self.notify))):
                return   # 작업표시줄이 사라짐 → 감시 타이머/TaskbarCreated 에서 재구성
            if self.embedded:
                # 트레이 영역 왼쪽 x(스크린): 주=TrayNotifyWnd, 보조=UIA 측정값(없으면 추정)
                tr = win32gui.GetWindowRect(self.tray)
                if self.tray_primary:
                    anchor = win32gui.GetWindowRect(self.notify)[0]
                elif self._tray_left is not None and tr[0] < self._tray_left <= tr[2]:
                    anchor = self._tray_left
                else:
                    anchor = tr[2] - int(SECONDARY_TRAY_FALLBACK_W * window_scale(self.tray))
                # 자식 좌표계(부모=작업표시줄 클라이언트) 기준으로 배치
                px, _ = win32gui.ScreenToClient(self.tray, (anchor, tr[1]))
                cl, ct, cr, cb = win32gui.GetClientRect(self.tray)
                x = px - WIDTH - TRAY_GAP
                y = (cb - ct - self.height) // 2
                # 위치가 실제로 바뀐 경우에만 이동(불필요한 재그리기/깜빡임 방지)
                if (x, y) != self._last_pos:
                    win32gui.MoveWindow(self.hwnd, x, y, WIDTH, self.height, True)
                    self._last_pos = (x, y)
                raise_to_top(self.hwnd)                              # 형제 최상단(z변경 없으면 무동작)
            else:
                # 오버레이 폴백: 선택한(없으면 주) 모니터 우하단, 항상 위
                mons = list_monitors()
                want = self._target_monitor()
                m = next((r for d, r, _, _ in mons if d == want), None) \
                    or next((r for _, r, p, _ in mons if p), None)
                if m is None:
                    m = (0, 0, win32api.GetSystemMetrics(win32con.SM_CXSCREEN),
                         win32api.GetSystemMetrics(win32con.SM_CYSCREEN))
                set_topmost(self.hwnd, m[2] - WIDTH - 220, m[3] - self.height,
                            WIDTH, self.height)
        except Exception:
            log.exception("reposition 실패")

    # ---- 데이터 갱신 ----
    def refresh_data(self):
        try:
            data = self.reader.read()
            if isinstance(data, dict):
                # update() 병합 → read 가 일부 키만 줘도 기존 키가 사라지지 않음
                self.metrics.update(data)
        except Exception:
            log.exception("센서 read 실패 → 이전 값 유지")
        try:
            # bErase=False: 배경 지우기(WM_ERASEBKGND) 생략 → 깜빡임 방지(더블버퍼로 전체 다시 그림)
            if self.hwnd and win32gui.IsWindow(self.hwnd):
                win32gui.InvalidateRect(self.hwnd, None, False)
        except Exception:
            pass

    # ---- 그리기 ----
    def _text(self, hdc, x, y, text, color, right=False):
        """텍스트를 그린다. right=True 면 x를 '우측 끝'으로 보고 우측 정렬."""
        win32gui.SetTextColor(hdc, color)
        if right:
            cx, _ = win32gui.GetTextExtentPoint32(hdc, text)
            x = x - cx
        win32gui.ExtTextOut(hdc, x, y, 0, None, text, None)

    def paint(self):
        hdc, ps = win32gui.BeginPaint(self.hwnd)
        mem_dc = mem_bmp = old_bmp = old_font = font = None
        try:
            l, t, r, b = win32gui.GetClientRect(self.hwnd)
            w, h = r - l, b - t

            # 더블버퍼링: 메모리 DC에 다 그린 뒤 한 번에 복사 → 깜빡임 제거
            mem_dc = win32gui.CreateCompatibleDC(hdc)
            mem_bmp = win32gui.CreateCompatibleBitmap(hdc, w, h)
            old_bmp = win32gui.SelectObject(mem_dc, mem_bmp)

            # 배경을 COLORKEY 색으로 채움 → 합성 시 투명 처리됨
            brush = win32gui.CreateSolidBrush(rgb(COLORKEY))
            win32gui.FillRect(mem_dc, (0, 0, w, h), brush)
            win32gui.DeleteObject(brush)

            win32gui.SetBkMode(mem_dc, win32con.TRANSPARENT)
            fpx = min(FONT_PX, max(11, h // 2 - 4))
            font = create_font(fpx, 600)
            old_font = win32gui.SelectObject(mem_dc, font)

            m = self.metrics
            val = rgb(COL_VALUE)
            cpu_c, gpu_c = rgb(COL_CPU), rgb(COL_GPU)
            ram_c, ssd_c = rgb(COL_RAM), rgb(COL_SSD)

            # 2열 × 2행. 숫자는 고정 x에 우측 정렬 → 세로로 줄이 맞음.
            # 하단 BOTTOM_PAD 만큼 비우고, 두 줄을 그 위쪽 영역에 배치.
            usable_h = h - BOTTOM_PAD
            row_h = usable_h // 2
            y0 = (row_h - fpx) // 2
            y1 = row_h + (row_h - fpx) // 2

            # 좌측: CPU/GPU = 사용량 + 온도 (없는 키/값은 '--' 표시)
            self._text(mem_dc, LABEL_X, y0, "CPU:", cpu_c)
            self._text(mem_dc, USAGE_RIGHT_X, y0, pct(m.get("cpu_usage")), val, right=True)
            self._text(mem_dc, TEMP_RIGHT_X, y0, deg(m.get("cpu_temp")), val, right=True)
            self._text(mem_dc, LABEL_X, y1, "GPU:", gpu_c)
            self._text(mem_dc, USAGE_RIGHT_X, y1, pct(m.get("gpu_usage")), val, right=True)
            self._text(mem_dc, TEMP_RIGHT_X, y1, deg(m.get("gpu_temp")), val, right=True)

            # 우측: RAM(%) / SSD(°C)
            self._text(mem_dc, LABEL2_X, y0, "RAM:", ram_c)
            self._text(mem_dc, VALUE2_RIGHT_X, y0, pct(m.get("ram_usage")), val, right=True)
            self._text(mem_dc, LABEL2_X, y1, "SSD:", ssd_c)
            self._text(mem_dc, VALUE2_RIGHT_X, y1, deg(m.get("ssd_temp")), val, right=True)

            # 완성된 화면을 한 번에 복사
            win32gui.BitBlt(hdc, 0, 0, w, h, mem_dc, 0, 0, win32con.SRCCOPY)
        except Exception:
            log.exception("paint 실패")
        finally:
            try:
                if old_font is not None:
                    win32gui.SelectObject(mem_dc, old_font)
                if font:
                    win32gui.DeleteObject(font)
                if old_bmp is not None:
                    win32gui.SelectObject(mem_dc, old_bmp)
                if mem_bmp:
                    win32gui.DeleteObject(mem_bmp)
                if mem_dc:
                    win32gui.DeleteDC(mem_dc)
            except Exception:
                pass
            win32gui.EndPaint(self.hwnd, ps)

    # ---- 표시용 창 프로시저 (수명/정리는 트레이 창이 담당) ----
    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == win32con.WM_PAINT:
            self.paint()
            return 0
        if msg == win32con.WM_ERASEBKGND:
            return 1   # 배경 지우기 안 함(더블버퍼가 전체를 그림) → 깜빡임 방지
        if msg == win32con.WM_TIMER:
            if wparam == TIMER_DATA:
                self.refresh_data()
            elif wparam == TIMER_POS:
                self.reposition()
            return 0
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

    def run(self):
        self.create()
        win32gui.PumpMessages()


def run_widget():
    ensure_admin()
    # DPI 인식(좌표 일관성)
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    log.info("위젯 시작")
    # 센서 초기화(Computer.Open) 전에 확인해야 PawnIO 가 바로 사용된다
    try:
        ensure_pawnio(load_config())
    except Exception:
        log.exception("PawnIO 확인/설치 처리 실패")
    try:
        Widget().run()
    except Exception:
        # 여기까지 오는 건 메시지 루프 수준의 복구 불가 오류뿐.
        # pythonw 는 콘솔이 없어 조용히 사라지므로 사용자에게 알려준다.
        log.critical("위젯 비정상 종료\n%s", traceback.format_exc())
        try:
            ctypes.windll.user32.MessageBoxW(
                0, f"위젯이 비정상 종료되었습니다.\n로그: {LOG_PATH}",
                "Taskbar System Monitor", 0x10)   # MB_ICONERROR
        except Exception:
            pass
        raise
    log.info("위젯 종료")


def main():
    argv = sys.argv[1:]
    if "--install" in argv:
        ensure_admin()   # 상승 성공 시 새 프로세스로 재실행됨(현재 프로세스는 종료)
        print("자동시작 등록 완료" if install_autostart() else "자동시작 등록 실패(로그 확인)")
    elif "--uninstall" in argv:
        ensure_admin()
        print("자동시작 해제 완료" if uninstall_autostart() else "자동시작 해제 실패(로그 확인)")
    else:
        run_widget()


if __name__ == "__main__":
    main()
