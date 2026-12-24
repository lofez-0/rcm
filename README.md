# rcm

로컬 폴더와 Google Drive 같은 클라우드 폴더를 비교하고, 한쪽에만 있는 파일을 서로 복사해 맞추는 한국어 도구입니다. 실제 비교와 전송은 [rclone](https://rclone.org)이 합니다.

- **비교**: 어느 쪽에 무엇이 빠졌는지, 내용이 다른 파일은 무엇인지 보여 줍니다.
- **맞추기**: 한쪽에만 있는 파일을 반대쪽으로 복사합니다. 지우거나 덮어쓰지 않습니다.
- **점검**: rclone 설정, 드라이브 접속, 마운트 상태를 확인합니다.

창으로 쓰는 [앱](app/README.md)과 터미널에서 쓰는 명령어가 있고, 폴더 설정과 작업 기록을 함께 씁니다. 아래는 명령어 설명입니다. `rcm`만 입력하면 메뉴 화면이 열립니다.

## 필요한 것

- Windows 10 또는 11 (다른 운영체제에서는 실행되지 않습니다)
- [uv](https://docs.astral.sh/uv/): 설치 도구. 알맞은 Python도 함께 준비해 줍니다.
- [rclone](https://rclone.org): 드라이브가 등록되어 있어야 합니다.

```powershell
winget install astral-sh.uv
winget install Rclone.Rclone
```

rclone에 드라이브를 등록한 적이 없다면 `rclone config`로 먼저 등록하세요. 아래 예시는 이름을 `gdrive`로 등록했다고 가정합니다.

## 설치

```powershell
uv tool install https://github.com/lofez-0/rcm/releases/download/v0.4.0/rcm-0.4.0-py3-none-any.whl
```

`rcm` 명령을 찾을 수 없다고 나오면 `uv tool update-shell`을 실행하고 터미널을 다시 여세요.

설치가 끝나면 상태를 점검합니다.

```powershell
rcm doctor
```

PyPI에는 올리지 않았습니다. `uv tool install rcm`이 아니라 위 주소로 설치하세요. 지울 때는 `uv tool uninstall rcm`을 실행합니다.

## 업데이트

rcm은 하루에 한 번 GitHub에서 새 버전을 확인하고, 있으면 **rcm이 끝난 뒤 자동으로 설치**합니다. 다음에 실행할 때 결과를 알려 줍니다. 확인할 때 GitHub에 접속하지만 폴더나 파일 정보는 보내지 않습니다.

```powershell
rcm update             # 바로 업데이트
rcm update --check     # 새 버전이 있는지만 확인
rcm update --auto off  # 자동 업데이트 끄기 (다시 켜기: on)
```

자동 업데이트는 0.3.0부터 있습니다. 그 전 버전을 쓰고 있거나 업데이트에 문제가 생기면 위의 설치 명령에 `--force`를 붙여 다시 실행하세요. 바뀐 내용은 [Releases](https://github.com/lofez-0/rcm/releases)에서 볼 수 있습니다.

## 사용법

자주 비교하는 두 폴더를 "페어"로 등록해 두면 이름만으로 쓸 수 있습니다.

```powershell
rcm pair add photos "D:\Photos" "gdrive:Backup/Photos"
rcm diff photos
rcm sync photos --dry-run
rcm sync photos
```

| 명령 | 하는 일 |
|---|---|
| `rcm` | 메뉴 화면 열기 |
| `rcm diff photos` | 크기로 비교 (빠름) |
| `rcm diff photos --hash` | 내용까지 비교 (로컬 파일을 전부 읽어 느림) |
| `rcm diff photos/2026 --detail` | 하위 폴더만, 파일 목록까지 |
| `rcm diff photos --include "*.mp4" --min-size 1G --export 차이.csv` | 조건에 맞는 파일만 비교해 CSV로 저장 |
| `rcm diff "D:\폴더" "gdrive:폴더"` | 등록하지 않고 두 폴더 비교 |
| `rcm sync photos --dry-run` | 복사할 파일 수와 용량만 확인 |
| `rcm sync photos` | 확인 질문 후 서로 복사 |
| `rcm history` | 지금까지 맞춘 기록 |
| `rcm doctor --fix` | 끊긴 마운트를 예약 작업으로 다시 연결 |
| `rcm pair list` | 등록한 페어와 마지막 비교 결과 |
| `rcm update` | 새 버전으로 업데이트 |

`diff`, `doctor`, `pair list`에 `--json`을 붙이면 스크립트에서 읽기 쉬운 형식으로 나옵니다. 전체 옵션은 `rcm <명령> --help`로 볼 수 있습니다.

## 맞추기 전에 알아 둘 점

`rcm sync`는 **양방향**이고 아무것도 지우지 않습니다. 그래서 이런 일이 생깁니다.

- 한쪽에서 지운 파일은 반대쪽에서 다시 복사되어 되살아납니다. 정말 지우려면 양쪽에서 지우세요.
- 이름을 바꾸거나 옮긴 파일은 양쪽에 옛 파일과 새 파일이 모두 남습니다.
- 내용이 다른 파일은 어느 쪽이 맞는지 알 수 없어 건드리지 않습니다.
- 맞추기는 크기만 비교합니다. 크기가 같은데 내용이 다른 파일은 `rcm diff --hash`로만 찾을 수 있습니다.

처음 쓰는 폴더에서는 `--dry-run`으로 먼저 확인하세요.

### 드라이브에서 만든 사본의 이름

드라이브 웹에서 "사본 만들기"를 하면 `영상.mp4의 사본`처럼 확장자 뒤에 글자가 붙어 컴퓨터에서 열리지 않습니다. `rcm sync`는 이런 이름을 `영상의 사본.mp4`로 고칩니다. 확장자 종류는 가리지 않습니다.

- 양쪽의 이름만 바꾸고 파일 내용은 건드리지 않습니다. 드라이브의 파일을 다시 올리지도 않습니다.
- 바꿀 이름의 파일이 이미 있으면 덮어쓰지 않고 건너뜁니다.
- 원하지 않으면 `--keep-names`를 붙이세요.

## 파일 위치

설정, 기록, 전송 로그는 모두 `%USERPROFILE%\.rcm`에 저장됩니다. 드라이브 로그인 정보는 rclone이 따로 관리하며 rcm은 저장하지 않습니다.

## 개발

```powershell
git clone https://github.com/lofez-0/rcm.git
cd rcm
uv run pytest
```

테스트에는 rclone이 필요합니다. 임시 폴더만 쓰며 실제 드라이브와 설정은 건드리지 않습니다.

## 라이선스

[MIT](LICENSE)

Google Drive와 그 로고는 Google LLC의 상표입니다. rcm은 Google이나 rclone과 관계없는 비공식 도구이며, 로고는 MIT 라이선스에 포함되지 않습니다.
