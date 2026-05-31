"""
센서 수집 모듈 (HardwareMonitor 기반) — 경량화 버전.

6개 지표를 읽어 dict로 반환한다:
  cpu_usage, cpu_temp, gpu_usage, gpu_temp, ram_usage, ssd_temp, gpu_source

부품(cpu/gpu/ram/ssd)별로 스캔된 '모든' 장치를 열거하고, 카테고리마다
표시할 장치를 1개 선택한다(기본=첫 장치, GPU 는 외장 우선, 최소 1개 선택됨).
선택값은 taskbar_monitor 가 config.json 으로 저장/복원한다.

경량화 포인트:
  - 선택된 장치만 Update() 한다.
  - 센서 객체 참조를 캐싱 → 매 tick 센서 목록을 다시 훑지 않음.
  - 천천히 변하는 SSD 온도는 STORAGE_INTERVAL(기본 15초)마다만 갱신.

핫플러그: read() 중 선택된 GPU 의 Update() 가 실패하면(외장 GPU 연결 해제 등)
  rescan() 으로 하드웨어를 다시 열어 비정상 종료를 막는다. 시작 시 없던
  외장 GPU 를 새로 잡으려면 프로세스 재시작이 필요하다(NVAPI 프로세스 캐싱).

관리자 권한이 있어야 CPU/SSD 온도가 읽힌다.
"""

import logging
import time

CATEGORIES = ("cpu", "gpu", "ram", "ssd")
KEYS = ("cpu_usage", "cpu_temp", "gpu_usage", "gpu_temp", "ram_usage", "ssd_temp")

# 루트 로거(taskbar_monitor 에서 파일 핸들러 구성)로 전파 → taskbar_monitor.log
log = logging.getLogger("sensors")

# GPU 기본 선택 우선순위(작을수록 우선): 외장(NVIDIA/AMD) > 내장(Intel)
_GPU_PRIORITY = {"nvidia": 0, "amd": 1, "intel": 2}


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

    def __init__(self, selection=None):
        from HardwareMonitor.Hardware import Computer

        self._Computer = Computer          # rescan() 에서 재사용
        self.computer = None
        self._sel = dict(selection or {})  # {category: ident} 저장된 선택
        self._open_and_setup()

    # ---- 하드웨어 열기 + 장치 열거 + 선택 + 센서 캐싱 ----
    def _open_and_setup(self):
        from HardwareMonitor.Hardware import HardwareType

        HT = HardwareType
        self.computer = self._Computer()
        self.computer.IsCpuEnabled = True
        self.computer.IsGpuEnabled = True
        self.computer.IsMemoryEnabled = True
        self.computer.IsStorageEnabled = True
        self.computer.Open()

        # 카테고리별로 모든 장치를 열거
        self._devices = {c: [] for c in CATEGORIES}
        for hw in self.computer.Hardware:
            ht = hw.HardwareType
            hts = str(ht)
            ident = str(hw.Identifier)
            name = str(hw.Name)
            if ht == HT.Cpu:
                self._devices["cpu"].append(_Dev(ident, name, hw, "cpu"))
            elif "GpuNvidia" in hts:
                self._devices["gpu"].append(_Dev(ident, name, hw, "nvidia"))
            elif "GpuAmd" in hts or "GpuAti" in hts:
                self._devices["gpu"].append(_Dev(ident, name, hw, "amd"))
            elif "GpuIntel" in hts:
                self._devices["gpu"].append(_Dev(ident, name, hw, "intel"))
            elif ht == HT.Memory and name == "Total Memory":
                self._devices["ram"].append(_Dev(ident, name, hw, "ram"))
            elif ht == HT.Storage:
                self._devices["ssd"].append(_Dev(ident, name, hw, "ssd"))

        # GPU 기본 선택은 외장(NVIDIA→AMD)을 우선
        self._devices["gpu"].sort(key=lambda d: _GPU_PRIORITY.get(d.vendor, 9))

        # 카테고리별 선택 장치 결정: 저장된 선택 우선, 없으면 첫 장치(최소 1개 선택)
        self._chosen = {}
        for c in CATEGORIES:
            devs = self._devices[c]
            d = None
            sel = self._sel.get(c)
            if sel:
                d = next((x for x in devs if x.ident == sel), None)
            if d is None and devs:
                d = devs[0]
            self._chosen[c] = d
            self._sel[c] = d.ident if d else None

        log.info("장치 스캔: %s", ", ".join(
            "%s=%d" % (c, len(self._devices[c])) for c in CATEGORIES))

        for c in CATEGORIES:
            d = self._chosen[c]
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
        self._s_cpu_temp = self._find(self._cpu_hw, "Temperature", "Core Average")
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
        out = {}
        for c in CATEGORIES:
            sel = self._sel.get(c)
            out[c] = [(d.ident, d.name, d.ident == sel) for d in self._devices[c]]
        return out

    def selection(self) -> dict:
        """{category: ident} — config 저장용."""
        return {c: self._sel.get(c) for c in CATEGORIES}

    def select_device(self, category, ident) -> bool:
        """카테고리의 표시 장치를 ident 로 변경하고 센서 참조를 다시 캐싱."""
        d = next((x for x in self._devices.get(category, []) if x.ident == ident), None)
        if d is None:
            return False
        self._chosen[category] = d
        self._sel[category] = ident
        try:
            d.hw.Update()
        except Exception:
            pass
        self._last_storage = 0.0   # 새 SSD 등도 다음 read 에서 곧장 갱신되게
        self._resolve_all()
        log.info("장치 선택: %s = %s", category, d.name)
        return True

    def rescan(self):
        """하드웨어를 다시 열어 센서 참조를 초기화(GPU 핫플러그 폴백)."""
        try:
            if self.computer is not None:
                self.computer.Close()
        except Exception:
            pass
        self._open_and_setup()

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

    def read(self) -> dict:
        # CPU/GPU/RAM 은 매번, SSD 는 가끔만 Update.
        # 각 Update 를 개별 try 로 감싸 하나가 실패해도 나머지는 읽는다.
        now = time.monotonic()
        rescan_needed = False

        if self._cpu_hw is not None:
            try:
                self._cpu_hw.Update()
            except Exception:
                pass
        if self._gpu_hw is not None:
            try:
                self._gpu_hw.Update()
            except Exception:
                # 외장 GPU 연결 해제 등 → 재탐색(비정상 종료 방지)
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

        if rescan_needed:
            try:
                self.rescan()
            except Exception:
                pass

        return result

    def close(self):
        try:
            self.computer.Close()
        except Exception:
            pass
