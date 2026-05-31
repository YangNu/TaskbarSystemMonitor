"""
작업표시줄 시스템 모니터
작업표시줄 우측(시스템 트레이 아이콘 왼쪽)에 6개 지표를 임베딩해 표시한다.

  CPU 사용량/온도 · GPU 사용량/온도 · RAM 사용량 · SSD 온도

특징:
  - Windows 작업표시줄(Shell_TrayWnd)에 자식 윈도우로 임베딩(XMeters/TrafficMonitor 방식)
    * 임베딩 실패 시 화면 우하단 '항상 위' 오버레이로 폴백
  - REFRESH_SEC 초마다 갱신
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


def ensure_admin():
    if is_admin():
        return
    # frozen(exe)이면 인자만, 스크립트 실행이면 스크립트 경로 포함해 재실행
    rest = sys.argv[1:] if FROZEN else sys.argv
    params = " ".join(f'"{a}"' for a in rest)
    log.info("관리자 권한 없음 → 권한 상승 재실행")
    ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, None, 1)
    sys.exit(0)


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
    ensure_admin()
    if FROZEN:
        run_cmd = f'"{sys.executable}"'                       # exe 직접 실행
    else:
        run_cmd = f'"{_pythonw_path()}" "{os.path.abspath(__file__)}"'
    r = _run_schtasks(["/Create", "/TN", TASK_NAME, "/TR", run_cmd,
                       "/SC", "ONLOGON", "/RL", "HIGHEST", "/F"])
    log.info("install schtasks rc=%s err=%s", r.returncode, r.stderr.strip())
    return r.returncode == 0


def uninstall_autostart() -> bool:
    ensure_admin()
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

# 시스템 트레이 아이콘 / 메뉴
WM_TRAY = win32con.WM_APP + 1     # 트레이 아이콘 콜백 메시지
MENU_AUTOSTART = 1001
MENU_REFRESH = 1002
MENU_EXIT = 1003
DEV_CMD_BASE = 2000               # 부품별 장치 선택 메뉴 명령 ID 시작값
CAT_LABEL = {"cpu": "CPU", "gpu": "GPU", "ram": "RAM", "ssd": "SSD"}
TIP_TEXT = "시스템 모니터"
ICON_PATH = os.path.join(RES_DIR, "icon.ico")
VIEW_CLASS = "TaskbarSysMonView"  # 작업표시줄에 박히는 표시용 창
TRAY_CLASS = "TaskbarSysMon"      # 트레이 아이콘/메뉴/수명관리용 숨김 창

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


def rgb(c):
    return win32api.RGB(*c)


def pct(v):
    return "--%" if v is None else f"{v:.0f}%"


def deg(v):
    return "--°C" if v is None else f"{v:.1f}°C"


class Widget:
    def __init__(self):
        self.config = load_config()
        self.reader = SensorReader(selection=self.config.get("selection"))
        # 첫 실행 등으로 선택이 확정되면 config 에 반영해 둔다
        self.config["selection"] = self.reader.selection()
        save_config(self.config)
        self.metrics = {k: None for k in ("cpu_usage", "cpu_temp", "gpu_usage",
                                          "gpu_temp", "ram_usage", "ssd_temp")}
        self.metrics["gpu_source"] = None
        self._dev_cmd_map = {}     # 메뉴 명령 ID → (category, ident)
        self.hwnd = None           # 표시용 창(작업표시줄 자식)
        self.tray_hwnd = None      # 트레이 아이콘/메뉴용 숨김 창
        self.tray = 0         # Shell_TrayWnd (작업표시줄)
        self.notify = 0       # TrayNotifyWnd (트레이 아이콘 영역)
        self.height = FALLBACK_HEIGHT
        self.embedded = False      # True=작업표시줄 자식, False=오버레이 폴백
        self._winevent_cb = None   # 포그라운드 훅 콜백(GC 방지용 보관)
        self._winhook = None
        self._hicon = None
        self._last_pos = None      # 마지막 배치 좌표(중복 이동 방지)

    # ---- 윈도우 생성 (작업표시줄 위 항상-위 오버레이) ----
    def create(self):
        close_existing_instances()   # 중복 위젯 제거
        hinst = win32api.GetModuleHandle(None)
        wc = win32gui.WNDCLASS()
        wc.lpfnWndProc = self._wndproc
        wc.lpszClassName = VIEW_CLASS
        wc.hInstance = hinst
        wc.hCursor = win32gui.LoadCursor(0, win32con.IDC_ARROW)
        wc.hbrBackground = 0
        atom = win32gui.RegisterClass(wc)

        # 작업표시줄/트레이 영역 탐색 (위치 계산용)
        self.tray = win32gui.FindWindow("Shell_TrayWnd", None)
        if self.tray:
            self.notify = win32gui.FindWindowEx(self.tray, 0, "TrayNotifyWnd", None)
            tr = win32gui.GetWindowRect(self.tray)
            self.height = max(FALLBACK_HEIGHT, tr[3] - tr[1])

        # 레이어드 + 비활성화 + 툴윈도우 팝업
        ex = win32con.WS_EX_TOOLWINDOW | win32con.WS_EX_NOACTIVATE | win32con.WS_EX_LAYERED
        if not (self.tray and self.notify):
            ex |= win32con.WS_EX_TOPMOST   # 작업표시줄 못 찾으면 오버레이 폴백
        self.hwnd = win32gui.CreateWindowEx(
            ex, atom, "SysMon", win32con.WS_POPUP,
            0, 0, WIDTH, self.height, 0, 0, hinst, None)

        # 작업표시줄(Shell_TrayWnd)의 자식으로 넣고 형제 최상단으로 → XAML 위에 표시
        if self.tray and self.notify:
            win32gui.SetParent(self.hwnd, self.tray)
            win32gui.SetWindowLong(
                self.hwnd, win32con.GWL_STYLE,
                win32con.WS_CHILD | win32con.WS_VISIBLE | win32con.WS_CLIPSIBLINGS)
            self.embedded = True

        # 배경(COLORKEY 색)을 투명 처리 → 작업표시줄이 비쳐 보이고 글자만 표시
        win32gui.SetLayeredWindowAttributes(
            self.hwnd, rgb(COLORKEY), 0, win32con.LWA_COLORKEY)
        self.reposition()
        win32gui.ShowWindow(self.hwnd, win32con.SW_SHOWNOACTIVATE)

        if self.embedded:
            log.info("작업표시줄 자식 임베딩 (height=%d)", self.height)
        else:
            log.warning("작업표시줄 못 찾음 → 화면 우하단 오버레이 (height=%d)", self.height)

        set_timer(self.hwnd, TIMER_DATA, REFRESH_SEC * 1000)
        set_timer(self.hwnd, TIMER_POS, 500)    # 위치/최상위 재확인(센서 안 읽음 → 가벼움)

        # 포그라운드 변경 시 즉시 최상위 재확보 (작업표시줄 클릭 깜빡임 방지)
        self._winevent_cb = _WinEventProcType(self._on_foreground)
        self._winhook = _user32.SetWinEventHook(
            _EVENT_SYSTEM_FOREGROUND, _EVENT_SYSTEM_FOREGROUND, None,
            self._winevent_cb, 0, 0, _WINEVENT_OUTOFCONTEXT)

        # 트레이 아이콘/메뉴용 숨김 창 + 아이콘 등록
        wc2 = win32gui.WNDCLASS()
        wc2.lpfnWndProc = self._tray_wndproc
        wc2.lpszClassName = TRAY_CLASS
        wc2.hInstance = hinst
        wc2.hCursor = win32gui.LoadCursor(0, win32con.IDC_ARROW)
        atom2 = win32gui.RegisterClass(wc2)
        self.tray_hwnd = win32gui.CreateWindowEx(
            0, atom2, "SysMonTray", win32con.WS_OVERLAPPED,
            0, 0, 0, 0, 0, 0, hinst, None)   # 숨김(표시 안 함)
        self._add_tray_icon()

        self.refresh_data()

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
            hicon = win32gui.LoadIcon(0, win32con.IDI_APPLICATION)
        self._hicon = hicon
        flags = win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP
        nid = (self.tray_hwnd, 0, flags, WM_TRAY, hicon, TIP_TEXT)
        win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, nid)
        log.info("트레이 아이콘 등록")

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
        win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_REFRESH, "기기 정보 새로고침")
        self._build_device_submenus(menu)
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

    def _select_device(self, category, ident):
        """라디오로 고른 장치를 적용하고 config 에 저장 후 즉시 다시 그린다."""
        if self.reader.select_device(category, ident):
            self.config["selection"] = self.reader.selection()
            save_config(self.config)
            self.refresh_data()

    def manual_refresh(self):
        """트레이 '기기 정보 새로고침' → 프로그램을 재시작해 기기를 다시 인식.

        NVIDIA 센서(NVAPI)는 GPU 목록을 '프로세스 단위'로 한 번만
        초기화/캐싱한다. 그래서 시작 시 없던 외장 GPU 는 같은 프로세스
        안에서 Computer 를 다시 열어도(rescan) 잡히지 않는다.
        → 새 프로세스로 재시작하면 현재 연결된 기기(외장 GPU 포함)를
          처음부터 다시 인식한다. 새 인스턴스가 기동되며
          close_existing_instances() 로 현재(구) 인스턴스를 닫는다.
        """
        if FROZEN:
            args = [sys.executable]                       # exe 직접 재실행
        else:
            args = [_pythonw_path(), os.path.abspath(__file__)]
        try:
            # 이미 관리자 권한이므로 requireAdministrator exe 도 UAC 없이 실행됨.
            subprocess.Popen(args, creationflags=_CREATE_NO_WINDOW, close_fds=True)
            log.info("기기 정보 새로고침 → 재시작 (%s)", args[0])
        except Exception:
            log.exception("기기 정보 새로고침(재시작) 실패")

    def _tray_wndproc(self, hwnd, msg, wparam, lparam):
        if msg == WM_TRAY:
            if lparam == win32con.WM_RBUTTONUP:        # 우클릭 → 메뉴
                self._show_tray_menu()
            # 좌클릭 등은 반응 없음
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
            if self.embedded:
                # 자식 좌표계(부모=Shell_TrayWnd 클라이언트) 기준으로 배치
                nr = win32gui.GetWindowRect(self.notify)            # 트레이 영역(스크린)
                px, _ = win32gui.ScreenToClient(self.tray, (nr[0], nr[1]))
                cl, ct, cr, cb = win32gui.GetClientRect(self.tray)
                x = px - WIDTH - TRAY_GAP
                y = (cb - ct - self.height) // 2
                # 위치가 실제로 바뀐 경우에만 이동(불필요한 재그리기/깜빡임 방지)
                if (x, y) != self._last_pos:
                    win32gui.MoveWindow(self.hwnd, x, y, WIDTH, self.height, True)
                    self._last_pos = (x, y)
                raise_to_top(self.hwnd)                              # 형제 최상단(z변경 없으면 무동작)
            else:
                # 오버레이 폴백: 화면 우하단, 항상 위
                sw = win32api.GetSystemMetrics(win32con.SM_CXSCREEN)
                sh = win32api.GetSystemMetrics(win32con.SM_CYSCREEN)
                set_topmost(self.hwnd, sw - WIDTH - 220, sh - self.height, WIDTH, self.height)
        except Exception:
            log.exception("reposition 실패")

    # ---- 데이터 갱신 ----
    def refresh_data(self):
        try:
            self.metrics = self.reader.read()
        except Exception:
            log.exception("센서 read 실패")
        try:
            # bErase=False: 배경 지우기(WM_ERASEBKGND) 생략 → 깜빡임 방지(더블버퍼로 전체 다시 그림)
            win32gui.InvalidateRect(self.hwnd, None, False)
        except Exception:
            pass

    # ---- 그리기 ----
    def _draw_cell(self, hdc, x, y, parts):
        # (구) 사용 안 함
        x0 = x
        for text, color in parts:
            win32gui.SetTextColor(hdc, color)
            win32gui.ExtTextOut(hdc, x0, y, 0, None, text, None)
            cx, _ = win32gui.GetTextExtentPoint32(hdc, text)
            x0 += cx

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

            # 좌측: CPU/GPU = 사용량 + 온도
            self._text(mem_dc, LABEL_X, y0, "CPU:", cpu_c)
            self._text(mem_dc, USAGE_RIGHT_X, y0, pct(m["cpu_usage"]), val, right=True)
            self._text(mem_dc, TEMP_RIGHT_X, y0, deg(m["cpu_temp"]), val, right=True)
            self._text(mem_dc, LABEL_X, y1, "GPU:", gpu_c)
            self._text(mem_dc, USAGE_RIGHT_X, y1, pct(m["gpu_usage"]), val, right=True)
            self._text(mem_dc, TEMP_RIGHT_X, y1, deg(m["gpu_temp"]), val, right=True)

            # 우측: RAM(%) / SSD(°C)
            self._text(mem_dc, LABEL2_X, y0, "RAM:", ram_c)
            self._text(mem_dc, VALUE2_RIGHT_X, y0, pct(m["ram_usage"]), val, right=True)
            self._text(mem_dc, LABEL2_X, y1, "SSD:", ssd_c)
            self._text(mem_dc, VALUE2_RIGHT_X, y1, deg(m["ssd_temp"]), val, right=True)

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
    try:
        Widget().run()
    except Exception:
        log.critical("위젯 비정상 종료\n%s", traceback.format_exc())
        raise
    log.info("위젯 종료")


def main():
    argv = sys.argv[1:]
    if "--install" in argv:
        print("자동시작 등록 완료" if install_autostart() else "자동시작 등록 실패(로그 확인)")
    elif "--uninstall" in argv:
        print("자동시작 해제 완료" if uninstall_autostart() else "자동시작 해제 실패(로그 확인)")
    else:
        run_widget()


if __name__ == "__main__":
    main()
