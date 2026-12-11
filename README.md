# 작업표시줄 시스템 모니터

작업표시줄 우측(트레이 아이콘 왼쪽)에 6개 지표를 표시합니다.
**CPU 사용량/온도 · GPU 사용량/온도 · RAM 사용량 · SSD 온도**

Windows 작업표시줄(`Shell_TrayWnd`)에 자식 윈도우로 임베딩하며, 임베딩에 실패하면 화면 우하단 '항상 위' 오버레이로 폴백합니다.

## 구성 파일
| 파일 | 설명 |
|------|------|
| `taskbar_monitor.py` | 본 프로그램(작업표시줄 임베딩 위젯, 트레이 메뉴, 자동시작 등록/해제, PawnIO 설치 안내) |
| `sensors.py` | HardwareMonitor 기반 센서 수집(부품별 장치 선택, 실행 중 백그라운드 재스캔, 외장/내장 GPU 폴백, psutil 폴백) |
| `requirements.txt` | 실행·빌드 의존성 목록 (Windows 전용) |
| `build.bat` | PyInstaller 단일 exe 빌드 스크립트 |
| `icon.ico` | 트레이/실행 파일 아이콘 |

## 설치 (Windows 전용)
가상환경 파이썬으로 의존성을 설치합니다. (WSL/리눅스 파이썬에서는 `pywin32`가 없어 실패함)
```
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```
| 패키지 | 용도 |
|--------|------|
| `HardwareMonitor` | LibreHardwareMonitorLib 0.9.6 래퍼(센서) |
| `pythonnet` | .NET 라이브러리 로딩 |
| `pywin32` | 작업표시줄/트레이/윈도우 API |
| `psutil` | 센서 실패 시 CPU/RAM 사용량 폴백 |
| `pyinstaller` (6.9+) | exe 빌드용 |

### PawnIO 드라이버 (CPU 온도에 필요)
LibreHardwareMonitor 0.9.5+ 는 CPU 온도 등 MSR 센서를 읽을 때 **PawnIO** 커널 드라이버를 사용합니다.
설치돼 있지 않으면 CPU 온도가 `--°C` 로 표시됩니다.

- 위젯 실행 시 PawnIO 가 없으면 설치 여부를 묻습니다.
  - **예**: winget 으로 설치(진행 콘솔 표시) → 실패 시 공식 설치 파일을 받아 실행
  - **아니요**: 이번 실행만 건너뜀
  - **취소**: 다시 묻지 않음 (`config.json` 의 `"pawnio_never_ask": true` 를 지우면 다시 물어봄)
- 수동 설치: `winget install namazso.PawnIO`

## 실행
```
# 위젯 실행 (콘솔 없이, 관리자 권한 자동 요청)
.venv\Scripts\pythonw.exe taskbar_monitor.py

# 처음 디버깅할 땐 콘솔이 보이는 python 으로도 가능
.venv\Scripts\python.exe taskbar_monitor.py
```

## 부팅 시 자동 실행 등록 / 해제
관리자 권한으로 로그온 시 자동 실행되도록 **작업 스케줄러**에 등록합니다(UAC 창 없이 실행됨).
```
.venv\Scripts\python.exe taskbar_monitor.py --install     # 등록
.venv\Scripts\python.exe taskbar_monitor.py --uninstall   # 해제
```
트레이 메뉴의 "윈도우 시작 시 자동 실행" 항목으로도 토글할 수 있습니다.

## 단일 exe 빌드
PyInstaller 로 `dist\TaskbarSystemMonitor.exe`(onefile, windowed, UAC 관리자 요청)를 생성합니다.
```
build.bat
```
- `build.bat` 은 `.venv` 의 파이썬을 사용합니다. PyInstaller 는 `requirements.txt` 로 함께 설치됩니다.

## 트레이 메뉴 (아이콘 우클릭)
- **CPU / GPU / RAM / SSD**: 부품별로 표시할 장치 선택 (선택은 `config.json` 에 저장)
- **표시 모니터**: 위젯을 띄울 모니터의 작업표시줄 선택 (선택은 `config.json` 의 `"monitor_id"` 에 모니터 하드웨어 ID 로 저장 →
  재연결/도킹으로 `\\.\DISPLAYn` 번호가 바뀌어도 같은 모니터를 찾음)
- **윈도우 시작 시 자동 실행**: 로그온 시 자동 실행 등록/해제
- **기기 정보 새로고침**: 실행 중에 장치를 다시 스캔해 바로 반영(재시작 없음). 장치 연결/분리는 자동 감지되므로 보통은 누를 필요가 없습니다.
- **프로그램 종료**

## 동작 메모
- CPU·SSD 온도는 관리자 권한이 필요해, 위젯 실행 시 자동으로 권한 상승합니다. CPU 온도는 추가로 PawnIO 가 필요합니다.
- CPU 온도 센서는 `Core Average` → `CPU Package` → `Core (Tctl/Tdie)` → `Core Max` 순으로 찾습니다(세대/제조사별 이름 차이).
- 데이터는 `REFRESH_SEC`(기본 1초)마다 갱신됩니다. SSD 온도는 `STORAGE_INTERVAL`(기본 15초)마다만 읽습니다. 둘 다 파일 상단 상수에서 조절.
- GPU 는 외장(NVIDIA → AMD) 우선, 없으면 내장(Intel)으로 폴백하며 내장은 온도 센서가 없어 `--` 로 표시됩니다.
- **장치 핫플러그**: GPU(디스플레이 어댑터)·디스크 연결/분리를 `WM_DEVICECHANGE` 로 감지해 1.5초 뒤 백그라운드에서 재스캔합니다.
  드라이버 준비가 늦어 변화가 안 잡히면 4초 간격으로 최대 2번 더 시도합니다. 스캔 중에도 위젯은 직전 값을 계속 표시합니다.
  - 재스캔 전 NVAPI 를 완전히 해제(`NvAPI_Unload`)해, 실행 중 새로 연결한 NVIDIA GPU 도 인식합니다.
  - 메뉴에서 직접 고른 장치는 잠시 분리돼도 선택이 유지되고, 다시 연결되면 자동으로 그 장치로 돌아옵니다.
- 센서 초기화에 실패해도 위젯은 `--` 로 표시하며 계속 동작하고, 주기적으로 재시도합니다(CPU/RAM 사용량은 psutil 로 폴백).
- explorer.exe 가 재시작되면 위젯과 트레이 아이콘을 자동으로 다시 붙입니다.
- **다중 모니터**: 선택한 모니터의 작업표시줄에만 표시합니다.
  - 주 작업표시줄은 `TrayNotifyWnd` 왼쪽, 보조 작업표시줄(`Shell_SecondaryTrayWnd`)은 UI Automation 으로 찾은 시계 영역 왼쪽에 붙습니다
    (측정 실패 시 오른쪽 끝에서 `SECONDARY_TRAY_FALLBACK_W` 만큼 띄움).
  - 선택한 모니터가 분리되거나 그 모니터에 작업표시줄이 없으면 주 작업표시줄에 표시하고, 다시 나타나면 2초 안에 자동으로 옮겨 갑니다.
  - 위젯 크기/글꼴은 픽셀 고정이라 모니터마다 배율이 다르면 크기가 달라 보일 수 있습니다.
- 콘솔이 없으므로 모든 동작/오류는 **`taskbar_monitor.log`** 에 기록됩니다. 문제가 생기면 이 파일을 확인하세요.
- 색상/폭/정렬 좌표는 `taskbar_monitor.py` 상단 상수에서 조절할 수 있습니다(다크 작업표시줄 가정).
