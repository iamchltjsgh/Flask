"""
Echo Vision 2단계 서버(app_v2.py) 자동 검증 테스트
실행: python3 test_server_v2.py
"""

import io
import json
import os
import shutil
import sys
import threading
import time

TEST_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_test_tmp_v2")
shutil.rmtree(TEST_DIR, ignore_errors=True)
os.makedirs(TEST_DIR, exist_ok=True)

import app_v2 as server

server.PHOTO_DIR = os.path.join(TEST_DIR, "photos")
server.EVENTS_FILE = os.path.join(TEST_DIR, "events.json")
os.makedirs(server.PHOTO_DIR, exist_ok=True)

client = server.app.test_client()
PASS, FAIL = 0, 0


def check(name, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  [통과] {name}")
    else:
        FAIL += 1
        print(f"  [실패] {name}  {detail}")


def fake_jpg(name="t.jpg"):
    return {"photo": (io.BytesIO(b"\xff\xd8\xff\xe0fake"), name)}


print("=" * 60)
print("1. 이벤트 생성 (사진 1장 = 이벤트 1건)")
print("=" * 60)

r = client.post("/upload", data={**fake_jpg("a.jpg"), "sound_type": "KNOCK"},
                content_type="multipart/form-data")
check("업로드 -> 201 이벤트 생성", r.status_code == 201)
ev = r.get_json()
check("event_id 발급", bool(ev.get("event_id")))
check("image 필드 존재 (단일)", isinstance(ev.get("image"), str) and ev["image"].endswith(".jpg"))
check("emergency=false (KNOCK)", ev.get("emergency") is False)
check("loiter_confirmed=false 초기값", ev.get("loiter_confirmed") is False)

eid = ev["event_id"]

r = client.post("/upload", data={**fake_jpg("b.jpg"), "sound_type": "KNOCK"},
                content_type="multipart/form-data")
check("두 번째 업로드는 별도 이벤트", r.get_json()["event_id"] != eid)

print()
print("=" * 60)
print("2. Emergency Bypass")
print("=" * 60)

r = client.post("/upload", data={**fake_jpg(), "sound_type": "EMERGENCY"},
                content_type="multipart/form-data")
check("EMERGENCY 업로드 201", r.status_code == 201)
check("emergency=true 플래그", r.get_json().get("emergency") is True)

r = client.post("/upload", data={**fake_jpg(), "sound_type": "DOORBELL"},
                content_type="multipart/form-data")
check("DOORBELL은 emergency=false", r.get_json().get("emergency") is False)

print()
print("=" * 60)
print("3. 체류 확인 (loiter)")
print("=" * 60)

r = client.post(f"/events/{eid}/loiter")
check("체류 확인 보고 200", r.status_code == 200)
check("loiter_confirmed=true 갱신", r.get_json().get("loiter_confirmed") is True)

r = client.get(f"/events/{eid}")
check("개별 조회에도 반영", r.get_json().get("loiter_confirmed") is True)

r = client.post("/events/nonexistent/loiter")
check("없는 이벤트 체류 보고 -> 404", r.status_code == 404)

print()
print("=" * 60)
print("4. 조회 엔드포인트")
print("=" * 60)

r = client.get("/events")
check("events 200", r.status_code == 200)
check("이벤트 4건 (KNOCK x2, EMERGENCY, DOORBELL)", len(r.get_json()) == 4)
check("최신순 정렬 (첫 항목=DOORBELL)", r.get_json()[0]["sound_type"] == "DOORBELL")

r = client.get("/latest")
check("latest = 가장 최근(DOORBELL)", r.get_json().get("sound_type") == "DOORBELL")

img = ev["image"]
r = client.get(f"/photos/{img}")
check("사진 다운로드 200", r.status_code == 200)

r = client.get("/photos/../app_v2.py")
check("경로 탐색 차단", r.status_code in (400, 404))

r = client.get("/health")
check("health에 events_stored 포함", "events_stored" in r.get_json())

print()
print("=" * 60)
print("4b. confidence 필드")
print("=" * 60)

r = client.post("/upload", data={**fake_jpg(), "sound_type": "KNOCK"},
                content_type="multipart/form-data")
check("confidence 미전송 -> 1.0 기본값", r.get_json().get("confidence") == 1.0, f"got {r.get_json().get('confidence')}")

r = client.post("/upload", data={**fake_jpg(), "sound_type": "KNOCK", "confidence": "0.77"},
                content_type="multipart/form-data")
check("confidence 명시값 반영", r.get_json().get("confidence") == 0.77, f"got {r.get_json().get('confidence')}")

r = client.get(f"/events/{r.get_json()['event_id']}")
check("개별 조회에도 confidence 포함", r.get_json().get("confidence") == 0.77)

print()
print("=" * 60)
print("5. SSE 브로드캐스트")
print("=" * 60)

# 가짜 클라이언트 큐를 직접 등록해서 브로드캐스트 수신 확인
import queue as q_mod
test_q = q_mod.Queue(maxsize=10)
with server._sse_lock:
    server._sse_clients.append(test_q)

r = client.post("/upload", data={**fake_jpg(), "sound_type": "IMPACT"},
                content_type="multipart/form-data")
new_eid = r.get_json()["event_id"]

msg = test_q.get(timeout=2)
check("new_event 푸시 수신", msg.get("type") == "new_event")
check("푸시에 sound_type 포함", msg.get("sound_type") == "IMPACT")
check("푸시에 image 필드 포함", "image" in msg)

client.post(f"/events/{new_eid}/loiter")
msg = test_q.get(timeout=2)
check("loiter_confirmed 푸시 수신", msg.get("type") == "loiter_confirmed")

with server._sse_lock:
    server._sse_clients.remove(test_q)

# 실제 /stream 엔드포인트로도 첫 메시지(connected) 수신 확인
resp = client.get("/stream")
first_chunk = next(resp.response).decode()
check("stream 연결 시 connected 메시지", '"type": "connected"' in first_chunk)
resp.close()

print()
print("=" * 60)
print("6. 자동 정리 (보관 한도)")
print("=" * 60)

server.MAX_EVENTS_RETAINED = 5  # 테스트용으로 한도 축소
for i in range(8):
    client.post("/upload", data={**fake_jpg(), "sound_type": "NORMAL"},
                content_type="multipart/form-data")

with server._store_lock:
    stored = len(server._event_order)
check("이벤트 5건만 유지 (한도 초과분 삭제)", stored == 5, f"got {stored}")

# 오래된 이벤트의 사진 파일도 삭제됐는지: 남은 이벤트 수 == 디스크 파일 수 (사진 1장=이벤트 1건)
with server._store_lock:
    expected_files = len(server._event_order)
actual_files = len(os.listdir(server.PHOTO_DIR))
check("삭제된 이벤트의 사진 파일도 정리됨", actual_files == expected_files,
      f"disk={actual_files}, expected={expected_files}")

print()
print("=" * 60)
print("7. 재시작 복원")
print("=" * 60)

with server._store_lock:
    before_ids = list(server._event_order)

# 메모리 비우고 파일에서 복원 시뮬레이션
server._events.clear()
server._event_order.clear()
server._restore()

with server._store_lock:
    after_ids = list(server._event_order)
check("재시작 후 이벤트 복원", before_ids == after_ids,
      f"before={len(before_ids)}, after={len(after_ids)}")

print()
print("=" * 60)
print("8. 동시성 (스레드 30개 동시 이벤트 생성)")
print("=" * 60)

server.MAX_EVENTS_RETAINED = 1000  # 정리 로직 간섭 배제
with server._store_lock:
    base_count = len(server._event_order)

def worker():
    c = server.app.test_client()
    c.post("/upload", data={**fake_jpg(), "sound_type": "NORMAL"},
           content_type="multipart/form-data")

threads = [threading.Thread(target=worker) for _ in range(30)]
for t in threads:
    t.start()
for t in threads:
    t.join()

with server._store_lock:
    added = len(server._event_order) - base_count
    all_images = [server._events[eid]["image"] for eid in server._event_order]
check("30건 전부 저장(유실 없음)", added == 30, f"got {added}")
check("파일명 충돌 없음", len(all_images) == len(set(all_images)))

print()
print("=" * 60)
print(f"결과: 통과 {PASS} / 실패 {FAIL}")
print("=" * 60)

shutil.rmtree(TEST_DIR, ignore_errors=True)
sys.exit(1 if FAIL else 0)
