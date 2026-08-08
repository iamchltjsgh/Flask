# Echo Vision — 2단계 서버 (app_v2.py) 설명서

용도: 발표자료 3계층 아키텍처의 서버 계층. v1의 모든 기능(수신·저장·SSE)에 더해 **Emergency Bypass 플래그, 체류 확인 동기화, 이력 자동 정리, 메모리 우선 저장**을 갖춘 2단계(~9/6) 시연용 서버.

## 1. v1 대비 차이

| 항목 | app.py (v1) | app_v2.py (v2) |
|---|---|---|
| SSE 푸시 (`/stream`) | ✅ | ✅ |
| 이벤트 단위 | 사진 1장 = 1건 | 사진 1장 = 1건 (동일) |
| Emergency Bypass | ✗ (sound_type 문자열만) | ✅ `emergency: true` 플래그 |
| 체류 확인 | ✗ | ✅ `loiter_confirmed` + 보고 엔드포인트 |
| 이력 관리 | 무한 누적 | ✅ 100건 초과 시 자동 정리 (사진 파일 포함) |
| 저장 구조 | 매 요청 파일 IO | ✅ 메모리 우선 + 파일 백업, 재시작 자동 복원 |
| ESP32 요청 형식 | `POST /upload (photo, sound_type)` | **동일** — 펌웨어 수정 없이 전환 가능 |

## 2. 이벤트 스키마 (최선호 앱 개발 기준)

```json
{
  "event_id": "a1b2c3d4e5f6",
  "time": "11:37",
  "sound_type": "KNOCK",
  "confidence": 0.93,
  "emergency": false,
  "image": "20260901_113700_123456_x1y2z3.jpg",
  "loiter_confirmed": false,
  "timestamp": "2026-09-01T11:37:00.123456"
}
```

| 필드 | 의미 | 앱 동작 |
|---|---|---|
| `event_id` | 이벤트 고유 ID | 체류 확인 보고, 개별 조회에 사용 |
| `confidence` | 오디오 AI 분류 신뢰도(0.0~1.0) | 이력·상세 화면 "신뢰도 X%" 표시. `/upload`에 안 보내면 서버가 1.0으로 간주 |
| `emergency` | 화재경보(EMERGENCY) 분류 여부 | **true면 채널 ON/OFF 설정 무시, 소리·햅틱·플래시 전 채널 최고강도 강제** (Emergency Bypass) |
| `loiter_confirmed` | 체류 확인 여부 | 앱 TFLite가 Person 판정 시 서버에 보고하면 true로 갱신, 카드에 "방문자 체류 확인" 표시 |

## 3. 엔드포인트

| 메서드 | 경로 | 설명 |
|---|---|---|
| POST | `/upload` | 사진+소음종류 수신 → 이벤트 생성 → SSE `new_event` 푸시 |
| GET | `/stream` | SSE 스트림 |
| POST | `/events/<id>/loiter` | 앱이 체류 확인 완료를 보고 → 전 클라이언트에 SSE 전파 |
| GET | `/events?limit=10` | 최근 이벤트 목록 (재연결 복구·이력 탭) |
| GET | `/events/<id>` | 특정 이벤트 상세 |
| GET | `/latest` | 가장 최근 이벤트 1건 |
| GET | `/photos/<name>` | 사진 파일 |
| GET | `/health` | 상태 + 저장 이벤트 수 + SSE 연결 수 |

## 4. SSE 프로토콜

| type | 시점 | 앱 동작 |
|---|---|---|
| `connected` | 연결 직후 1회 | 연결 성공 표시 (설정 탭 서버 상태) |
| `new_event` | 업로드 발생 | 알림 발동. `emergency: true`면 최고강도 강제 |
| `loiter_confirmed` | 체류 확인 보고 | 알림 카드에 "방문자 체류 확인" 추가 |

- 15초 keepalive, 끊기면 재연결 후 `GET /events`로 복구 (v1과 동일 규칙)
- 체류 확인 흐름: 앱 TFLite가 Person 판정 → `POST /events/<id>/loiter` → 서버가 상태 갱신 후 **모든** 연결에 브로드캐스트 (여러 기기·재연결 클라이언트 간 상태 동기화)

## 5. 저장·정리 설계

- **메모리 우선**: 이벤트를 메모리 딕셔너리로 관리 → 조회 시 파일 IO 없음 (SSE 목표 지연 600ms에 유리)
- **파일 백업**: 변경 시마다 `events_v2.json`에 원자적 쓰기 → 서버 재시작 시 자동 복원 (테스트로 확인)
- **자동 정리**: `MAX_EVENTS_RETAINED`(기본 100건) 초과 시 가장 오래된 이벤트부터 삭제하며 **연결된 사진 파일도 함께 삭제** → 디스크 무한 증가 방지. 앱 설정 탭 "이력 자동 삭제 주기"의 서버 측 대응
- **데이터 분리**: `photos_v2/`, `events_v2.json` 사용 — v1의 라벨링 데이터(`photos/`)와 완전 분리

## 6. 실행

```bash
python3 app_v2.py                       # 기본
ECHO_VISION_DEBUG=1 python3 app_v2.py   # 디버그
```
- v1과 같은 5000 포트 — **동시 실행 금지**
- `threaded=True` (SSE 필수, 코드 반영됨)
- 시작 시 접속 주소·SSE 스트림 주소 자동 출력, 백업 파일이 있으면 "이벤트 N건 로드" 표시

## 7. 검증

```bash
python3 test_server_v2.py
```
30개 테스트 전부 통과:
- 이벤트 생성·단일 image 스키마·업로드마다 별도 이벤트
- Emergency 플래그 (EMERGENCY→true, 그 외→false)
- 체류 확인 (보고→갱신→개별 조회 반영→없는 ID 404)
- 조회·경로 탐색 차단·health 필드
- SSE 3종 수신 (connected / new_event / loiter_confirmed)
- 자동 정리 (한도 초과분 삭제 + 사진 파일 동반 삭제)
- 재시작 복원 (메모리 초기화 후 파일에서 동일 상태 복구)
- 동시 30건 무유실·파일명 무충돌

## 8. 의도적으로 남긴 제한 (로드맵)

- **인증 없음**: 상용화 단계에서 Cloudflare Tunnel + X-Device-Token
- **파일 내용 미검증**: 확장자만 확인
- **개발용 서버**: 최종 시연까지 충분, 상용화 시 gunicorn 등으로 교체
- **정리 기준이 '개수'뿐**: 앱 설정의 "삭제 주기(날짜)" 연동은 앱 요구사항 확정 후 추가
