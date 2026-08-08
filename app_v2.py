"""
Echo Vision - 2단계 서버 (SSE 푸시)
발표자료 3계층 아키텍처의 2차(서버) 계층.
1단계 프로토타입(app.py)과 별도 파일 — app.py는 데이터 수집용으로 계속 사용 가능.

1단계 대비 추가된 것:
  1) SSE 실시간 푸시     — 앱이 폴링하지 않고, 이벤트 발생 즉시 서버가 밀어줌 (목표: 판별→알림 600ms)
  2) Emergency Bypass    — sound_type=EMERGENCY 시 emergency=true 플래그로 앱에 강제 최고강도 지시
  3) 체류 확인(loiter)   — 앱 비전 판정 결과를 서버에 보고, 전 클라이언트에 동기화
  4) 이력 자동 정리      — 오래된 이벤트·사진 자동 삭제 (기본 100건 유지)
  5) 메모리 우선 저장    — 매 요청 파일 IO 제거, 재시작 시 파일에서 자동 복원

이벤트 단위: 사진 1장 = 이벤트 1건 (단순 구조)

엔드포인트:
  POST /upload                  - 스냅샷 업로드(+신뢰도 선택) → 이벤트 생성 → SSE 푸시
  GET  /stream                  - SSE 스트림. 앱이 연결을 열어두면 이벤트를 즉시 수신
  POST /events/<id>/loiter      - 앱이 체류 확인 완료를 보고 → 다른 연결에도 SSE 전파
  GET  /events                  - 최근 이벤트 목록 (재연결 직후 놓친 이벤트 복구용)
  GET  /events/<id>             - 특정 이벤트 상세
  GET  /latest                  - 가장 최근 이벤트 1건
  GET  /photos/<name>           - 사진 파일
  GET  /health                  - 서버 상태 (SSE 연결 수 포함)

실행:
  python3 app_v2.py
  ECHO_VISION_DEBUG=1 python3 app_v2.py   # 디버그 모드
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
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024  # 10MB

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PHOTO_DIR = os.path.join(BASE_DIR, "photos_v2")
EVENTS_FILE = os.path.join(BASE_DIR, "events_v2.json")
os.makedirs(PHOTO_DIR, exist_ok=True)

ALLOWED_EXT = {".jpg", ".jpeg", ".png"}
KNOWN_SOUND_TYPES = {"KNOCK", "DOORBELL", "IMPACT", "EMERGENCY", "NORMAL", "UNKNOWN"}

MAX_EVENTS_RETAINED = 100     # 초과 시 오래된 이벤트·사진 자동 삭제
SSE_KEEPALIVE_SEC = 15        # 연결 유지 확인 주기

# ---------------------------------------------------------------
# 이벤트 저장소 — 메모리 우선(속도), 파일 백업(재시작 복원)
# ---------------------------------------------------------------
_store_lock = threading.Lock()
_events: dict = {}        # event_id -> event dict
_event_order: list = []   # event_id 시간순 목록 (오래된 것부터)


def _persist():
    """현재 메모리 상태를 파일로 백업 (원자적 쓰기). 반드시 _store_lock 안에서 호출."""
    snapshot = [_events[eid] for eid in _event_order]
    tmp = EVENTS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)
    os.replace(tmp, EVENTS_FILE)


def _restore():
    """서버 시작 시 파일에서 이벤트 복원. 손상돼 있어도 죽지 않음."""
    if not os.path.exists(EVENTS_FILE):
        return
    try:
        with open(EVENTS_FILE, "r", encoding="utf-8") as f:
            content = f.read().strip()
            if not content:
                return
            data = json.loads(content)
            if not isinstance(data, list):
                print("[경고] events_v2.json이 리스트가 아님, 무시합니다")
                return
            for ev in data:
                if isinstance(ev, dict) and "event_id" in ev:
                    _events[ev["event_id"]] = ev
                    _event_order.append(ev["event_id"])
        print(f"[복원] 이벤트 {len(_event_order)}건 로드")
    except (json.JSONDecodeError, OSError) as e:
        print(f"[경고] events_v2.json 복원 실패, 빈 상태로 시작: {e}")


def _cleanup_old_events():
    """보관 한도 초과분 삭제 (이벤트 + 연결된 사진 파일). 반드시 _store_lock 안에서 호출."""
    while len(_event_order) > MAX_EVENTS_RETAINED:
        old_id = _event_order.pop(0)
        old_event = _events.pop(old_id, None)
        if old_event and old_event.get("image"):
            try:
                os.remove(os.path.join(PHOTO_DIR, old_event["image"]))
            except OSError:
                pass  # 이미 없으면 무시


# ---------------------------------------------------------------
# SSE 브로드캐스터 — 연결된 모든 앱에 이벤트 푸시
# ---------------------------------------------------------------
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


# ---------------------------------------------------------------
# 유틸
# ---------------------------------------------------------------
def is_allowed(filename: str) -> bool:
    return os.path.splitext(filename)[1].lower() in ALLOWED_EXT


def parse_confidence(raw) -> float:
    """오디오 AI 분류 신뢰도(0.0~1.0). 미전송·잘못된 값이면 1.0(확신)으로 간주. (app.py와 동일 규칙)"""
    if raw is None or str(raw).strip() == "":
        return 1.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 1.0
    return max(0.0, min(1.0, value))


def get_local_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except OSError:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


def _public_event(ev: dict) -> dict:
    """앱에 내려줄 이벤트 형태 (스키마 명시 목적의 함수)."""
    return {
        "event_id": ev["event_id"],
        "time": ev["time"],                    # "11:37" — 앱 표시용
        "sound_type": ev["sound_type"],        # "KNOCK" 등
        "confidence": ev.get("confidence", 1.0),  # 0.0~1.0, 앱 '신뢰도 X%' 표시용
        "emergency": ev["emergency"],          # true면 앱은 채널 설정 무시, 전 채널 최고강도
        "image": ev["image"],                  # 스냅샷 파일명
        "loiter_confirmed": ev["loiter_confirmed"],  # 체류 확인 여부 (앱 비전 판정 후 갱신)
        "timestamp": ev["timestamp"],
    }


# ---------------------------------------------------------------
# 공통 헤더 / 에러
# ---------------------------------------------------------------
@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return response


@app.errorhandler(413)
def file_too_large(e):
    return jsonify({"error": "파일이 너무 큽니다 (최대 10MB)"}), 413


# ---------------------------------------------------------------
# 엔드포인트
# ---------------------------------------------------------------
@app.route("/health", methods=["GET"])
def health():
    with _store_lock:
        event_count = len(_event_order)
    return jsonify({
        "status": "ok",
        "time": datetime.now().isoformat(),
        "events_stored": event_count,
        "sse_clients": _sse_client_count(),
    })


@app.route("/upload", methods=["POST"])
def upload_snapshot():
    """
    ESP32-S3 스냅샷 업로드. 사진 1장 = 이벤트 1건 생성 → SSE 'new_event' 즉시 푸시.

    curl 예시:
      curl -X POST -F "photo=@a.jpg" -F "sound_type=KNOCK" http://<IP>:5000/upload
    """
    if "photo" not in request.files:
        return jsonify({"error": "'photo' 필드가 없습니다"}), 400
    file = request.files["photo"]
    if file.filename == "":
        return jsonify({"error": "파일명이 비어있습니다"}), 400
    if not is_allowed(file.filename):
        return jsonify({"error": "허용되지 않는 파일 형식입니다 (.jpg/.jpeg/.png)"}), 400

    now = datetime.now()
    saved_name = f"{now.strftime('%Y%m%d_%H%M%S_%f')}_{uuid.uuid4().hex[:6]}{os.path.splitext(file.filename)[1].lower()}"
    file.save(os.path.join(PHOTO_DIR, saved_name))

    sound_type = request.form.get("sound_type", "").strip().upper() or "UNKNOWN"
    if sound_type not in KNOWN_SOUND_TYPES:
        print(f"[안내] 등록되지 않은 sound_type 수신: '{sound_type}' (허용 목록: {sorted(KNOWN_SOUND_TYPES)})")

    # 오디오 AI 분류 신뢰도. 미전송이면 1.0(확신)으로 간주 (앱 신뢰도 표시용)
    confidence = parse_confidence(request.form.get("confidence"))

    ev = {
        "event_id": uuid.uuid4().hex[:12],
        "time": now.strftime("%H:%M"),
        "sound_type": sound_type,
        "confidence": confidence,
        # Emergency Bypass: 화재경보 분류 시 앱이 채널 설정을 무시하고 전 채널 최고강도 강제
        "emergency": sound_type == "EMERGENCY",
        "image": saved_name,
        "loiter_confirmed": False,
        "timestamp": now.isoformat(),
    }
    with _store_lock:
        _events[ev["event_id"]] = ev
        _event_order.append(ev["event_id"])
        _cleanup_old_events()
        _persist()
        result = _public_event(ev)

    _broadcast("new_event", result)
    tag = " *** EMERGENCY ***" if result["emergency"] else ""
    print(f"[새 이벤트] {result['time']} {result['sound_type']} {result['event_id']}{tag}")
    return jsonify({"status": "success", **result}), 201


@app.route("/events/<event_id>/loiter", methods=["POST"])
def confirm_loiter(event_id):
    """
    앱(TFLite 비전)이 0/2/4초 스냅샷 모두 Person으로 판정했을 때 체류 확인을 보고.
    같은 계정의 다른 기기·재연결 클라이언트에도 상태가 전파되도록 SSE로 브로드캐스트.
    """
    with _store_lock:
        ev = _events.get(event_id)
        if ev is None:
            return jsonify({"error": f"존재하지 않는 event_id: {event_id}"}), 404
        ev["loiter_confirmed"] = True
        _persist()
        result = _public_event(ev)
    _broadcast("loiter_confirmed", result)
    print(f"[체류 확인] {event_id}")
    return jsonify({"status": "success", **result}), 200


@app.route("/stream", methods=["GET"])
def sse_stream():
    """
    SSE 스트림. 앱은 이 연결을 한 번 열어두면 이벤트 발생 시 즉시 수신한다.
    메시지 형식 (data 필드에 JSON):
      {"type": "new_event" | "loiter_confirmed", ...이벤트 필드}
    keepalive: 15초마다 주석 라인(': keepalive') 전송 — 중간 장비의 유휴 연결 끊김 방지.
    앱 쪽은 연결이 끊기면 재연결 후 GET /events 로 놓친 이벤트를 복구한다.
    """
    client_q: queue.Queue = queue.Queue(maxsize=100)
    with _sse_lock:
        _sse_clients.append(client_q)
    print(f"[SSE] 클라이언트 연결 (현재 {_sse_client_count()}명)")

    def generate():
        try:
            # 연결 직후 확인용 인사 메시지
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


@app.route("/events", methods=["GET"])
def list_events():
    """최근 이벤트 목록 (최신순, 기본 10건). SSE 재연결 직후 놓친 이벤트 복구용."""
    limit = request.args.get("limit", default=10, type=int)
    # 음수를 주면 파이썬 슬라이싱 특성상 "전체에서 뒤 N개 제외"로 동작해버려
    # 의도와 다른 결과가 나가므로 0 이상으로 고정한다.
    limit = max(0, limit)
    with _store_lock:
        recent_ids = list(reversed(_event_order))[:limit]
        result = [_public_event(_events[eid]) for eid in recent_ids]
    return jsonify(result)


@app.route("/events/<event_id>", methods=["GET"])
def get_event(event_id):
    """특정 이벤트 상세 (이력 탭에서 개별 조회용)."""
    with _store_lock:
        ev = _events.get(event_id)
        if ev is None:
            return jsonify({"error": f"존재하지 않는 event_id: {event_id}"}), 404
        return jsonify(_public_event(ev))


@app.route("/latest", methods=["GET"])
def latest_event():
    """가장 최근 이벤트 1건 (홈 탭용)."""
    with _store_lock:
        if not _event_order:
            return jsonify({"error": "저장된 이벤트가 없습니다"}), 404
        return jsonify(_public_event(_events[_event_order[-1]]))


@app.route("/photos/<filename>", methods=["GET"])
def get_photo(filename):
    """사진 파일 반환. 경로 탐색 이중 차단."""
    if ("/" in filename or "\\" in filename or ".." in filename
            or filename != os.path.basename(filename)):
        abort(400)
    if not is_allowed(filename):
        abort(400)
    return send_from_directory(PHOTO_DIR, filename)


# ---------------------------------------------------------------
# 시작
# ---------------------------------------------------------------
_restore()

if __name__ == "__main__":
    debug_mode = os.environ.get("ECHO_VISION_DEBUG") == "1"
    local_ip = get_local_ip()
    print("=" * 50)
    print("Echo Vision 2단계 서버 시작 (SSE 푸시)")
    print(f"  로컬 접속:      http://localhost:5000")
    print(f"  같은 와이파이:  http://{local_ip}:5000")
    print(f"  SSE 스트림:     http://{local_ip}:5000/stream")
    print("=" * 50)
    # threaded=True: SSE는 연결을 계속 점유하므로 멀티스레드 필수
    app.run(host="0.0.0.0", port=5000, debug=debug_mode, threaded=True)
