"""
Echo Vision - IMPACT/EMERGENCY 이벤트 오디오 AI 상황 분석.
용도: TinyML이 IMPACT(위협) 또는 EMERGENCY(위급)로 판단한 순간의 오디오를
      국내 AI 서비스로 분석해 "이 소리가 어떤 상황인지"를 한국어 한 문장으로
      요약하고, 결과를 SSE(`ai_summary` / `ai_summary_failed`)로 앱에 전달한다.

절대 지키는 설계 제약:
  - 오디오는 "대화 내용을 텍스트로 복원(STT)"하지 않는다. 소리의 "종류"만
    분류한다 (Cochl.Sense). 통신비밀보호법상 "대화 내용" 침해 리스크를 낮추기 위함.
  - 해외 서버/API는 절대 쓰지 않는다 (Cochl.Sense, CLOVA Studio 모두 국내 서비스).
  - API 키는 서버 환경변수(.env)로만 관리한다. 코드에 하드코딩 금지.
  - analyze_threat_audio()는 반드시 별도 스레드에서 호출한다 (블로킹 금지).
    app.py의 /upload 응답을 지연시키면 안 된다.

API 키가 비어 있으면(COCHL_API_KEY / CLOVA_API_KEY 미설정) 목업 모드로 동작해,
실제 API 없이도 개발 초기 앱 쪽과 병렬 작업이 가능하다.
"""

import os
import random
import time

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_ENV_FILE = os.path.join(BASE_DIR, ".env")


def _load_env_file():
    """.env 파일을 읽어 os.environ에 채워 넣는다 (이미 설정된 값은 덮어쓰지 않음).

    python-dotenv 의존성을 새로 추가하지 않기 위해 최소 파서로 직접 구현.
    """
    if not os.path.exists(_ENV_FILE):
        return
    with open(_ENV_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key:
                os.environ.setdefault(key, value)


_load_env_file()

COCHL_API_KEY = os.environ.get("COCHL_API_KEY", "").strip()
CLOVA_API_KEY = os.environ.get("CLOVA_API_KEY", "").strip()
CLOVA_API_URL = os.environ.get("CLOVA_API_URL", "").strip()

# 둘 중 하나라도 비어 있으면 실제 API를 호출할 수 없으므로 목업 모드로 동작.
MOCK_MODE = not (COCHL_API_KEY and CLOVA_API_KEY and CLOVA_API_URL)

# 앱은 15초 이상에서 자체적으로 타임아웃 처리하므로, 서버는 그보다 짧게
# 10초 안에 성공/실패를 확정해서 보내주는 편이 낫다.
PIPELINE_TIMEOUT_SEC = 10.0

MOCK_SUMMARIES = [
    "문을 강하게 두드리는 소리와 함께 다급한 음성이 감지되었습니다.",
    "지속적인 충격음이 반복적으로 감지되었습니다.",
    "높은 강도의 소리와 함께 사람의 목소리가 감지되었습니다.",
]


def call_cochl_sense(audio_path: str, timeout: float = 6.0) -> list:
    """
    Cochl.Sense API 호출.
    반환 예: [{"label": "impact", "confidence": 0.91, "time": 2.3},
              {"label": "distressed_voice", "confidence": 0.77, "time": 4.1}]
    실패 시 예외를 발생시킨다 (호출부인 analyze_threat_audio에서 처리).
    """
    if not COCHL_API_KEY:
        raise RuntimeError("COCHL_API_KEY가 설정되지 않았습니다")

    # TODO: 아래 엔드포인트/요청 형식은 Cochl.Sense 공식 문서를 기준으로 한
    #   임시 뼈대다. 실제 키가 발급되면 최신 공식 문서(엔드포인트 URL,
    #   인증 헤더 이름, 요청/응답 JSON 스키마)를 반드시 재확인하고 맞출 것.
    url = "https://api.cochl.ai/sense/v1/predictions:predictSync"
    headers = {"X-API-KEY": COCHL_API_KEY}
    with open(audio_path, "rb") as f:
        files = {"audio_file": f}
        resp = requests.post(url, headers=headers, files=files, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()

    events = []
    for tag in data.get("tags", []):
        events.append({
            "label": tag.get("name", "unknown"),
            "confidence": tag.get("probability", 0.0),
            "time": tag.get("start_time", 0.0),
        })
    return events


def call_clova_summary(sound_events: list, timeout: float = 6.0) -> str:
    """
    CLOVA Studio API 호출.
    sound_events를 프롬프트에 넣어 한국어 한 문장 요약을 생성한다.
    반환 예: "문을 강하게 두드리는 소리와 함께 다급한 음성이 감지되었습니다."
    실패 시 예외를 발생시킨다 (호출부인 analyze_threat_audio에서 처리).
    """
    if not CLOVA_API_KEY or not CLOVA_API_URL:
        raise RuntimeError("CLOVA_API_KEY/CLOVA_API_URL이 설정되지 않았습니다")

    events_text = ", ".join(
        f"{e.get('label')}(신뢰도 {e.get('confidence', 0):.0%})" for e in sound_events
    ) or "특이 소리 없음"

    # TODO: 아래 요청 스키마는 CLOVA Studio 공식 문서를 기준으로 한 임시
    #   뼈대다(Chat Completions 형태 가정). 실제 키가 발급되면 사용할 모델의
    #   최신 공식 문서(엔드포인트 URL, 요청/응답 JSON 스키마)를 반드시 재확인할 것.
    headers = {
        "Authorization": f"Bearer {CLOVA_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "messages": [
            {"role": "system", "content": "너는 소리 이벤트 분류 결과를 한국어 한 문장으로 요약하는 보안 알림 도우미다. 대화 내용을 추측하지 말고 소리의 종류와 상황만 서술해라."},
            {"role": "user", "content": f"다음 소리 감지 결과를 한국어 한 문장으로 요약해줘: {events_text}"},
        ],
        "topP": 0.8,
        "temperature": 0.3,
        "maxTokens": 128,
    }
    resp = requests.post(CLOVA_API_URL, headers=headers, json=payload, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    return data["result"]["message"]["content"].strip()


def _mock_pipeline() -> str:
    """실제 API 없이 흐름을 검증하기 위한 목업. 2~4초 지연 후 임의 요약 반환."""
    time.sleep(random.uniform(2.0, 4.0))
    return random.choice(MOCK_SUMMARIES)


def analyze_threat_audio(event_id: str, audio_path: str) -> None:
    """
    IMPACT/EMERGENCY 이벤트의 오디오를 분석해 결과를 SSE로 브로드캐스트하는
    진입점. 반드시 별도 스레드에서 호출할 것 (블로킹 금지).

    성공: {"type": "ai_summary", "event_id": ..., "summary": "..."}
    실패/타임아웃: {"type": "ai_summary_failed", "event_id": ...}
    """
    # 지연 임포트: app.py가 이 모듈을 임포트하므로, 모듈 최상단에서
    # app을 다시 임포트하면 순환 참조가 된다. 이 함수는 백그라운드 스레드에서
    # app이 이미 완전히 로드된 뒤에만 호출되므로 함수 내부 임포트로 회피한다.
    from app import _broadcast

    # 테스트용: 환경변수로 강제 실패 경로를 검증할 수 있게 한다.
    force_fail = os.environ.get("ECHO_VISION_FORCE_AI_FAIL") == "1"

    started = time.monotonic()
    try:
        if force_fail:
            raise RuntimeError("ECHO_VISION_FORCE_AI_FAIL=1로 강제 실패 처리됨 (테스트용)")

        if MOCK_MODE:
            summary = _mock_pipeline()
        else:
            remaining = PIPELINE_TIMEOUT_SEC - (time.monotonic() - started)
            sound_events = call_cochl_sense(audio_path, timeout=max(1.0, remaining))
            remaining = PIPELINE_TIMEOUT_SEC - (time.monotonic() - started)
            summary = call_clova_summary(sound_events, timeout=max(1.0, remaining))

        elapsed = time.monotonic() - started
        if elapsed > PIPELINE_TIMEOUT_SEC:
            print(f"[AI분석] {event_id} 파이프라인 {elapsed:.1f}s로 10초 초과 -> 실패 처리")
            _broadcast("ai_summary_failed", {"event_id": event_id})
            return

        mode = " · mock" if MOCK_MODE else ""
        print(f"[AI분석] {event_id} 요약 완료 ({elapsed:.1f}s{mode}): {summary}")
        _broadcast("ai_summary", {"event_id": event_id, "summary": summary})

    except Exception as e:
        elapsed = time.monotonic() - started
        print(f"[AI분석] {event_id} 실패 ({elapsed:.1f}s): {e}")
        _broadcast("ai_summary_failed", {"event_id": event_id})
