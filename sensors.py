"""
센서 수집 모듈 (HardwareMonitor 기반) — 경량화 버전.

사용자가 확정한 6개 지표를 읽어 dict로 반환한다:
  cpu_usage  : Cpu / Load / "CPU Total"
  cpu_temp   : Cpu / Temperature / "Core Average"
  gpu_usage  : GpuNvidia / Load / "GPU Core"   (없으면 GpuIntel / Load / "D3D 3D")
  gpu_temp   : GpuNvidia / Temperature / "GPU Hot Spot"  (내장 폴백 시 None → '--')
  ram_usage  : Memory(hw.Name=="Total Memory") / Load / "Memory"
  ssd_temp   : Storage / Temperature / "Temperature"
  gpu_source : "NVIDIA" | "Intel" | None

경량화 포인트:
  - 필요한 하드웨어(CPU/선택된 GPU/Total Memory/SSD)만 Update() 한다.
  - 센서 객체를 최초 1회만 찾아 참조를 캐싱 → 매번 센서 목록을 다시 훑지 않음.
  - 서브하드웨어(DIMM 등)는 쓰지 않으므로 Update() 생략.
  - 천천히 변하는 SSD 온도는 STORAGE_INTERVAL(기본 15초)마다만 갱신.

관리자 권한이 있어야 CPU/SSD 온도가 읽힌다.
"""

import time

KEYS = ("cpu_usage", "cpu_temp", "gpu_usage", "gpu_temp", "ram_usage", "ssd_temp")


class SensorReader:
    STORAGE_INTERVAL = 15.0   # SSD 온도 갱신 최소 간격(초)

    def __init__(self):
        from HardwareMonitor.Hardware import Computer, HardwareType

        HT = HardwareType
        self.computer = Computer()
        self.computer.IsCpuEnabled = True
        self.computer.IsGpuEnabled = True
        self.computer.IsMemoryEnabled = True
        self.computer.IsStorageEnabled = True
        self.computer.Open()

        # --- 사용할 하드웨어만 골라 참조 보관 ---
        self._cpu_hw = None
        self._gpu_hw = None
        self._mem_hw = None
        self._ssd_hw = None
        self._gpu_source = None
        nvidia = intel = None

        for hw in self.computer.Hardware:
            ht = hw.HardwareType
            hts = str(ht)
            if ht == HT.Cpu and self._cpu_hw is None:
                self._cpu_hw = hw
            elif "GpuNvidia" in hts and nvidia is None:
                nvidia = hw
            elif "GpuIntel" in hts and intel is None:
                intel = hw
            elif ht == HT.Memory and hw.Name == "Total Memory":
                self._mem_hw = hw
            elif ht == HT.Storage and self._ssd_hw is None:
                self._ssd_hw = hw

        # GPU: 외장(NVIDIA) 우선, 없으면 내장(Intel)
        if nvidia is not None:
            self._gpu_hw, self._gpu_source = nvidia, "NVIDIA"
        elif intel is not None:
            self._gpu_hw, self._gpu_source = intel, "Intel"

        # 첫 Update 후 센서 객체 캐싱 (값은 이후 Update마다 자동 갱신됨)
        for hw in self._active_hw():
            hw.Update()

        self._s_cpu_usage = self._find(self._cpu_hw, "Load", "CPU Total")
        self._s_cpu_temp = self._find(self._cpu_hw, "Temperature", "Core Average")
        self._s_ram = self._find(self._mem_hw, "Load", "Memory")
        self._s_ssd = self._find(self._ssd_hw, "Temperature", "Temperature")
        if self._gpu_source == "NVIDIA":
            self._s_gpu_usage = self._find(self._gpu_hw, "Load", "GPU Core")
            self._s_gpu_temp = self._find(self._gpu_hw, "Temperature", "GPU Hot Spot")
        elif self._gpu_source == "Intel":
            self._s_gpu_usage = self._find(self._gpu_hw, "Load", "D3D 3D")
            self._s_gpu_temp = None   # 내장은 온도 센서 없음
        else:
            self._s_gpu_usage = self._s_gpu_temp = None

        self._last_storage = time.monotonic()

    def _active_hw(self):
        return [hw for hw in (self._cpu_hw, self._gpu_hw, self._mem_hw, self._ssd_hw)
                if hw is not None]

    @staticmethod
    def _find(hw, stype, name):
        if hw is None:
            return None
        for s in hw.Sensors:
            if str(s.SensorType) == stype and s.Name == name:
                return s
        return None

    def read(self) -> dict:
        # CPU/GPU/RAM 은 매번, SSD 는 가끔만 Update
        now = time.monotonic()
        if self._cpu_hw is not None:
            self._cpu_hw.Update()
        if self._gpu_hw is not None:
            self._gpu_hw.Update()
        if self._mem_hw is not None:
            self._mem_hw.Update()
        if self._ssd_hw is not None and (now - self._last_storage) >= self.STORAGE_INTERVAL:
            self._ssd_hw.Update()
            self._last_storage = now

        def v(s):
            return s.Value if s is not None else None

        return {
            "cpu_usage": v(self._s_cpu_usage),
            "cpu_temp": v(self._s_cpu_temp),
            "gpu_usage": v(self._s_gpu_usage),
            "gpu_temp": v(self._s_gpu_temp),
            "ram_usage": v(self._s_ram),
            "ssd_temp": v(self._s_ssd),
            "gpu_source": self._gpu_source,
        }

    def close(self):
        try:
            self.computer.Close()
        except Exception:
            pass
