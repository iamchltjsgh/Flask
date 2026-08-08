# Echo Vision — 서버 패키지 개요

담당: 민선우 (임베디드·서버) · 대상: 팀 전체 (특히 황보재민, 최선호)

## 파일 구성

| 파일 | 역할 | 상세 문서 |
|---|---|---|
| `app.py` | **1단계 서버** — 사진 수신·저장 + SSE 푸시 | `README_v1.md` |
| `app_v2.py` | **2단계 서버** — v1 + Emergency 플래그·체류확인·자동정리 | `README_v2.md` |
| `simulate_upload.py` | ESP32 대신 노트북 사진으로 업로드 테스트 (양쪽 서버 공용) | `README_v1.md` §4 |
| `test_server.py` | v1 자동 검증 (35개 테스트) | — |
| `test_server_v2.py` | v2 자동 검증 (30개 테스트) | — |
| `requirements.txt` | 필요 패키지 (`flask`, `requests`) | — |

## 어느 버전을 쓸까

- **지금(1단계, ~8/2)**: `app.py` — 황보재민 라벨링 데이터 수집, 최선호 앱 SSE 수신 개발, ESP32 파이프라인 검증 전부 가능
- **2단계(~9/6)**: `app_v2.py` — Emergency Bypass, 체류 확인 보고, 이력 자동 정리가 필요해지는 시점부터

두 버전은 **ESP32·simulate_upload가 보내는 요청 형식이 동일**하고(`POST /upload`, `photo`+`sound_type`), SSE `new_event` 메시지 구조도 같아서 언제든 갈아탈 수 있다. 단, 같은 5000 포트라 **동시 실행 금지**. 데이터 폴더는 분리돼 있어 서로 간섭 없음 (v1: `photos/`·`events.json` / v2: `photos_v2/`·`events_v2.json`).

## 빠른 시작

```bash
pip install -r requirements.txt
python3 app.py            # 또는 python3 app_v2.py
```
서버가 뜨면 콘솔에 "같은 와이파이" 접속 주소가 자동 출력된다. ESP32·폰은 그 주소로 접속.

```bash
# 다른 터미널에서 업로드 테스트
python3 simulate_upload.py --file test.jpg --sound_type KNOCK
curl http://localhost:5000/latest
```

## 네트워크 범위

같은 와이파이(같은 공유기) 안의 기기끼리만 통신 가능한 로컬 서버다. LTE 등 외부망 접속은:
- **임시 테스트**: ngrok (`ngrok http 5000`) — URL이 매번 바뀌고 인증이 없으므로 잠깐 확인용으로만
- **상용화 단계**: Cloudflare Tunnel + X-Device-Token (발표자료 확장 로드맵)

## ESP32-S3 펌웨어 계약 (양 버전 공통)

```
POST /upload
Content-Type: multipart/form-data
필드: photo (이미지 파일, .jpg/.jpeg/.png, 최대 10MB)
      sound_type (문자열: KNOCK / DOORBELL / IMPACT / EMERGENCY / NORMAL)
```
`simulate_upload.py`의 `upload_one()`이 이 형식의 살아있는 예시다. 펌웨어는 이것만 맞추면 서버 코드 수정 없이 연결된다.

## 검증

```bash
python3 test_server.py      # v1 — 35개 테스트
python3 test_server_v2.py   # v2 — 30개 테스트
```
코드 수정 후에는 반드시 해당 테스트를 돌려 회귀를 확인한다. 서버를 따로 띄울 필요 없다.
