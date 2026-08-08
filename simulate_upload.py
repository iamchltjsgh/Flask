"""
Echo Vision - ESP32 임시 대체 업로드 스크립트
용도: ESP32-S3 하드웨어가 준비되기 전, 노트북에 있는 사진 파일을
      Flask 서버(app.py)로 그대로 보내 업로드 흐름을 재현.
      황보재민 데이터 수집·테스트용.

사용법:
  1) 다른 터미널에서 서버 먼저 실행: python3 app.py
  2) 이 스크립트 실행:

     # 사진 1장 보내기
     python3 simulate_upload.py --file test.jpg --sound_type KNOCK

     # 폴더 안의 사진을 전부 순서대로 보내기 (테스트 데이터 대량 투입용)
     python3 simulate_upload.py --folder ./sample_photos --sound_type NORMAL

     # 서버 주소가 localhost가 아니면 --url로 지정
     python3 simulate_upload.py --file test.jpg --sound_type IMPACT --url http://192.168.0.15:5000
"""

import argparse
import os
import sys
import time

try:
    import requests
except ImportError:
    print("[에러] 'requests' 패키지가 설치되어 있지 않습니다.")
    print("       다음 명령으로 설치하세요: pip install -r requirements.txt")
    sys.exit(1)

ALLOWED_EXT = {".jpg", ".jpeg", ".png"}


def upload_one(server_url: str, filepath: str, sound_type: str, confidence: str = "1.0") -> None:
    filename = os.path.basename(filepath)

    # 서버가 거부할 파일은 보내기 전에 미리 걸러서 시간 낭비 방지
    if os.path.splitext(filename)[1].lower() not in ALLOWED_EXT:
        print(f"[건너뜀] {filename} — 허용되지 않는 형식 (.jpg/.jpeg/.png만 가능)")
        return

    with open(filepath, "rb") as f:
        files = {"photo": (filename, f)}
        data = {"sound_type": sound_type, "confidence": confidence}
        try:
            resp = requests.post(f"{server_url}/upload", files=files, data=data, timeout=10)
        except requests.exceptions.ConnectionError:
            print(f"[실패] 서버에 연결할 수 없습니다: {server_url} (app.py가 실행 중인지 확인)")
            sys.exit(1)
        except requests.exceptions.Timeout:
            print(f"[실패] 서버 응답 시간 초과(10초): {server_url}")
            sys.exit(1)
        except requests.exceptions.RequestException as e:
            print(f"[실패] 요청 중 오류 발생: {e}")
            sys.exit(1)

    if resp.status_code == 201:
        try:
            result = resp.json()
            print(f"[성공] {result['time']}  {result['sound_type']}  {result['image']}  (원본: {filename})")
        except (ValueError, KeyError):
            print(f"[성공] {filename} 업로드됨 (응답 파싱 실패, 서버 로그 확인)")
    else:
        print(f"[실패] {filename} -> {resp.status_code} {resp.text}")


def main():
    parser = argparse.ArgumentParser(description="ESP32 임시 대체 업로드 스크립트")
    parser.add_argument("--file", help="보낼 사진 파일 경로 (단일 파일)")
    parser.add_argument("--folder", help="보낼 사진들이 들어있는 폴더 경로 (폴더 내 전체 전송)")
    parser.add_argument("--sound_type", default="UNKNOWN",
                         help="소음 종류 라벨 (예: KNOCK, DOORBELL, IMPACT, EMERGENCY, NORMAL)")
    parser.add_argument("--confidence", default="1.0",
                         help="분류 신뢰도 0.0~1.0 (기본 1.0, 오디오 AI 값을 흉내낼 때 사용)")
    parser.add_argument("--url", default="http://localhost:5000", help="Flask 서버 주소")
    parser.add_argument("--interval", type=float, default=1.0,
                         help="폴더 전송 시 파일 사이 대기 시간(초), 실제 이벤트처럼 시간차를 주고 싶을 때 사용")
    args = parser.parse_args()

    if not args.file and not args.folder:
        parser.error("--file 또는 --folder 중 하나는 반드시 지정해야 합니다")

    server_url = args.url.rstrip("/")

    if args.file:
        if not os.path.isfile(args.file):
            print(f"[에러] 파일이 없습니다: {args.file}")
            sys.exit(1)
        upload_one(server_url, args.file, args.sound_type, args.confidence)
        return

    if args.folder:
        if not os.path.isdir(args.folder):
            print(f"[에러] 폴더가 없습니다: {args.folder}")
            sys.exit(1)

        files = sorted(
            f for f in os.listdir(args.folder)
            if os.path.splitext(f)[1].lower() in ALLOWED_EXT
        )
        if not files:
            print(f"[안내] {args.folder} 안에 .jpg/.jpeg/.png 파일이 없습니다")
            return

        print(f"[시작] {len(files)}장 전송 예정 (sound_type={args.sound_type})")
        for i, fname in enumerate(files, 1):
            upload_one(server_url, os.path.join(args.folder, fname), args.sound_type, args.confidence)
            if i < len(files):
                time.sleep(args.interval)
        print("[완료]")


if __name__ == "__main__":
    main()
