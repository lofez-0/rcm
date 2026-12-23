"""rclone 오류 메시지를 한국어 설명으로 바꾼다."""

from __future__ import annotations

# (찾을 문자열, 설명) — 위에서부터 먼저 맞는 것을 쓴다.
_RULES: list[tuple[str, str]] = [
    ("no such host", "네트워크(DNS)에 연결할 수 없습니다. 인터넷 연결을 확인하세요."),
    ("invalid_grant", "Google 인증이 만료되었거나 취소되었습니다. `rclone config reconnect <리모트>:`로 다시 로그인하세요."),
    ("couldn't fetch token", "인증 토큰을 갱신하지 못했습니다. 인터넷 연결을 확인하고, 계속되면 `rclone config reconnect <리모트>:`를 실행하세요."),
    ("dial tcp", "서버에 연결할 수 없습니다. 인터넷 연결이나 방화벽을 확인하세요."),
    ("i/o timeout", "서버 응답이 너무 늦습니다. 네트워크 상태를 확인하고 다시 시도하세요."),
    ("didn't find section in config file", "rclone 설정에 없는 리모트 이름입니다. `rclone listremotes`로 이름을 확인하세요."),
    ("directory not found", "폴더가 없습니다. 경로를 확인하세요."),
    ("object not found", "파일이 없습니다. 경로를 확인하세요."),
    ("storageQuotaExceeded", "Google Drive 저장 공간이 부족합니다."),
    ("uploadLimitExceeded", "Google Drive 하루 업로드 한도(750 GB)에 걸렸습니다. 내일 다시 실행하세요."),
    ("userRateLimitExceeded", "Google Drive 요청 한도에 걸렸습니다. 잠시 후 다시 시도하세요."),
    ("rateLimitExceeded", "Google Drive 요청 한도에 걸렸습니다. 잠시 후 다시 시도하세요."),
    ("not enough space", "로컬 디스크 공간이 부족합니다."),
    ("being used by another process", "파일이 다른 프로그램에서 사용 중입니다. 프로그램을 닫고 다시 시도하세요."),
    ("Access is denied", "접근 권한이 없습니다. 파일이 열려 있거나 읽기 전용인지 확인하세요."),
    ("symlinks not supported", "바로 가기(심볼릭 링크)를 건너뛰었다는 알림입니다. 무시해도 됩니다."),
]


def explain(text: str) -> str | None:
    lowered = text.lower()
    for needle, message in _RULES:
        if needle.lower() in lowered:
            return message
    return None
