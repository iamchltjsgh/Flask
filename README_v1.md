# Echo Vision — 1단계 서버 (app.py) 설명서

용도: ESP32-S3(또는 simulate_upload.py)가 보내는 사진+소음종류를 수신·저장하고, 앱에 SSE로 즉시 푸시. 황보재민 라벨링 데이터 축적 + 최선호 앱 개발의 기준 서버.

## 1. 전체 구조

```
[ESP32-S3 / simulate_upload.py]
        │ POST /upload (photo + sound_type)
        ▼
[노트북 app.py] ── photos/ 에 이미지 저장
        │          events.json 에 이벤트 기록
        │
        ├─ SSE /stream ──▶ [앱] 이벤트 즉시 수신 (new_event)
        └─ GET /latest, /events, /photos/<name> ◀── [앱] 재연결 복구·이력 조회
```

## 2. 엔드포인트

| 메서드 | 경로 | 누가 | 설명 |
|---|---|---|---|
| POST | `/upload` | ESP32 / simulate | 사진(`photo`)+소음종류(`sound_type`) 수신·저장, SSE `new_event` 푸시 |
| GET | `/stream` | 앱 | SSE 스트림. 연결 유지하면 새 이벤트를 즉시 수신 |
| GET | `/latest` | 앱 (홈 탭) | 가장 최근 이벤트 1건 (JSON) |
| GET | `/events?limit=10` | 앱 (이력 탭) | 최근 이벤트 목록, 최신순. SSE 재연결 직후 놓친 이벤트 복구용 |
| GET | `/photos/<filename>` | 앱 | 이벤트 JSON의 `image` 값으로 실제 사진 요청 |
| GET | `/photos` | 황보재민 | 저장된 사진 전체 목록 (라벨링 진행 확인) |
| GET | `/health` | 개발 | 상태 + 현재 SSE 연결 수 |

## 3. 이벤트 형식

```json
{
  "time": "11:37",
  "sound_type": "KNOCK",
  "confidence": 0.93,
  "image": "20260713_113700_123456_a1b2c3.jpg",
  "timestamp": "2026-07-13T11:37:00.123456"
}
```
- `time`: 앱이 그대로 화면에 띄우는 `HH:MM`
- `confidence`: 오디오 AI 분류 신뢰도(0.0~1.0). `/upload`에 `confidence` 폼 필드로 안 보내면 서버가 1.0(확신)으로 간주. 앱 이력·상세 화면의 "신뢰도 X%" 표시에 사용
- `timestamp`: 서버 내부 정렬용 ISO 형식
- 파일명: 타임스탬프 + 랜덤 접미사(동시 업로드 충돌 방지). 이름만으로 촬영 순서 정렬 가능 → 라벨링 작업에 유리

`sound_type` 처리 규칙: 빈 값·미전송이면 `UNKNOWN`, 소문자는 대문자로 정규화, 등록 목록(`KNOCK/DOORBELL/IMPACT/EMERGENCY/NORMAL/UNKNOWN`) 밖의 라벨은 저장은 하되 서버 로그에 경고를 남긴다(오타 조기 발견).

## 4. SSE 프로토콜

앱은 `GET /stream`을 한 번 열어두면 아래 메시지를 `data:` 라인의 JSON으로 수신한다.

| type | 시점 | 내용 |
|---|---|---|
| `connected` | 연결 직후 1회 | 연결 성공 확인 |
| `new_event` | 업로드 발생 시 | 위 이벤트 형식 + `"type": "new_event"` |

- 15초마다 keepalive 주석(`: keepalive`) 전송 — 유휴 연결 끊김 방지
- 연결이 끊기면 앱은 재연결 후 `GET /events`로 놓친 이벤트 복구
- 폴링 방식(`/latest` 주기 요청)도 그대로 동작하므로 SSE 이전 코드와 호환

## 5. simulate_upload.py — ESP32 임시 대체

ESP32 하드웨어 없이 노트북 사진으로 업로드 흐름을 재현한다. 서버와 완전 분리된 도구라 나중에 안 써도 서버는 그대로 동작.

```bash
# 사진 1장
python3 simulate_upload.py --file test.jpg --sound_type KNOCK

# 폴더 전체 (황보재민 대량 투입용, --interval은 파일 간 대기 초)
python3 simulate_upload.py --folder ./sample_photos --sound_type NORMAL --interval 0.5

# 서버가 다른 컴퓨터일 때
python3 simulate_upload.py --file test.jpg --sound_type IMPACT --url http://192.168.0.15:5000
```
잘못된 확장자는 전송 전에 건너뛰고, 연결 실패·타임아웃은 한국어 안내로 알려준다. v2 서버(`app_v2.py`)에도 그대로 사용 가능.

## 6. 실행

```bash
python3 app.py                       # 기본 (debug 꺼짐)
ECHO_VISION_DEBUG=1 python3 app.py   # 개발 중 디버그 필요할 때만
```
- 시작 시 콘솔에 로컬/같은 와이파이 접속 주소와 SSE 스트림 주소가 자동 출력
- `threaded=True`로 동작 (SSE가 연결을 점유하므로 필수, 코드에 반영됨)

## 7. 신뢰성·보안 설계 (검증 완료 항목)

- **동시 쓰기 보호**: `threading.Lock` + 임시파일→`os.replace` 원자적 쓰기. 쓰기 도중 서버가 죽어도 `events.json` 무손상
- **손상 방어**: 깨진 JSON, 빈 파일, 리스트 아닌 JSON, `timestamp` 키 없는 이벤트 — 전부 크래시 없이 복구
- **파일명 충돌 방지**: 랜덤 접미사. 동시 50개 업로드 테스트로 무유실·무충돌 확인
- **경로 탐색 차단**: `/photos/../...` 류 요청 라우팅+검증 이중 차단
- **입력 검증**: photo 누락(400), 비허용 확장자(400), 10MB 초과(413)
- **CORS 허용**: 웹뷰/브라우저 테스트 대응 (로컬 전용 기준 전체 허용)

자동 검증: `python3 test_server.py` — 35개 테스트 (기본 흐름·입력 검증·보안·손상 방어·동시성·CORS·SSE 푸시).

## 8. 의도적으로 남긴 제한 (로드맵)

- **인증 없음**: 같은 와이파이면 누구나 접근. 상용화 단계에서 Cloudflare Tunnel + X-Device-Token
- **이력 무한 누적**: 자동 정리 없음 → 필요하면 v2 사용
- **파일 내용 미검증**: 확장자만 확인 (실제 이미지인지 검사 안 함)
- **개발용 서버**: Flask 내장 서버. 최종 시연까지 충분, 상용화 시 gunicorn 등으로 교체
