# 작업표시줄 시스템 모니터

작업표시줄 우측(트레이 아이콘 왼쪽)에 6개 지표를 표시합니다.
**CPU 사용량/온도 · GPU 사용량/온도 · RAM 사용량 · SSD 온도**

Windows 작업표시줄(`Shell_TrayWnd`)에 자식 윈도우로 임베딩하며, 임베딩에 실패하면 화면 우하단 '항상 위' 오버레이로 폴백합니다.

## 구성 파일
| 파일 | 설명 |
|------|------|
| `taskbar_monitor.py` | 본 프로그램(작업표시줄 임베딩 위젯 + 자동시작 등록/해제) |
| `sensors.py` | HardwareMonitor 기반 센서 수집(확정된 6개 + 외장/내장 GPU 폴백) |
| `requirements.txt` | 실행 의존성 목록 (Windows 전용) |
| `build.bat` | PyInstaller 단일 exe 빌드 스크립트 |
| `icon.ico` | 트레이/실행 파일 아이콘 |

## 설치 (Windows 전용)
가상환경 파이썬으로 의존성을 설치합니다. (WSL/리눅스 파이썬에서는 `pywin32`가 없어 실패함)
```
pip install -r requirements.txt
```
주요 의존성: `HardwareMonitor`(LibreHardwareMonitorLib 래퍼, `pythonnet` 자동 포함), `pywin32`.

## 실행
```
# 위젯 실행 (콘솔 없이, 관리자 권한 자동 요청)
python taskbar_monitor.py

# 처음 디버깅할 땐 콘솔이 보이는 python 으로도 가능
python taskbar_monitor.py
```

## 부팅 시 자동 실행 등록 / 해제
관리자 권한으로 로그온 시 자동 실행되도록 **작업 스케줄러**에 등록합니다(UAC 창 없이 실행됨).
```
python taskbar_monitor.py --install     # 등록
python taskbar_monitor.py --uninstall   # 해제
```

## 단일 exe 빌드
PyInstaller 로 `dist\TaskbarSystemMonitor.exe`(onefile, windowed, UAC 관리자 요청)를 생성합니다.
```
pip install pyinstaller
build.bat
```

## 동작 메모
- CPU·SSD 온도는 관리자 권한이 필요해, 위젯 실행 시 자동으로 권한 상승합니다.
- 데이터는 `REFRESH_SEC`(기본 1초)마다 갱신됩니다. SSD 온도는 `STORAGE_INTERVAL`(기본 15초)마다만 읽습니다. 둘 다 파일 상단 상수에서 조절.
- GPU 는 외장(NVIDIA) 우선, 없으면 내장(Intel)으로 폴백하며 내장은 온도 센서가 없어 `--` 로 표시됩니다.
- 콘솔이 없으므로 모든 동작/오류는 **`taskbar_monitor.log`** 에 기록됩니다. 문제가 생기면 이 파일을 확인하세요.
- 색상/폭/정렬 좌표는 `taskbar_monitor.py` 상단 상수에서 조절할 수 있습니다(다크 작업표시줄 가정).
