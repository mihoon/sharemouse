# ShareMouse — Windows PC ↔ Android 무선 마우스·키보드 공유 (Wi-Fi Direct + Wi-Fi LAN)

Windows PC의 마우스와 키보드를 Android 스마트폰에서 무선으로 함께 사용할 수 있는 프로그램입니다.

## 핵심 특징
- **기존 Wi-Fi가 끊기지 않는 Wi-Fi Direct (P2P 동시 연결)**:
  - Windows는 `Windows.Devices.WiFiDirect` 가상 P2P 어댑터를, Android는 `WifiP2pManager` 가상 P2P 인터페이스(`p2p-wlan0-0`)를 사용합니다.
  - 일반 핫스팟 방식과 달리 **PC와 스마트폰 모두 기존 공유기 Wi-Fi 인터넷 연결을 끊지 않고 유지한 채** 직접 초저지연 통신합니다.
- **같은 Wi-Fi LAN 자동 검색 (보조 모드)**:
  - 같은 공유기에 연결되어 있을 때도 버튼 하나로 자동 검색/연결할 수 있습니다.
- **ShareMouse 방식 화면 가장자리 자동 전환 + 단축키**:
  - PC 화면 가장자리(왼쪽/오른쪽/위/아래 선택 가능)로 마우스를 밀면 스마트폰 화면에 가상 마우스 커서가 나타나며 즉시 제어됩니다.
  - 단축키 `Ctrl + Alt + S`로 언제든 PC ↔ 스마트폰 전환이 가능하며, 스마트폰 제어 중 `Esc`를 두 번 빠르게 누르면 즉시 PC로 복귀합니다.
- **루팅 불필요**: Android 공식 `AccessibilityService`(커서 오버레이·클릭·드래그·스크롤·뒤로/홈) 및 선택형 `ShareMouse PC 키보드`(IME)를 사용합니다.

---

## 폴더 구조
- `pc-app/` — Windows PC 호스트 앱 (Python + PyQt6 + WinRT Wi-Fi Direct + Win32 Low-Level Hook)
- `android-app/` — Android 컴패니언 앱 (Kotlin + Material 3 + `WifiP2pManager` + `AccessibilityService` + `InputMethodService`)
- `start-pc.bat` — Windows PC 앱 원클릭 실행 스크립트

---

## 실행 및 사용 방법

### 1. Windows PC 앱 실행
1. 프로젝트 루트의 [ShareMouse.exe](ShareMouse.exe)를 더블클릭하여 바로 실행합니다 (콘솔/파워셸 창 없이 GUI로 바로 실행됩니다).
   - 소스를 수정한 뒤 `.exe`를 다시 빌드하려면 `python pc-app\build_exe.py`를 실행하세요.
2. 앱이 실행되면 자동으로:
   - **TCP 서버 (포트 27183)** 시작
   - **Windows Wi-Fi Direct P2P 광고** 시작 (기존 Wi-Fi 유지)

### 2. Android 스마트폰 앱 설치 및 권한 설정
1. 빌드된 APK(`android-app/app/build/outputs/apk/debug/app-debug.apk`)를 스마트폰에 설치합니다.
   - USB로 연결된 경우 PC에서 바로 설치 가능:
     ```powershell
     & "$env:LOCALAPPDATA\Android\Sdk\platform-tools\adb.exe" install -r android-app\app\build\outputs\apk\debug\app-debug.apk
     ```
2. 스마트폰에서 **ShareMouse** 앱을 열고 **1. 접근성 설정 열기** → **설치된 앱** → **ShareMouse 마우스·키보드 제어**를 켭니다.
3. (권장) 키보드 입력을 모든 앱에서 완벽히 쓰려면 **PC 키보드 선택**에서 `ShareMouse PC 키보드`를 활성화합니다.

### 3. 연결하기
- **무선 Wi-Fi Direct (기존 Wi-Fi 유지)**:
  1. 스마트폰 앱에서 **주변 PC 검색**을 누릅니다.
  2. 목록에 나타난 내 Windows PC 이름을 터치하면 Wi-Fi Direct로 직접 연결되고(기존 Wi-Fi 유지), 자동으로 제어 연결이 완료됩니다.
- **같은 Wi-Fi LAN**:
  1. PC와 스마트폰이 같은 공유기에 연결된 상태에서 스마트폰 앱의 **같은 Wi-Fi 자동 찾기**를 누르거나 PC IP를 직접 입력해 연결합니다.

### 4. 조작 방법
- **전환**: 설정한 화면 가장자리로 마우스 이동 또는 `Ctrl + Alt + S`
- **PC 복귀**: 스마트폰 화면의 PC 방향 가장자리로 커서 이동, `Ctrl + Alt + S`, 또는 `Esc` 두 번 빠르게 누르기
- **마우스**: 좌클릭(터치/길게 누르기/드래그), 우클릭(뒤로 가기), 휠 클릭(홈), 마우스 휠(스크롤)
- **키보드**: 일반 타이핑, Enter, Backspace, 방향키, `Ctrl+C / V / X / A`
