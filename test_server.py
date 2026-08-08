"""
Echo Vision 서버 자동 검증 테스트
실행: python3 test_server.py
서버를 따로 띄울 필요 없음 (Flask test_client 사용).
코드 수정 후 이 파일 하나만 돌리면 전체 기능이 깨지지 않았는지 확인 가능.
"""

import io
import json
import os
import shutil
import sys
import threading

# 테스트 전용 임시 경로로 격리 (실제 photos/events.json 안 건드림)
TEST_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_test_tmp")
shutil.rmtree(TEST_DIR, ignore_errors=True)
os.makedirs(TEST_DIR, exist_ok=True)

import app as server

server.PHOTO_DIR = os.path.join(TEST_DIR, "photos")
server.EVENTS_FILE = os.path.join(TEST_DIR, "events.json")
os.makedirs(server.PHOTO_DIR, exist_ok=True)

client = server.app.test_client()

PASS, FAIL = 0, 0


def check(name: str, condition: bool, detail: str = ""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  [통과] {name}")
    else:
        FAIL += 1
        print(f"  [실패] {name}  {detail}")


def fake_jpg(name="t.jpg"):
    return {"photo": (io.BytesIO(b"\xff\xd8\xff\xe0fakejpeg"), name)}


print("=" * 60)
print("1. 기본 업로드 흐름")
print("=" * 60)

r = client.post("/upload", data={**fake_jpg(), "sound_type": "KNOCK"},
                content_type="multipart/form-data")
check("정상 업로드 201", r.status_code == 201, f"got {r.status_code}")
body = r.get_json()
check("응답에 time 포함", "time" in body)
check("응답에 sound_type=KNOCK", body.get("sound_type") == "KNOCK")
check("응답에 image 파일명", body.get("image", "").endswith(".jpg"))
check("confidence 미전송 -> 1.0 기본값", body.get("confidence") == 1.0, f"got {body.get('confidence')}")

img_name = body["image"]
r = client.get(f"/photos/{img_name}")
check("업로드한 사진 다운로드 200", r.status_code == 200)

r = client.get("/latest")
check("latest 200", r.status_code == 200)
check("latest가 방금 업로드 반환", r.get_json().get("image") == img_name)

r = client.get("/events")
check("events 200", r.status_code == 200)
check("events에 1건", len(r.get_json()) == 1)

r = client.get("/health")
check("health 200", r.status_code == 200)

print()
print("=" * 60)
print("1b. confidence 필드")
print("=" * 60)

r = client.post("/upload", data={**fake_jpg(), "sound_type": "KNOCK", "confidence": "0.42"},
                content_type="multipart/form-data")
check("confidence 명시값 반영", r.get_json().get("confidence") == 0.42, f"got {r.get_json().get('confidence')}")

r = client.post("/upload", data={**fake_jpg(), "sound_type": "KNOCK", "confidence": "5"},
                content_type="multipart/form-data")
check("confidence 범위 초과(5) -> 1.0으로 clamp", r.get_json().get("confidence") == 1.0)

r = client.post("/upload", data={**fake_jpg(), "sound_type": "KNOCK", "confidence": "not-a-number"},
                content_type="multipart/form-data")
check("confidence 잘못된 값 -> 1.0 기본값", r.get_json().get("confidence") == 1.0)

print()
print("=" * 60)
print("2. 입력 검증")
print("=" * 60)

r = client.post("/upload", data={"sound_type": "KNOCK"},
                content_type="multipart/form-data")
check("photo 필드 없음 -> 400", r.status_code == 400)

r = client.post("/upload",
                data={"photo": (io.BytesIO(b"x"), "bad.txt"), "sound_type": "KNOCK"},
                content_type="multipart/form-data")
check("txt 확장자 거부 400", r.status_code == 400)

r = client.post("/upload", data={**fake_jpg(), "sound_type": ""},
                content_type="multipart/form-data")
check("빈 sound_type -> UNKNOWN", r.get_json().get("sound_type") == "UNKNOWN")

r = client.post("/upload", data=fake_jpg(),
                content_type="multipart/form-data")
check("sound_type 미전송 -> UNKNOWN", r.get_json().get("sound_type") == "UNKNOWN")

r = client.post("/upload", data={**fake_jpg(), "sound_type": "knock"},
                content_type="multipart/form-data")
check("소문자 -> 대문자 정규화", r.get_json().get("sound_type") == "KNOCK")

r = client.post("/upload", data={**fake_jpg(), "sound_type": "WEIRD_LABEL"},
                content_type="multipart/form-data")
check("미등록 라벨도 저장은 됨(경고만)", r.status_code == 201
      and r.get_json().get("sound_type") == "WEIRD_LABEL")

big = io.BytesIO(b"\xff\xd8" + b"0" * (11 * 1024 * 1024))
r = client.post("/upload",
                data={"photo": (big, "big.jpg"), "sound_type": "KNOCK"},
                content_type="multipart/form-data")
check("10MB 초과 -> 413", r.status_code == 413, f"got {r.status_code}")

print()
print("=" * 60)
print("3. 경로 탐색(Path Traversal) 차단")
print("=" * 60)

r = client.get("/photos/../app.py")
check("../ 경로 차단", r.status_code in (400, 404), f"got {r.status_code}")

r = client.get("/photos/..%2Fapp.py")
check("인코딩된 ../ 차단", r.status_code in (400, 404), f"got {r.status_code}")

r = client.get("/photos/sub/dir.jpg")
check("하위 경로 차단", r.status_code in (400, 404), f"got {r.status_code}")

print()
print("=" * 60)
print("4. 손상 데이터 방어")
print("=" * 60)

with open(server.EVENTS_FILE, "w") as f:
    f.write("{broken json")
check("손상 JSON -> 빈 목록", server.load_events() == [])

with open(server.EVENTS_FILE, "w") as f:
    f.write("")
check("빈 파일 -> 빈 목록", server.load_events() == [])

with open(server.EVENTS_FILE, "w") as f:
    f.write('{"not": "a list"}')
check("리스트 아닌 JSON -> 빈 목록", server.load_events() == [])

with open(server.EVENTS_FILE, "w") as f:
    json.dump([{"time": "10:00", "sound_type": "KNOCK", "image": "x.jpg"}], f)
r = client.get("/events")
check("timestamp 없는 이벤트 -> 크래시 없이 200", r.status_code == 200)
r = client.get("/latest")
check("timestamp 없는 이벤트 latest도 200", r.status_code == 200)

os.remove(server.EVENTS_FILE)
r = client.get("/latest")
check("이벤트 0건 -> 404", r.status_code == 404)

print()
print("=" * 60)
print("5. 동시성 (스레드 50개 동시 업로드)")
print("=" * 60)

def worker():
    c = server.app.test_client()
    c.post("/upload", data={**fake_jpg(), "sound_type": "NORMAL"},
           content_type="multipart/form-data")

threads = [threading.Thread(target=worker) for _ in range(50)]
for t in threads:
    t.start()
for t in threads:
    t.join()

events = server.load_events()
names = [e["image"] for e in events]
check("이벤트 50건 전부 저장(유실 없음)", len(events) == 50, f"got {len(events)}")
check("파일명 충돌 없음", len(names) == len(set(names)))
saved_files = os.listdir(server.PHOTO_DIR)
check("실제 사진 파일도 50개 이상", len(saved_files) >= 50, f"got {len(saved_files)}")

print()
print("=" * 60)
print("6. CORS 헤더")
print("=" * 60)

r = client.get("/health")
check("CORS 헤더 존재", r.headers.get("Access-Control-Allow-Origin") == "*")

print()
print("=" * 60)
print("7. SSE 푸시")
print("=" * 60)

import queue as q_mod
test_q = q_mod.Queue(maxsize=10)
with server._sse_lock:
    server._sse_clients.append(test_q)

r = client.post("/upload", data={**fake_jpg(), "sound_type": "DOORBELL"},
                content_type="multipart/form-data")
msg = test_q.get(timeout=2)
check("업로드 시 new_event 푸시 수신", msg.get("type") == "new_event")
check("푸시에 sound_type 포함", msg.get("sound_type") == "DOORBELL")
check("푸시에 time·image 포함", "time" in msg and "image" in msg)

with server._sse_lock:
    server._sse_clients.remove(test_q)

resp = client.get("/stream")
first_chunk = next(resp.response).decode()
check("stream 연결 시 connected 메시지", '"type": "connected"' in first_chunk)
resp.close()

r = client.get("/health")
check("health에 sse_clients 필드", "sse_clients" in r.get_json())

print()
print("=" * 60)
print(f"결과: 통과 {PASS} / 실패 {FAIL}")
print("=" * 60)

shutil.rmtree(TEST_DIR, ignore_errors=True)
sys.exit(1 if FAIL else 0)
