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

import io
import json
import os
import queue
import socket
import threading
import time
import uuid
from datetime import datetime

from flask import Flask, Response, abort, jsonify, request, send_from_directory

import audio_analysis

try:
    from PIL import Image, ImageStat
    _PIL_OK = True
except ImportError:
    _PIL_OK = False
    print("[경고] Pillow 미설치 — 크롭 없이 원본 저장됩니다. 설치: pip install pillow")

app = Flask(__name__)

# 업로드 파일 크기 제한 (10MB). 초과 시 자동으로 413 응답.
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PHOTO_DIR = os.path.join(BASE_DIR, "photos")
AUDIO_DIR = os.path.join(BASE_DIR, "audio")
EVENTS_FILE = os.path.join(BASE_DIR, "events.json")
os.makedirs(PHOTO_DIR, exist_ok=True)
os.makedirs(AUDIO_DIR, exist_ok=True)

ALLOWED_EXT = {".jpg", ".jpeg", ".png"}
ALLOWED_AUDIO_EXT = {".wav", ".mp3", ".m4a", ".aac", ".ogg", ".flac"}

# 이 소음 종류일 때만 AI 상황 분석(audio_analysis.analyze_threat_audio)을 트리거한다.
# KNOCK/DOORBELL/NORMAL 등은 절대 이 파이프라인을 호출하지 않는다 (불필요한 API 호출·비용 방지).
THREAT_SOUND_TYPES = {"IMPACT", "EMERGENCY"}

# ---------------------------------------------------------------
# 외시경 영역 크롭 (크롭툴 build v15 확정값)
# ---------------------------------------------------------------
# 좌표는 SVGA(800x600) 프레임 기준. 펌웨어 config.h의
# CAPTURE_FRAME_SIZE = FRAMESIZE_SVGA 와 일치해야 한다.
#
# 펌웨어 해상도를 바꾸면 이 좌표는 무효가 된다. 다만 그렇게 되면 사진이
# 엉뚱한 영역으로 잘리면서도 에러는 안 나는 '조용한 실패'가 되므로,
# 업로드된 이미지 크기를 매번 확인해서 다르면 크롭을 건너뛴다.
CROP_ENABLED = True
CROP_SOURCE_SIZE = (800, 600)        # 이 해상도일 때만 크롭 적용
CROP_BOX = (322, 197, 552, 414)      # (left, top, right, bottom) → 230x217
CROP_JPEG_QUALITY = 90
BLANK_STDDEV_THRESHOLD = 10   # 이보다 균일하면 빈 프레임으로 간주

# [2026-08-11] 잘린 프레임(하단 단색) 검출.
#
# 실측: 위쪽 얇은 띠만 정상이고 나머지가 통째로 흰색인 사진이 올라왔다.
# 이건 JPEG 엔트로피 데이터가 중간에 끊겨, 디코더가 남은 블록을 단색으로
# 채운 결과다. 그런데 위쪽에 실제 내용이 있어 전체 표준편차가 10을 넘으므로
# BLANK_STDDEV_THRESHOLD 검사를 그대로 통과한다.
#
# 판별: '아래에서부터 연속으로 완전 균일한 행'의 비율.
# 잘린 프레임은 절단 지점부터 끝까지 픽셀값이 정확히 동일하다.
# 정상 사진은 어두운 비네팅 영역에도 센서 노이즈가 있어 완전 균일한 행이
# 연속으로 쌓이지 않는다.
#
# ROW_FLAT_PTP: 한 행의 (최댓값-최솟값)이 이 값 이하이면 '균일한 행'.
#   0으로 두면 JPEG 양자화 노이즈에 걸려 놓칠 수 있어 2로 완화.
# TRUNCATED_TAIL_RATIO: 하단 균일 행이 전체 높이의 이 비율 이상이면 잘림 판정.
#   230x217 크롭 기준 0.25 = 약 54행 연속. 정상 사진에서 이만큼 연속으로
#   완전 균일한 경우는 관측되지 않았다. 오탐이 나면 이 값을 올릴 것.
ROW_FLAT_PTP = 2
TRUNCATED_TAIL_RATIO = 0.25

# [2026-08-11] 검사 불합격 사진은 앱에 제공하지 않는다.
#
# 그동안은 플래그만 남기고 사진은 그대로 제공했는데, 그러면 앱이 플래그를
# 확인하지 않는 한 깨진 사진이 사용자에게 그대로 보인다. 서버 단에서 막는다.
#
# 불합격 사진은 지우지 않고 photos_rejected/ 로 옮긴다.
#   - PHOTO_DIR 밖이므로 /photos 목록에도, /photos/<name> 제공에도 잡히지 않는다
#     (별도 차단 코드가 필요 없다 — 파일이 그 경로에 없으면 그만이다)
#   - 원인 분석용으로는 남는다. 오늘처럼 깨진 유형을 새로 발견하려면 실물이 필요하다
# 이벤트의 image는 None이 되고, 앱은 사진 자리에 '사진 확보 실패'를 표시하면 된다.
# 알림 자체는 정상 발송한다 — 소리는 실제로 났으므로 알리는 것이 맞다.
REJECT_BAD_PHOTOS = True
REJECTED_DIR = os.path.join(BASE_DIR, "photos_rejected")
os.makedirs(REJECTED_DIR, exist_ok=True)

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


def is_allowed_audio(filename: str) -> bool:
    ext = os.path.splitext(filename)[1].lower()
    return ext in ALLOWED_AUDIO_EXT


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


def _trailing_flat_rows(gray_img) -> int:
    """이미지 하단에서부터 연속으로 '완전 균일한' 행이 몇 개인지 센다.

    잘린 JPEG는 절단 지점부터 끝까지 디코더가 단색으로 채우므로,
    하단에 완전 균일한 행이 길게 이어진다. 이 길이가 잘림의 지표다.

    numpy 없이 동작해야 하므로(서버가 flask·pillow만 자동 설치) 바이트
    슬라이싱으로 행별 최대-최소를 구한다. 230x217이면 5만 픽셀 수준이라
    순수 파이썬으로도 수 ms면 끝난다.
    """
    w, h = gray_img.size
    if w == 0 or h == 0:
        return 0
    data = gray_img.tobytes()          # 그레이스케일 = 픽셀당 1바이트
    count = 0
    for y in range(h - 1, -1, -1):     # 맨 아래 행부터 위로
        row = data[y * w:(y + 1) * w]
        if max(row) - min(row) <= ROW_FLAT_PTP:
            count += 1
        else:
            break                      # 연속이 끊기면 종료
    return count


def _inspect_frame(img) -> dict:
    """프레임 품질 검사: 빈 프레임(전체 균일) + 잘린 프레임(하단 단색).

    두 가지는 원인이 같지만(센서/DMA가 완성 안 된 프레임을 내보냄) 나타나는
    모양이 달라 검사도 따로 해야 한다.
      - 빈 프레임 : 전체가 균일      → 전체 표준편차로 판별
      - 잘린 프레임: 위쪽만 정상      → 하단 연속 균일 행으로 판별
    """
    gray = img.convert("L")
    stddev = ImageStat.Stat(gray).stddev[0]
    blank = stddev < BLANK_STDDEV_THRESHOLD

    h = gray.size[1]
    tail = _trailing_flat_rows(gray)
    tail_ratio = (tail / h) if h else 0.0
    truncated = (not blank) and tail_ratio >= TRUNCATED_TAIL_RATIO

    return {"blank": blank, "stddev": stddev,
            "truncated": truncated, "tail_rows": tail, "tail_ratio": tail_ratio,
            "bad": blank or truncated}


def save_photo_cropped(raw: bytes, save_path: str) -> dict:
    """
    업로드된 JPEG를 외시경 영역으로 잘라 저장한다.

    크롭이 불가능하거나 실패하면 '원본을 그대로 저장'한다.
    사진이 아예 안 남는 것보다는 원본이라도 남는 게 낫고,
    조용히 잘못 잘린 사진이 쌓이는 것도 막아야 하기 때문이다.

    반환: {"cropped": bool, "size": (w, h) 또는 None, "reason": str}
    """
    def _save_raw():
        with open(save_path, "wb") as f:
            f.write(raw)

    _CLEAN = {"blank": False, "stddev": None, "truncated": False,
              "tail_rows": None, "tail_ratio": None, "bad": False}

    if not CROP_ENABLED:
        _save_raw()
        return {"cropped": False, "size": None, "reason": "크롭 비활성", **_CLEAN}

    if not _PIL_OK:
        _save_raw()
        return {"cropped": False, "size": None, "reason": "Pillow 미설치", **_CLEAN}

    try:
        img = Image.open(io.BytesIO(raw))
        src_size = img.size

        if src_size != CROP_SOURCE_SIZE:
            # 예상과 다른 해상도 → 좌표가 안 맞으므로 크롭하지 않는다.
            # 다만 품질 검사는 원본에라도 해둔다(잘린 프레임을 놓치지 않도록).
            _save_raw()
            try:
                info = _inspect_frame(img)
            except Exception:
                info = dict(_CLEAN)
            return {"cropped": False, "size": src_size,
                    "reason": f"해상도 불일치(기대 {CROP_SOURCE_SIZE})", **info}

        cropped = img.crop(CROP_BOX)

        # [2026-08-10] 빈 프레임 검출 / [2026-08-11] 잘린 프레임 검출.
        #
        # ESP32가 보낸 원본은 정상 크기(12~20KB)인데, 프레임 아래쪽이 통째로
        # 비어 있어 크롭 영역만 백색인 경우가 있었다. 기기 쪽 크기 검사로는
        # 원본이 정상이라 걸러지지 않는다.
        #
        # 두 유형을 모두 본다 (_inspect_frame):
        #   빈 프레임  - 전체 표준편차 < 10 (실측: 백색 0.0 / 정상 63~89)
        #   잘린 프레임 - 하단 연속 균일 행 비율 >= 0.25
        #     (전체 편차는 10을 넘어 통과하므로 별도 검사가 필요했다)
        # 저장은 하되 플래그를 남겨 앱·라벨링에서 걸러낼 수 있게 한다.
        info = _inspect_frame(cropped)

        cropped.save(save_path, "JPEG", quality=CROP_JPEG_QUALITY)
        w = CROP_BOX[2] - CROP_BOX[0]
        h = CROP_BOX[3] - CROP_BOX[1]
        return {"cropped": True, "size": (w, h), "reason": "", **info}

    except Exception as e:
        _save_raw()
        return {"cropped": False, "size": None, "reason": f"크롭 실패: {e}", **_CLEAN}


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
    # [계측] 서버 처리 시간. ESP32가 재는 POST 시간(연결+업로드+응답)과 대조해서
    # 지연이 서버 안에서 나는지 네트워크 구간에서 나는지 가른다.
    # 주의: Flask 핸들러 진입 시점은 이미 요청 본문 수신이 끝난 뒤다.
    #       즉 여기서 재는 건 '수신 완료 후 처리 시간'이고, 업로드 전송 시간은 포함되지 않는다.
    t_handler_start = time.time()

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

    # 오디오 AI(나유찬) 쪽에서 IMPACT/EMERGENCY로 판단한 이벤트는, 그 직전 10초
    # 분량의 오디오를 함께 첨부해 보낼 수 있다 (multipart key="audio", 선택 필드).
    # KNOCK/DOORBELL/NORMAL 등에는 오디오를 붙이지 않아도 된다 — 어차피 이
    # 파이프라인은 THREAT_SOUND_TYPES가 아니면 호출되지 않는다.
    audio_file = request.files.get("audio")
    audio_saved_name = None
    audio_path = None
    if audio_file is not None and audio_file.filename:
        if is_allowed_audio(audio_file.filename):
            audio_ext = os.path.splitext(audio_file.filename)[1].lower()
            audio_saved_name = f"{timestamp}_{unique_suffix}{audio_ext}"
            audio_path = os.path.join(AUDIO_DIR, audio_saved_name)
            audio_file.save(audio_path)
        else:
            print(f"[안내] 허용되지 않는 오디오 형식 수신: '{audio_file.filename}' "
                  f"(허용: {sorted(ALLOWED_AUDIO_EXT)}) — 오디오 없이 처리")

    raw = file.read()
    t_before_save = time.time()
    crop_info = save_photo_cropped(raw, save_path)

    # [2026-08-11] 검사 불합격 시 사진을 앱 제공 경로에서 빼낸다.
    # 파일을 PHOTO_DIR 밖으로 옮기면 /photos 목록과 /photos/<name> 제공이
    # 자동으로 막힌다. 옮기기가 실패해도 이벤트의 image는 None으로 두어
    # 앱이 깨진 사진을 요청하지 않게 한다(요청해도 404).
    photo_name = saved_name
    rejected_as = None
    if REJECT_BAD_PHOTOS and crop_info.get("bad"):
        photo_name = None
        try:
            os.replace(save_path, os.path.join(REJECTED_DIR, saved_name))
            rejected_as = saved_name
        except OSError as e:
            print(f"[WARN] 불합격 사진 격리 실패({saved_name}): {e}")

    t_after_save = time.time()

    event = {
        # AI 상황 분석(ai_summary/ai_summary_failed) SSE 메시지와 이 이벤트를
        # 짝짓기 위한 식별자. THREAT_SOUND_TYPES가 아니면 쓰이지 않는다.
        "event_id": uuid.uuid4().hex,
        "time": now.strftime("%H:%M"),          # 앱 표시용, 예: "11:37"
        "sound_type": sound_type,                # 예: "KNOCK"
        "confidence": confidence,                # 0.0~1.0, 앱 '신뢰도 X%' 표시용
        # 검사 불합격 시 None. 앱은 이 값이 없으면 사진 자리에
        # '사진 확보 실패'를 표시할 것 (알림·소리 종류는 그대로 유효하다).
        "image": photo_name,
        # 오디오 미첨부 시 None. THREAT_SOUND_TYPES 이벤트라도 오디오가
        # 없으면 AI 상황 분석은 건너뛴다(분석할 대상이 없으므로).
        "audio": audio_saved_name,
        "timestamp": now.isoformat(),
        "cropped": crop_info["cropped"],         # 외시경 영역 크롭 적용 여부
        "blank": crop_info.get("blank", False),  # 빈 프레임(전체 백색) 의심
        "truncated": crop_info.get("truncated", False),  # 잘린 프레임(하단 단색) 의심
        # blank/truncated 중 하나라도 참이면 True. 앱이 볼 단일 플래그.
        "photo_bad": crop_info.get("bad", False),
        # 격리된 파일명(분석용). 앱은 무시해도 된다 — 제공되지 않는 경로다.
        "rejected_file": rejected_as,
    }
    save_event(event)
    t_after_event = time.time()

    # [계측] 단계별로 나눠 찍는다. 어느 단계가 느린지 바로 보이게.
    #   총합이 ESP32의 POST 시간(예: 1049ms)보다 훨씬 작으면
    #   → 지연은 서버가 아니라 네트워크 구간(연결 수립·전송)에 있다.
    print(f"[TIMING] 서버 처리 {(t_after_event - t_handler_start)*1000:.0f}ms "
          f"(크롭·저장 {(t_after_save - t_before_save)*1000:.0f}ms / "
          f"이벤트기록 {(t_after_event - t_after_save)*1000:.0f}ms / "
          f"{len(raw)}B)")

    # [2026-08-08 성능 수정] SSE 방송을 '응답 전송 이후'로 미룬다.
    #
    # 기존: _broadcast() → return  순서였다.
    #   ESP32는 아직 201 응답을 기다리는 중인데 앱이 곧바로 GET /photos/<image>로
    #   사진을 내려받기 시작해, 같은 AP(폰 핫스팟)의 하향 대역을 함께 쓰게 된다.
    #   그 결과 ESP32의 TCP ACK가 AP 버퍼에서 밀려 POST 완료가 늦어졌다.
    #   실측: 앱 연결 시 POST 10건 전부 3.2초 이상 / 앱 종료 시 13건 중 7건이 1초 미만.
    #
    # 변경: call_on_close로 응답을 다 보낸 뒤에 방송한다.
    #   앱 알림은 수십 ms 늦어질 뿐이고, ESP32의 전송 구간은 깨끗해진다.
    response = jsonify({"status": "success", **event})

    @response.call_on_close
    def _push_after_response():
        _broadcast("new_event", event)
        if crop_info["cropped"]:
            crop_msg = f"크롭 {crop_info['size'][0]}x{crop_info['size'][1]}"
        else:
            crop_msg = f"원본({crop_info['reason']})"
        # 경고는 크롭 여부와 무관하게 붙인다 — 해상도가 어긋나 크롭을 건너뛴
        # 경우에도 잘린 프레임은 잡아야 하기 때문.
        if crop_info.get("blank"):
            crop_msg += f" ⚠ 빈 프레임 의심(편차 {crop_info['stddev']:.1f})"
        elif crop_info.get("truncated"):
            crop_msg += (f" ⚠ 잘린 프레임 의심"
                         f"(하단 균일 {crop_info['tail_rows']}행"
                         f" = {crop_info['tail_ratio']*100:.0f}%"
                         f", 편차 {crop_info['stddev']:.1f})")
        if photo_name is None:
            crop_msg += " → 사진 제공 차단(photos_rejected/로 격리)"
        print(f"[UPLOAD] {event['time']} {event['sound_type']} {saved_name} "
              f"{crop_msg} (SSE {_sse_client_count()}명에 푸시)")

        # [AI 상황 분석] THREAT_SOUND_TYPES(IMPACT/EMERGENCY)이고 오디오가
        # 첨부된 경우에만 트리거한다. 응답은 이미 클라이언트로 나간 뒤이므로
        # (call_on_close) 여기서 스레드를 새로 띄워도 /upload 응답 지연은 없다.
        # 스레드 자체는 daemon=True라 여기서 join하지 않는다(블로킹 금지).
        if sound_type in THREAT_SOUND_TYPES:
            if audio_path:
                threading.Thread(
                    target=audio_analysis.analyze_threat_audio,
                    args=(event["event_id"], audio_path),
                    daemon=True,
                ).start()
            else:
                print(f"[AI분석] {event['event_id']} {sound_type} 이벤트지만 "
                      f"오디오가 첨부되지 않아 분석을 건너뜁니다")

    return response, 201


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
    if CROP_ENABLED and _PIL_OK:
        w = CROP_BOX[2] - CROP_BOX[0]
        h = CROP_BOX[3] - CROP_BOX[1]
        print(f"  크롭:           {CROP_BOX} -> {w}x{h} "
              f"(원본 {CROP_SOURCE_SIZE[0]}x{CROP_SOURCE_SIZE[1]} 기준)")
    else:
        print("  크롭:           비활성 (원본 저장)")
    print("=" * 50)

    # host="0.0.0.0" → 같은 네트워크의 ESP32-S3/폰에서 접근 가능하도록
    # threaded=True → SSE가 연결을 계속 점유하므로 멀티스레드 필수
    app.run(host="0.0.0.0", port=5000, debug=debug_mode, threaded=True)
