use serde::Serialize;

/// 사용자에게 그대로 보여 주는 오류. hint는 해결 방법이다.
#[derive(Debug, Clone, Serialize)]
pub struct Error {
    pub message: String,
    pub hint: Option<String>,
}

pub type Res<T> = Result<T, Error>;

/// (rclone 메시지에서 찾을 글, 설명). 위에서부터 먼저 맞는 것을 쓴다.
const RULES: &[(&str, &str)] = &[
    ("no such host", "인터넷 연결을 확인하세요."),
    ("invalid_grant", "Google 로그인이 만료되었습니다. 터미널에서 `rclone config reconnect gdrive:`를 실행하세요."),
    ("couldn't fetch token", "로그인을 갱신하지 못했습니다. 인터넷 연결을 확인하세요."),
    ("dial tcp", "서버에 연결할 수 없습니다. 인터넷 연결을 확인하세요."),
    ("i/o timeout", "서버 응답이 늦습니다. 잠시 후 다시 시도하세요."),
    ("didn't find section in config", "rclone에 등록되지 않은 드라이브 이름입니다."),
    ("insufficientfilepermissions", "이 계정에는 이 파일을 바꿀 권한이 없습니다. 파일 소유자의 계정에서 처리하세요."),
    ("storagequotaexceeded", "Google Drive 저장 공간이 부족합니다."),
    ("uploadlimitexceeded", "Google Drive 하루 업로드 한도(750GB)에 걸렸습니다. 내일 다시 시작하세요."),
    ("ratelimitexceeded", "Google Drive 요청 한도에 걸렸습니다. 잠시 후 다시 시도하세요."),
    ("not enough space", "디스크 공간이 부족합니다."),
    ("being used by another process", "다른 프로그램이 파일을 쓰고 있습니다. 닫고 다시 시도하세요."),
    ("being updated", "복사하는 동안 파일이 바뀌었습니다. 저장이 끝난 뒤 다시 시작하세요."),
    ("access is denied", "파일이 열려 있거나 접근 권한이 없습니다."),
];

impl Error {
    pub fn new(message: impl Into<String>) -> Self {
        let message = message.into();
        let lowered = message.to_lowercase();
        let hint = RULES.iter().find(|(needle, _)| lowered.contains(needle)).map(|(_, h)| h.to_string());
        Error { message, hint }
    }

    /// 다시 시도해도 소용없는 오류인지.
    pub fn is_permanent(&self) -> bool {
        let m = self.message.to_lowercase();
        ["insufficientfilepermissions", "storagequotaexceeded", "uploadlimitexceeded", "not enough space", "not found", "invalid_grant"]
            .iter()
            .any(|n| m.contains(n))
    }
}

impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for Error {}

impl From<std::io::Error> for Error {
    fn from(e: std::io::Error) -> Self {
        Error::new(e.to_string())
    }
}
