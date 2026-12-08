"""
센서 수집 모듈 (HardwareMonitor 기반) — 경량화 버전.

6개 지표를 읽어 dict로 반환한다:
  cpu_usage, cpu_temp, gpu_usage, gpu_temp, ram_usage, ssd_temp, gpu_source

부품(cpu/gpu/ram/ssd)별로 스캔된 '모든' 장치를 열거하고, 카테고리마다
표시할 장치를 1개 선택한다(기본=첫 장치, GPU 는 외장 우선, 최소 1개 선택됨).
사용자가 직접 고른 장치(선호)는 taskbar_monitor 가 config.json 으로 저장/복원한다.
선호 장치가 잠시 없으면(외장 GPU 분리 등) 다른 장치로 표시하다가, 다시
연결되면 자동으로 선호 장치로 돌아온다.

경량화 포인트:
  - 선택된 장치만 Update() 한다.
  - 센서 객체 참조를 캐싱 → 매 tick 센서 목록을 다시 훑지 않음.
  - 천천히 변하는 SSD 온도는 STORAGE_INTERVAL(기본 15초)마다만 갱신.

실행 중 재스캔(request_rescan):
  - 백그라운드 스레드에서 하드웨어를 닫고 다시 열어 장치 목록을 새로 만든다.
    (pythonnet 은 .NET 호출 중 GIL 을 놓으므로 UI 는 멈추지 않는다)
  - 스캔 중 read() 는 직전 값을 그대로 돌려준다.
  - LibreHardwareMonitor 는 하드웨어를 열 때마다 NvAPI_Initialize 만 부르고
    NvAPI_Unload 는 부르지 않는다. NVAPI 는 참조 카운트 방식이라 첫 초기화 때
    만든 GPU 목록을 계속 쓰므로, 재스캔 전에 NVAPI 를 완전히 해제해
    새로 연결/분리된 외장 GPU 가 반영되게 한다.

관리자 권한이 있어야 CPU/SSD 온도가 읽힌다.
"""

import ctypes
import logging
import threading
import time

try:
    import psutil            # HardwareMonitor 실패 시 CPU/RAM 사용량 폴백(없어도 동작)
except Exception:
    psutil = None

CATEGORIES = ("cpu", "gpu", "ram", "ssd")
KEYS = ("cpu_usage", "cpu_temp", "gpu_usage", "gpu_temp", "ram_usage", "ssd_temp")

# 루트 로거(taskbar_monitor 에서 파일 핸들러 구성)로 전파 → taskbar_monitor.log
log = logging.getLogger("sensors")

# GPU 기본 선택 우선순위(작을수록 우선): 외장(NVIDIA/AMD) > 내장(Intel)
_GPU_PRIORITY = {"nvidia": 0, "amd": 1, "intel": 2}

_NVAPI_UNLOAD_ID = 0xD22BDD7E


def _nvapi_unload_all():
    """프로세스에 로드된 NVAPI 를 참조 카운트 0 이 될 때까지 해제한다.

    다음 NvAPI_Initialize(= 다음 Computer.Open) 때 GPU 목록을 새로 만든다.
    DLL 자체는 메모리에 남으므로 LHM 이 가진 함수 포인터는 유효하다.
    반환: 성공한 Unload 횟수(-1 = NVAPI 미로드/사용 불가).
    """
    try:
        k32 = ctypes.windll.kernel32
        k32.GetModuleHandleW.restype = ctypes.c_void_p
        if not k32.GetModuleHandleW("nvapi64.dll"):
            return -1                       # NVIDIA 드라이버 미사용 → 할 일 없음
        qi = ctypes.WinDLL("nvapi64.dll").nvapi_QueryInterface
        qi.restype = ctypes.c_void_p
        qi.argtypes = [ctypes.c_uint]
        ptr = qi(_NVAPI_UNLOAD_ID)
        if not ptr:
            return -1
        unload = ctypes.CFUNCTYPE(ctypes.c_int)(ptr)
        n = 0
        while n < 64 and unload() == 0:     # 0 = NVAPI_OK, 그 외(-4 미초기화 등)면 끝
            n += 1
        return n
    except Exception:
        log.exception("NVAPI 해제 실패(무시)")
        return -1


class _Dev:
    """스캔된 장치 1개. vendor: cpu/ram/ssd 는 카테고리명, gpu 는 nvidia/amd/intel."""
    __slots__ = ("ident", "name", "hw", "vendor")

    def __init__(self, ident, name, hw, vendor):
        self.ident = ident
        self.name = name
        self.hw = hw
        self.vendor = vendor


class SensorReader:
    STORAGE_INTERVAL = 15.0   # SSD 온도 갱신 최소 간격(초)
    RETRY_INTERVAL = 30.0     # 하드웨어 초기화 실패 시 자동 재시도 간격(초)

    def __init__(self, selection=None):
        self._Computer = None              # 재스캔에서 재사용
        self.computer = None
        # 사용자가 직접 고른 장치 {category: ident}. 없으면 기본 규칙으로 선택.
        self._pref = {c: v for c, v in dict(selection or {}).items() if v}
        self._devices = {c: [] for c in CATEGORIES}
        self._chosen = {c: None for c in CATEGORIES}
        self._clear_refs()
        self._last_storage = 0.0
        self._last_retry = 0.0
        self._last = {k: None for k in KEYS}
        self._last["gpu_source"] = None

        # 하드웨어 접근 직렬화: read()/select_device() 와 백그라운드 재스캔이
        # 동시에 LHM 객체를 만지지 않게 한다.
        self._lock = threading.Lock()
        self._scan_thread = None
        self._scan_again = False           # 스캔 중 또 요청되면 끝나고 한 번 더
        self.on_scan_done = None
        self._closed = False

        try:
            from HardwareMonitor.Hardware import Computer
            self._Computer = Computer
        except Exception:
            log.exception("HardwareMonitor 로드 실패 → psutil 폴백만 사용")

        if psutil is not None:
            try:
                psutil.cpu_percent(None)   # 프라이밍(첫 호출은 0% 고정이라 버림)
            except Exception:
                pass

        # 초기화 실패해도 예외를 밖으로 던지지 않는다 → 위젯은 '--' 표시로 계속,
        # read() 가 RETRY_INTERVAL 마다 자동 재시도한다.
        if self._Computer is not None:
            self._last_retry = time.monotonic()
            try:
                self._open_and_setup()
            except Exception:
                log.exception("하드웨어 초기화 실패 → 표시 가능한 정보만 사용")
                self._safe_close()

    def _clear_refs(self):
        """센서/장치 참조를 모두 무효화(값은 '--' 로 표시됨)."""
        self._cpu_hw = self._gpu_hw = self._mem_hw = self._ssd_hw = None
        self._s_cpu_usage = self._s_cpu_temp = None
        self._s_gpu_usage = self._s_gpu_temp = None
        self._s_ram = self._s_ssd = None
        self._gpu_source = None

    def _safe_close(self):
        try:
            if self.computer is not None:
                self.computer.Close()
        except Exception:
            pass
        self.computer = None
        self._devices = {c: [] for c in CATEGORIES}
        self._chosen = {c: None for c in CATEGORIES}
        self._clear_refs()

    # ---- 하드웨어 열기 + 장치 열거 + 선택 + 센서 캐싱 ----
    def _open_and_setup(self):
        from HardwareMonitor.Hardware import HardwareType

        HT = HardwareType
        computer = self._Computer()
        computer.IsCpuEnabled = True
        computer.IsGpuEnabled = True
        computer.IsMemoryEnabled = True
        computer.IsStorageEnabled = True
        self.computer = computer           # Open 실패 시에도 _safe_close 가 닫게
        computer.Open()

        # 카테고리별로 모든 장치를 열거
        devices = {c: [] for c in CATEGORIES}
        for hw in computer.Hardware:
            ht = hw.HardwareType
            hts = str(ht)
            ident = str(hw.Identifier)
            name = str(hw.Name)
            if ht == HT.Cpu:
                devices["cpu"].append(_Dev(ident, name, hw, "cpu"))
            elif "GpuNvidia" in hts:
                devices["gpu"].append(_Dev(ident, name, hw, "nvidia"))
            elif "GpuAmd" in hts or "GpuAti" in hts:
                devices["gpu"].append(_Dev(ident, name, hw, "amd"))
            elif "GpuIntel" in hts:
                devices["gpu"].append(_Dev(ident, name, hw, "intel"))
            elif ht == HT.Memory and name == "Total Memory":
                devices["ram"].append(_Dev(ident, name, hw, "ram"))
            elif ht == HT.Storage:
                devices["ssd"].append(_Dev(ident, name, hw, "ssd"))

        # GPU 기본 선택은 외장(NVIDIA→AMD)을 우선
        devices["gpu"].sort(key=lambda d: _GPU_PRIORITY.get(d.vendor, 9))

        # 카테고리별 표시 장치: 선호 장치가 있으면 그것, 없으면 첫 장치(최소 1개).
        # 선호값(_pref)은 건드리지 않는다 → 분리됐던 선호 장치가 돌아오면 자동 복귀.
        chosen = {}
        for c in CATEGORIES:
            devs = devices[c]
            pref = self._pref.get(c)
            d = next((x for x in devs if x.ident == pref), None) if pref else None
            chosen[c] = d if d is not None else (devs[0] if devs else None)

        self._devices = devices
        self._chosen = chosen

        log.info("장치 스캔: %s", " | ".join(
            "%s=[%s]" % (c, ", ".join(d.name for d in devices[c])) for c in CATEGORIES))

        for c in CATEGORIES:
            d = chosen[c]
            if d is not None:
                try:
                    d.hw.Update()
                except Exception:
                    pass

        self._resolve_all()
        self._last_storage = time.monotonic()

    def _resolve_all(self):
        """선택된 장치에 맞춰 6개 센서 참조를 다시 캐싱한다."""
        cpu = self._chosen["cpu"]
        gpu = self._chosen["gpu"]
        ram = self._chosen["ram"]
        ssd = self._chosen["ssd"]
        self._cpu_hw = cpu.hw if cpu else None
        self._gpu_hw = gpu.hw if gpu else None
        self._mem_hw = ram.hw if ram else None
        self._ssd_hw = ssd.hw if ssd else None

        self._s_cpu_usage = self._find(self._cpu_hw, "Load", "CPU Total")
        # CPU 세대/제조사마다 센서 이름이 달라 순서대로 시도 (AMD: Tctl/Tdie)
        self._s_cpu_temp = (self._find(self._cpu_hw, "Temperature", "Core Average")
                            or self._find(self._cpu_hw, "Temperature", "CPU Package")
                            or self._find(self._cpu_hw, "Temperature", "Core (Tctl/Tdie)")
                            or self._find(self._cpu_hw, "Temperature", "Core Max"))
        self._s_ram = self._find(self._mem_hw, "Load", "Memory")
        self._s_ssd = self._find(self._ssd_hw, "Temperature", "Temperature")
        if gpu is None:
            self._s_gpu_usage = self._s_gpu_temp = None
        else:
            if gpu.vendor in ("nvidia", "amd"):
                self._s_gpu_usage = self._find(self._gpu_hw, "Load", "GPU Core")
            else:  # intel/기타 내장
                self._s_gpu_usage = self._find(self._gpu_hw, "Load", "D3D 3D")
            # 온도: 'GPU Hot Spot' 우선, 없으면 'GPU Core'(내장은 보통 없음→None)
            self._s_gpu_temp = (self._find(self._gpu_hw, "Temperature", "GPU Hot Spot")
                                or self._find(self._gpu_hw, "Temperature", "GPU Core"))
        self._gpu_source = gpu.vendor.upper() if gpu else None

    # ---- 트레이 메뉴용 공개 API ----
    def list_devices(self) -> dict:
        """{category: [(ident, name, is_selected), ...]} — 메뉴 구성용."""
        devices, chosen = self._devices, self._chosen   # 재스캔이 통째로 교체 → 스냅샷
        out = {}
        for c in CATEGORIES:
            cur = chosen.get(c)
            out[c] = [(d.ident, d.name, cur is not None and d.ident == cur.ident)
                      for d in devices.get(c, [])]
        return out

    def selection(self) -> dict:
        """{category: ident} — 사용자가 직접 고른 장치(config 저장용)."""
        return {c: self._pref.get(c) for c in CATEGORIES if self._pref.get(c)}

    def fingerprint(self) -> tuple:
        """현재 장치 구성(카테고리별 ident 목록) — 변화 감지용."""
        devices = self._devices
        return tuple(tuple(d.ident for d in devices.get(c, [])) for c in CATEGORIES)

    @property
    def scanning(self) -> bool:
        t = self._scan_thread
        return t is not None and t.is_alive()

    def select_device(self, category, ident) -> bool:
        """카테고리의 표시 장치를 ident 로 변경하고 센서 참조를 다시 캐싱."""
        if not self._lock.acquire(timeout=0.5):   # 재스캔 중이면 포기
            return False
        try:
            d = next((x for x in self._devices.get(category, []) if x.ident == ident), None)
            if d is None:
                return False
            self._chosen = dict(self._chosen, **{category: d})
            self._pref[category] = ident
            try:
                d.hw.Update()
            except Exception:
                pass
            self._last_storage = 0.0   # 새 SSD 등도 다음 read 에서 곧장 갱신되게
            self._resolve_all()
            log.info("장치 선택: %s = %s", category, d.name)
            return True
        finally:
            self._lock.release()

    # ---- 실행 중 재스캔 ----
    def request_rescan(self, on_done=None, reason=""):
        """백그라운드에서 장치를 다시 스캔한다(즉시 반환).

        on_done(changed: bool) 은 '백그라운드 스레드'에서 호출된다 → UI 갱신은
        호출 측이 PostMessage 등으로 UI 스레드에 넘겨야 한다.
        이미 스캔 중이면 끝난 뒤 한 번 더 스캔한다(그 사이 생긴 변화 반영).
        """
        if self._closed or self._Computer is None:
            return False
        if on_done is not None:
            self.on_scan_done = on_done
        self._last_retry = time.monotonic()
        if self.scanning:
            self._scan_again = True
            return True
        log.info("장치 재스캔 요청%s", " (%s)" % reason if reason else "")
        self._scan_thread = threading.Thread(
            target=self._scan_worker, name="SensorRescan", daemon=True)
        self._scan_thread.start()
        return True

    def _scan_worker(self):
        before = self.fingerprint()
        while True:
            self._scan_again = False
            t0 = time.perf_counter()
            with self._lock:
                if self._closed:
                    return
                self._safe_close()
                n = _nvapi_unload_all()
                try:
                    self._open_and_setup()
                    ok = True
                except Exception:
                    log.exception("하드웨어 재스캔 실패 → 표시 가능한 정보만 사용, 자동 재시도 예정")
                    self._safe_close()
                    ok = False
            changed = self.fingerprint() != before
            log.info("장치 재스캔 %s (%.1fs, NVAPI 해제 %d회, 변경=%s)",
                     "완료" if ok else "실패", time.perf_counter() - t0, n, changed)
            if not self._scan_again:
                break
        cb = self.on_scan_done
        if cb is not None:
            try:
                cb(changed)
            except Exception:
                log.exception("재스캔 완료 콜백 실패")

    @staticmethod
    def _find(hw, stype, name):
        if hw is None:
            return None
        for s in hw.Sensors:
            if str(s.SensorType) == stype and s.Name == name:
                return s
        return None

    @staticmethod
    def _val(s):
        # 센서가 무효화(장치 분리)됐을 때 .Value 접근이 던질 수 있어 방어
        try:
            return s.Value if s is not None else None
        except Exception:
            return None

    def _collect(self) -> dict:
        return {
            "cpu_usage": self._val(self._s_cpu_usage),
            "cpu_temp": self._val(self._s_cpu_temp),
            "gpu_usage": self._val(self._s_gpu_usage),
            "gpu_temp": self._val(self._s_gpu_temp),
            "ram_usage": self._val(self._s_ram),
            "ssd_temp": self._val(self._s_ssd),
            "gpu_source": self._gpu_source,
        }

    def _psutil_fill(self, result: dict):
        """하드웨어 센서를 못 읽을 때 psutil 로 CPU/RAM 사용량만이라도 채운다."""
        if psutil is None:
            return
        try:
            if result.get("cpu_usage") is None:
                result["cpu_usage"] = psutil.cpu_percent(None)
            if result.get("ram_usage") is None:
                result["ram_usage"] = psutil.virtual_memory().percent
        except Exception:
            pass

    def read(self) -> dict:
        # 재스캔 중이면 하드웨어를 건드리지 않고 직전 값을 그대로 쓴다
        if not self._lock.acquire(blocking=False):
            return dict(self._last)
        try:
            result, rescan_needed = self._read_locked()
        finally:
            self._lock.release()
        self._last = result
        if rescan_needed:
            self.request_rescan(reason="센서 갱신 실패/초기화 재시도")
        return result

    def _read_locked(self):
        # CPU/GPU/RAM 은 매번, SSD 는 가끔만 Update.
        # 각 Update 를 개별 try 로 감싸 하나가 실패해도 나머지는 읽는다.
        now = time.monotonic()
        rescan_needed = False

        # 초기화/재탐색이 실패한 상태면 주기적으로 자동 복구 시도
        if self.computer is None and self._Computer is not None \
                and (now - self._last_retry) >= self.RETRY_INTERVAL:
            rescan_needed = True

        if self._cpu_hw is not None:
            try:
                self._cpu_hw.Update()
            except Exception:
                pass
        if self._gpu_hw is not None:
            try:
                self._gpu_hw.Update()
            except Exception:
                # 외장 GPU 연결 해제 등 → 재스캔(비정상 종료 방지)
                rescan_needed = True
        if self._mem_hw is not None:
            try:
                self._mem_hw.Update()
            except Exception:
                pass
        if self._ssd_hw is not None and (now - self._last_storage) >= self.STORAGE_INTERVAL:
            try:
                self._ssd_hw.Update()
                self._last_storage = now
            except Exception:
                rescan_needed = True

        result = self._collect()
        self._psutil_fill(result)
        return result, rescan_needed

    def close(self):
        self._closed = True
        # 진행 중인 재스캔이 있으면 끝날 때까지 잠깐 기다린 뒤 닫는다
        if self._lock.acquire(timeout=10):
            try:
                self._safe_close()
            finally:
                self._lock.release()
