"""
Echo Vision - 1단계 프로토타입 Flask 서버
용도: ESP32-S3 버튼 트리거 촬영 모드에서 전송하는 사진+소음종류를 수신·저장
      황보재민 라벨링 작업용 데이터 축적 + 앱(최선호) 이벤트 조회용

엔드포인트:
  POST /upload         - ESP32-S3에서 사진+소음종류(+신뢰도) 전송
                          (multipart/form-data, key="photo", "sound_type", "confidence"(선택))
  GET  /photos          - 저장된 사진 파일 목록 조회 (JSON)
  GET  /photos/<name>   - 특정 사진 파일 다운로드/조회 (이미지 바이너리)
  GET  /events          - 최근 이벤트 목록 (시간·소음종류·이미지파일명), 이력 탭용
  GET  /latest          - 가장 최근 이벤트 1건 (시간·소음종류·이미지파일명), 홈 탭용
  GET  /health          - 서버 상태 확인

실행:
  python3 app.py                 # debug 꺼짐 (기본, 외부 네트워크 노출 시 안전)
  ECHO_VISION_DEBUG=1 python3 app.py   # 개발 중 디버그 모드 필요할 때만
"""

import json
import os
import queue
import socket
import threading
import uuid
from datetime import datetime

from flask import Flask, Response, abort, jsonify, request, send_from_directory

app = Flask(__name__)

# 업로드 파일 크기 제한 (10MB). 초과 시 자동으로 413 응답.
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PHOTO_DIR = os.path.join(BASE_DIR, "photos")
EVENTS_FILE = os.path.join(BASE_DIR, "events.json")
os.makedirs(PHOTO_DIR, exist_ok=True)

ALLOWED_EXT = {".jpg", ".jpeg", ".png"}

# 오디오 AI(나유찬)가 분류하는 소음 종류. 프로토타입 단계라 자유 문자열도 허용하되
# 알려진 라벨은 여기서 관리 (문서 기준: NORMAL/SUSPICIOUS 세부 라벨)
KNOWN_SOUND_TYPES = {"KNOCK", "DOORBELL", "IMPACT", "EMERGENCY", "NORMAL", "UNKNOWN"}

# events.json 동시 접근 보호용 잠금. 여러 요청이 겹쳐 들어와도
# 읽기-수정-쓰기 과정이 하나씩만 실행되도록 보장한다.
_events_lock = threading.Lock()

# ---------------------------------------------------------------
# SSE 브로드캐스터 — 연결된 모든 앱에 이벤트 즉시 푸시
# ---------------------------------------------------------------
SSE_KEEPALIVE_SEC = 15  # 유휴 연결 유지 확인 주기

_sse_lock = threading.Lock()
_sse_clients: list = []   # 각 클라이언트의 queue.Queue


def _broadcast(message_type: str, payload: dict):
    """연결된 모든 SSE 클라이언트에 메시지 전송."""
    data = {"type": message_type, **payload}
    with _sse_lock:
        dead = []
        for q in _sse_clients:
            try:
                q.put_nowait(data)
            except queue.Full:
                dead.append(q)  # 응답 없는 클라이언트는 제거 대상
        for q in dead:
            _sse_clients.remove(q)


def _sse_client_count() -> int:
    with _sse_lock:
        return len(_sse_clients)


def is_allowed(filename: str) -> bool:
    ext = os.path.splitext(filename)[1].lower()
    return ext in ALLOWED_EXT


def parse_confidence(raw) -> float:
    """
    오디오 AI(나유찬)가 sound_type과 함께 보내는 분류 신뢰도(0.0~1.0).
    미전송·빈 값·숫자 변환 실패 시 1.0(확신)으로 간주하고, 범위를 벗어나면 0.0~1.0으로 자른다.
    앱(최선호)은 이 값을 이력·상세 화면의 '신뢰도 X%' 표시에 사용한다.
    """
    if raw is None or str(raw).strip() == "":
        return 1.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 1.0
    return max(0.0, min(1.0, value))


def load_events():
    """events.json을 읽어온다. 파일이 없거나/비었거나/손상됐거나/리스트가 아니어도 서버가 죽지 않도록 방어."""
    if not os.path.exists(EVENTS_FILE):
        return []
    try:
        with open(EVENTS_FILE, "r", encoding="utf-8") as f:
            content = f.read().strip()
            if not content:
                return []
            data = json.loads(content)
            if not isinstance(data, list):
                print(f"[경고] events.json이 리스트 형식이 아닙니다({type(data).__name__}). 빈 목록으로 대체합니다")
                return []
            return data
    except (json.JSONDecodeError, OSError) as e:
        print(f"[경고] events.json 읽기 실패, 빈 목록으로 대체합니다: {e}")
        return []


def save_event(event: dict):
    """
    새 이벤트를 events.json에 추가한다.
    - _events_lock으로 동시 쓰기 충돌을 막는다.
    - 임시 파일에 먼저 쓰고 os.replace로 교체하는 원자적 쓰기라,
      쓰는 도중 서버가 죽어도 기존 events.json은 손상되지 않는다.
    """
    with _events_lock:
        events = load_events()
        events.append(event)
        tmp_path = EVENTS_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(events, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, EVENTS_FILE)


def get_local_ip() -> str:
    """같은 와이파이의 다른 기기에서 접속할 노트북 IP를 추정."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except OSError:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


@app.after_request
def add_cors_headers(response):
    """
    같은 와이파이 내 앱(웹뷰 포함)·브라우저 테스트에서 요청이 막히지 않도록 CORS 허용.
    로컬 네트워크 전용 프로토타입이므로 전체 허용. 외부 노출 시엔 도메인 제한 필요.
    """
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return response


@app.errorhandler(413)
def file_too_large(e):
    return jsonify({"error": "파일이 너무 큽니다 (최대 10MB)"}), 413


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "time": datetime.now().isoformat(),
        "sse_clients": _sse_client_count(),
    })


@app.route("/stream", methods=["GET"])
def sse_stream():
    """
    SSE 스트림. 앱은 이 연결을 한 번 열어두면 새 이벤트를 즉시 수신한다 (폴링 불필요).
    메시지 형식 (data 필드에 JSON):
      {"type": "connected"}                              — 연결 직후 1회
      {"type": "new_event", time, sound_type, image, …}  — 업로드 발생 시
    15초마다 주석 라인(': keepalive')을 보내 유휴 연결 끊김을 방지한다.
    연결이 끊기면 앱은 재연결 후 GET /events 로 놓친 이벤트를 복구한다.
    """
    client_q: queue.Queue = queue.Queue(maxsize=100)
    with _sse_lock:
        _sse_clients.append(client_q)
    print(f"[SSE] 클라이언트 연결 (현재 {_sse_client_count()}명)")

    def generate():
        try:
            yield f"data: {json.dumps({'type': 'connected'}, ensure_ascii=False)}\n\n"
            while True:
                try:
                    msg = client_q.get(timeout=SSE_KEEPALIVE_SEC)
                    yield f"data: {json.dumps(msg, ensure_ascii=False)}\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            with _sse_lock:
                if client_q in _sse_clients:
                    _sse_clients.remove(client_q)
            print(f"[SSE] 클라이언트 해제 (현재 {_sse_client_count()}명)")

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",   # 프록시 버퍼링 방지
            "Connection": "keep-alive",
        },
    )


@app.route("/upload", methods=["POST"])
def upload_photo():
    """
    ESP32-S3 버튼 트리거 모드에서 사진+소음종류 전송받는 엔드포인트.
    curl 테스트 예시:
      curl -X POST -F "photo=@test.jpg" -F "sound_type=KNOCK" http://<서버IP>:5000/upload
    """
    if "photo" not in request.files:
        return jsonify({"error": "'photo' 필드가 없습니다"}), 400

    file = request.files["photo"]

    if file.filename == "":
        return jsonify({"error": "파일명이 비어있습니다"}), 400

    if not is_allowed(file.filename):
        return jsonify({"error": "허용되지 않는 파일 형식입니다 (.jpg/.jpeg/.png)"}), 400

    # sound_type은 나유찬 오디오 AI가 분류한 결과. 프로토타입 단계라 미전송/빈 값이면 UNKNOWN 처리
    sound_type = request.form.get("sound_type", "").strip().upper() or "UNKNOWN"
    if sound_type not in KNOWN_SOUND_TYPES:
        # 자유 문자열은 허용하되(프로토타입), 오타·비표준 라벨을 조기에 눈치챌 수 있게 로그만 남긴다
        print(f"[안내] 등록되지 않은 sound_type 수신: '{sound_type}' (허용 목록: {sorted(KNOWN_SOUND_TYPES)})")

    # 오디오 AI 분류 신뢰도. 미전송이면 1.0(확신)으로 간주 (앱 신뢰도 표시용)
    confidence = parse_confidence(request.form.get("confidence"))

    now = datetime.now()
    # 마이크로초까지 써도 이론상 같은 순간에 두 요청이 겹칠 수 있어 짧은 랜덤값을 덧붙여 파일명 충돌을 방지
    unique_suffix = uuid.uuid4().hex[:6]
    timestamp = now.strftime("%Y%m%d_%H%M%S_%f")
    ext = os.path.splitext(file.filename)[1].lower()
    saved_name = f"{timestamp}_{unique_suffix}{ext}"
    save_path = os.path.join(PHOTO_DIR, saved_name)

    file.save(save_path)

    event = {
        "time": now.strftime("%H:%M"),          # 앱 표시용, 예: "11:37"
        "sound_type": sound_type,                # 예: "KNOCK"
        "confidence": confidence,                # 0.0~1.0, 앱 '신뢰도 X%' 표시용
        "image": saved_name,                     # 예: "20260713_113700_123456.jpg"
        "timestamp": now.isoformat(),
    }
    save_event(event)
    _broadcast("new_event", event)

    print(f"[UPLOAD] {event['time']} {event['sound_type']} {saved_name} (SSE {_sse_client_count()}명에 푸시)")

    return jsonify({"status": "success", **event}), 201


@app.route("/photos", methods=["GET"])
def list_photos():
    """저장된 전체 사진 목록 (최신순)"""
    files = [f for f in os.listdir(PHOTO_DIR) if is_allowed(f)]
    files.sort(reverse=True)
    return jsonify({"count": len(files), "photos": files})


@app.route("/photos/<filename>", methods=["GET"])
def get_photo(filename):
    """
    특정 사진 파일 반환.
    - URL 컨버터를 <path:...>가 아닌 기본 <filename>으로 제한해 '/' 포함 경로를 라우팅 단계에서 차단
    - 파일명에 경로 구분자·상위 이동 문자가 섞여 들어와도 거부 (이중 방어)
    """
    if ("/" in filename or "\\" in filename or ".." in filename
            or filename != os.path.basename(filename)):
        abort(400)
    if not is_allowed(filename):
        abort(400)
    return send_from_directory(PHOTO_DIR, filename)


@app.route("/events", methods=["GET"])
def list_events():
    """
    최근 이벤트 목록 (이력 탭용). 최신순, 기본 10건.
    예: [{"time": "11:37", "sound_type": "KNOCK", "image": "20260713_113700_123456.jpg"}, ...]
    """
    limit = request.args.get("limit", default=10, type=int)
    # 음수를 주면 파이썬 슬라이싱 특성상 "전체에서 뒤 N개 제외"로 동작해버려
    # 의도와 다른 결과가 나가므로 0 이상으로 고정한다.
    limit = max(0, limit)
    events = load_events()
    # timestamp 키가 없는 항목(수동 편집 등)이 섞여 있어도 크래시하지 않도록 .get 사용
    events.sort(key=lambda e: e.get("timestamp", ""), reverse=True)
    return jsonify(events[:limit])


@app.route("/latest", methods=["GET"])
def latest_event():
    """
    가장 최근 이벤트 1건 (홈 탭용).
    예: {"time": "11:37", "sound_type": "KNOCK", "image": "20260713_113700_123456.jpg"}
    앱은 이 응답의 "image" 파일명으로 GET /photos/<image> 를 호출해 실제 사진을 받는다.
    """
    events = load_events()
    if not events:
        return jsonify({"error": "저장된 이벤트가 없습니다"}), 404

    events.sort(key=lambda e: e.get("timestamp", ""), reverse=True)
    return jsonify(events[0])


if __name__ == "__main__":
    # 기본은 debug=False (외부 노출 시 안전). 개발 중 필요하면
    # ECHO_VISION_DEBUG=1 python3 app.py 로 실행.
    debug_mode = os.environ.get("ECHO_VISION_DEBUG") == "1"

    local_ip = get_local_ip()
    print("=" * 50)
    print("Echo Vision 프로토타입 서버 시작 (SSE 지원)")
    print(f"  로컬 접속:      http://localhost:5000")
    print(f"  같은 와이파이:  http://{local_ip}:5000")
    print(f"  SSE 스트림:     http://{local_ip}:5000/stream")
    print("  (ESP32-S3, 폰 앱은 위 '같은 와이파이' 주소로 접속)")
    print("=" * 50)

    # host="0.0.0.0" → 같은 네트워크의 ESP32-S3/폰에서 접근 가능하도록
    # threaded=True → SSE가 연결을 계속 점유하므로 멀티스레드 필수
    app.run(host="0.0.0.0", port=5000, debug=debug_mode, threaded=True)
